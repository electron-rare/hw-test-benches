#!/usr/bin/env python3
"""Does the ST-LINK still answer after a signal during `st-flash write`?

THIS OVERWRITES THE FLASH OF THE TARGET. Option bytes are not touched: the
only st-flash commands are `write <file> 0x08000000` and `read`, without --area.

Two images A and B are generated here: a vector table of 48 entries (stack
0x20002000, every handler 0x080000c1), `b .` at offset 0xc0, then pseudo-random
bytes from two fixed seeds. A target that boots one of them only loops. Each write uses the image
that is not in the flash, so the read back tells whether the write was done:
NEW (all of the new image), OLD (nothing written), MIXED (anything else).

Run:
  1. reference writes without a signal, B then A: exit code 0 and read back
     NEW are required. The second one gives T, the time between the line
     "Attempting to write" of st-flash and its end;
  2. for each fraction f of --fractions, --repeat times: start a write, wait
     for "Attempting to write" (the write has begun, the signal handler is
     installed), send the signal f * T seconds later with kill(), wait for the
     end of st-flash.

st-flash is expected to finish the write it has begun, print "Stopped by
signal N" and exit with 255. Result of a cycle:

  STOPPED            exit code 255, "Stopped by signal N", no error message;
  STOPPED_WITH_ERROR the same with "ERROR", "() == -1" or "Failed to" in the
                     output;
  FINISHED           exit code 0 less than 0.5 s after the signal and no
                     message of the handler: the write was over when the
                     signal arrived (inconclusive, not counted as STOPPED);
  SIGNAL_LOST        exit code 0 later than that, or after the message of
                     the handler;
  KILLED             st-flash died from the signal;
  NOT_EXITED         st-flash still ran `wait` seconds after the signal
                     (wait = max(120, 3 * T)); it is then stopped;
  NO_WRITE_LINE      "Attempting to write" did not appear, no signal sent;
  ENDED_EARLY        st-flash ended with exit code 0 before the signal was due
                     (inconclusive);
  UNEXPECTED         anything else.

STOPPED says that the signal was sent after the write had begun and that
st-flash then ended as designed. The time between the signal and the end is
logged; for a signal during the write it is about (1 - f) * T.

After each cycle `st-info --probe` checks that the ST-LINK answers (up to
three tries, 10 s apart; an answer that needs more than one try is reported
and the cycle is not counted as good), then the flash is read back. The run
stops at the first cycle after which the probe does not answer or the flash
cannot be read.

The exit status is 0 only if both reference writes succeeded without an error
line, and every cycle is STOPPED, FINISHED or ENDED_EARLY with the probe
answering at the first try and read back NEW, with at least one STOPPED.

With --second-after S the same signal is sent again S seconds after the first
one, as a second Ctrl+C would do. st-flash is then expected to die from it at
once (KILLED), in the middle of what it was doing, and the question is only
whether the probe still answers. The flash is left partly written, so a write
without a signal follows each cycle to bring it back to a known image. The
exit status is then 0 if every cycle was KILLED, whatever the probe did; the
summary gives the number of such cycles after which the probe failed its
three checks; whether a replug was needed is not seen by the script. The
run still stops at the first one: the probe has to be unplugged.

If this script gets SIGINT, SIGTERM or SIGHUP it lets a running st-flash end
on its own (a second signal would kill st-flash at once) and then exits.

The serial number of the ST-LINK and the home directory are replaced in the
logs and in the lines printed here. Standard library only, Python 3.9 or
later; run with python3 -I. Meant for one ST-LINK on the host: the run does
not start unless st-info finds exactly one, with chip id 0x448.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import random
import re
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path

FLASH_ADDR = 0x08000000
WRITE_LINE = "Attempting to write"                     # logged by stlink_fwrite_flash() when it starts
HANDLER_TEXT = b"Stopping after the current operation"   # only in a st-flash with the new signal handler
SERIAL_RE = re.compile(r"serial:[ \t]+(\S+)")
CHIP_RE = re.compile(r"^\s*chipid:\s+0x448\s*$", re.MULTILINE)
ERROR_RE = re.compile(r"\bERROR\b|\(\) == -1|Failed to")
GOOD_WITH_NEW = ("STOPPED", "FINISHED", "ENDED_EARLY")
children: list[subprocess.Popen] = []                  # running tools, stopped if this script is ended
serials: set[str] = set()
probe_details: list[str] = []                           # one entry per st-info run of the last probe_ok()


def mask(text: str) -> str:
    for serial in serials:
        text = text.replace(serial, "<serial>")
    return text.replace(str(Path.home()), "/Users/<user>")


def make_image(size: int, seed: int) -> bytes:
    loop = FLASH_ADDR + 0xc0 + 1   # Thumb address of `b .`, placed after the 16 + 32 vectors of a Cortex-M0
    head = struct.pack("<48I", 0x20002000, *([loop] * 47)) + bytes.fromhex("fee7") + b"\x00\x00"
    return head + random.Random(seed).randbytes(size - len(head))


def stop(proc: subprocess.Popen, grace: float) -> str:
    """End a child: SIGTERM first so that it can finish and close the ST-LINK, SIGKILL after `grace` s."""
    if proc.poll() is not None:
        return "ended"
    proc.terminate()
    try:
        proc.wait(grace)
        return "terminated"
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(10)
            return "killed"
        except subprocess.TimeoutExpired:
            return "unkillable"


def start(cmd: list[str], env: dict, fh) -> subprocess.Popen:
    # own session: a Ctrl+C typed for this script does not reach the tool as well
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT, env=env,
                            start_new_session=True)
    children.append(proc)
    return proc


def run_tool(cmd: list[str], env: dict, log: Path, seconds: float, grace: float = 60) -> int | None:
    """Run a tool to its end with its output in `log`; None if it had to be stopped."""
    how = "ended"
    with log.open("wb") as fh:
        proc = start(cmd, env, fh)
        try:
            return proc.wait(seconds)
        except subprocess.TimeoutExpired:
            pass
        finally:
            how = stop(proc, grace)
            children.remove(proc)
    with log.open("a") as fh:
        fh.write(f"\n[bench] no end after {seconds:.0f} s, {how}\n")
    return None


def probe_ok(bindir: Path, env: dict, log: Path) -> tuple[bool, int]:
    """(the ST-LINK answers and reports chip id 0x448, number of tries)."""
    probe_details.clear()
    for attempt in (1, 2, 3):
        one = log.with_name(f"{log.stem}-try{attempt}{log.suffix}")
        rc = run_tool([str(bindir / "st-info"), "--probe"], env, one, 180)   # None: stopped by this script
        text = one.read_text(errors="replace")
        serials.update(SERIAL_RE.findall(text))
        found = re.search(r"Found (\d+) stlink", text)
        chip = re.search(r"chipid:\s+(\S+)", text)
        probe_details.append(f"try {attempt}: rc={rc}, found {found.group(1) if found else '?'}, "
                             f"chipid {chip.group(1) if chip else '?'}, {text.count('timed out')} timeouts")
        if rc == 0 and "Found 1 stlink programmers" in text and CHIP_RE.search(text):
            return True, attempt
        if attempt < 3:
            time.sleep(10)
    return False, 3


def read_back(bindir: Path, env: dict, logdir: Path, tag: str, new: bytes, old: bytes | None) -> str:
    out = logdir / f"{tag}-readback.bin"
    rc = run_tool([str(bindir / "st-flash"), "read", str(out), hex(FLASH_ADDR), str(len(new))],
                  env, logdir / f"{tag}-st-flash-read.log", 120)
    if rc != 0 or not out.is_file():
        return f"READ_FAILED rc={rc}"
    data = out.read_bytes()
    if data == new:
        out.unlink()
        return "NEW"
    if old is not None and data == old:
        out.unlink()
        return "OLD"
    first = next((i for i, (a, b) in enumerate(zip(data, new)) if a != b), min(len(data), len(new)))
    return f"MIXED {len(data)} bytes read, first difference with the new image at offset {first} (file kept)"


def write_cmd(bindir: Path, image_path: Path) -> list[str]:
    return [str(bindir / "st-flash"), "write", str(image_path), hex(FLASH_ADDR)]


def reference(bindir: Path, env: dict, log: Path, image_path: Path) -> tuple[int | None, float]:
    """A write without a signal. Returns (exit code, seconds from WRITE_LINE to the end; 0 if not seen)."""
    begun = None
    with log.open("wb") as fh:
        proc = start(write_cmd(bindir, image_path), env, fh)
        try:
            deadline = time.monotonic() + 300
            while proc.poll() is None and time.monotonic() < deadline:
                if begun is None and WRITE_LINE in log.read_text(errors="replace"):
                    begun = time.monotonic()
                time.sleep(0.02)
            ended = time.monotonic()
            rc = proc.poll()
        finally:
            stop(proc, 300)
            children.remove(proc)
    return rc, (ended - begun) if begun is not None and rc is not None else 0.0


def cycle(bindir: Path, env: dict, logdir: Path, tag: str, image_path: Path, new: bytes, old: bytes,
          sig: signal.Signals, delay: float, wait: float, second: float | None = None) -> tuple[bool, str, str]:
    """One interrupted write. Returns (probe answers, result, state of the flash)."""
    log = logdir / f"{tag}-st-flash-write.log"
    result = "ABORTED"
    with log.open("wb") as fh:
        proc = start(write_cmd(bindir, image_path), env, fh)
        try:
            deadline = time.monotonic() + 60
            while proc.poll() is None and time.monotonic() < deadline and \
                    WRITE_LINE not in log.read_text(errors="replace"):
                time.sleep(0.02)
            if WRITE_LINE not in log.read_text(errors="replace"):
                result = f"NO_WRITE_LINE rc={proc.poll()}"
            else:
                try:
                    proc.wait(delay)
                    result = f"{'ENDED_EARLY' if proc.returncode == 0 else 'UNEXPECTED'} rc={proc.returncode}" \
                             f", ended before the signal was due"
                except subprocess.TimeoutExpired:
                    before = log.read_text(errors="replace").strip().splitlines()
                    proc.send_signal(sig)
                    sent = time.monotonic()
                    twice = ""
                    if second is not None:
                        try:
                            proc.wait(second)
                            twice = " [second signal not sent: st-flash had ended]"
                        except subprocess.TimeoutExpired:
                            proc.send_signal(sig)
                            twice = f" [second signal sent {time.monotonic() - sent:.2f} s after the first]"
                    try:
                        rc = proc.wait(wait)
                        took = time.monotonic() - sent
                        text = log.read_text(errors="replace")
                        if rc == 255 and re.search(rf"^Stopped by signal {int(sig)}$", text, re.MULTILINE):
                            result = "STOPPED_WITH_ERROR" if ERROR_RE.search(text) else "STOPPED"
                        elif rc == 0:
                            result = "FINISHED" if took < 0.5 and HANDLER_TEXT.decode() not in text else "SIGNAL_LOST"
                        elif rc == -int(sig):
                            result = "KILLED"
                        else:
                            result = "UNEXPECTED"
                        result += f" rc={rc}, ended {took:.1f} s after the signal"
                    except subprocess.TimeoutExpired:
                        result = f"NOT_EXITED after {wait:.0f} s"
                    result += twice
                    result += f", signal {delay:.1f} s after the write began, last line before it: " \
                              f"{before[-1][-60:] if before else '(none)'}"
        finally:
            how = stop(proc, wait)
            children.remove(proc)
            if how != "ended":
                result += f" [st-flash had to be {how}]"
    time.sleep(1.0)
    ok, tries = probe_ok(bindir, env, logdir / f"{tag}-st-info.log")
    if ok and tries > 1:
        result += f" [PROBE_SLOW: answered at try {tries} only]"
    if not ok or tries > 1:
        result += " [st-info " + "; ".join(probe_details) + "]"
    return ok, result, read_back(bindir, env, logdir, tag, new, old) if ok else "not read"


def mask_logs(logdir: Path) -> None:
    for path in logdir.iterdir():
        if path.suffix in (".log", ".txt"):
            path.write_text(mask(path.read_text(errors="replace")))


def end_script(*_) -> None:
    """Let a running tool end on its own: a second signal would kill a st-flash that is stopping."""
    for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(s, signal.SIG_IGN)
    for proc in list(children):
        try:
            proc.wait(600)
        except subprocess.TimeoutExpired:
            stop(proc, 60)
    sys.exit(143)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--log-dir", required=True)
    ap.add_argument("--stlink-bin", required=True, help="directory with st-flash and st-info")
    ap.add_argument("--chips-dir", required=True, help="chip description directory of that build")
    ap.add_argument("--size", type=int, default=120 * 1024, help="bytes written at 0x08000000")
    ap.add_argument("--fractions", default="0.05,0.25,0.5,0.75,0.95",
                    help="when the signal is sent, as fractions of the duration T of a write")
    ap.add_argument("--repeat", type=int, default=2)
    ap.add_argument("--signal", choices=("INT", "TERM"), default="INT")
    ap.add_argument("--second-after", type=float, default=None,
                    help="send the signal a second time, this many seconds after the first one")
    args = ap.parse_args()
    bindir = Path(args.stlink_bin).resolve()
    chips = Path(args.chips_dir).resolve()
    env = dict(os.environ, STLINK_CHIPS_DIR=str(chips))
    sig = signal.SIGINT if args.signal == "INT" else signal.SIGTERM
    try:
        fractions = [float(f) for f in args.fractions.split(",")]
    except ValueError:
        ap.error("--fractions must be numbers separated by commas")
    if args.second_after is not None and (not 0 < args.second_after <= 5 or max(fractions) > 0.7):
        ap.error("--second-after must be between 0 and 5 seconds, with fractions up to 0.7")
    if args.repeat < 1 or not fractions or not all(0 < f < 1 for f in fractions):
        ap.error("--repeat must be at least 1 and every fraction between 0 and 1")
    if not 1024 <= args.size <= 128 * 1024 or args.size % 4:
        ap.error("--size must be a multiple of 4 between 1024 and 131072")
    if not chips.is_dir():
        ap.error("--chips-dir is not a directory")
    for tool in ("st-flash", "st-info"):
        if not (bindir / tool).is_file():
            ap.error(f"{tool} not found in --stlink-bin")
    if HANDLER_TEXT not in (bindir / "st-flash").read_bytes():
        ap.error("this st-flash does not have the new signal handler; the old one may hang the probe")
    for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(s, end_script)
    logdir = (Path(args.log_dir) / time.strftime("stflash-%Y%m%d-%H%M%S")).resolve()
    logdir.mkdir(parents=True)
    try:
        return run(args, bindir, env, sig, fractions, logdir)
    finally:
        mask_logs(logdir)
        print(mask(f"logs: {logdir}"))


def run(args: argparse.Namespace, bindir: Path, env: dict, sig: signal.Signals, fractions: list[float],
        logdir: Path) -> int:
    images = {name: make_image(args.size, seed) for name, seed in (("A", 1538), ("B", 8351))}
    paths = {}
    for name, data in images.items():
        paths[name] = logdir / f"image-{name}.bin"
        paths[name].write_bytes(data)
    version = subprocess.run([str(bindir / "st-flash"), "--version"], capture_output=True, text=True, env=env,
                             timeout=30)
    libs = subprocess.run(["otool", "-L", str(bindir / "st-flash")], capture_output=True, text=True, timeout=30)
    (logdir / "00-versions.txt").write_text(
        f"st-flash {version.stdout}{version.stderr}"
        f"sha256 of st-flash: {hashlib.sha256((bindir / 'st-flash').read_bytes()).hexdigest()}\n"
        + "".join(f"image {n}: {len(d)} bytes, sha256 {hashlib.sha256(d).hexdigest()}\n" for n, d in images.items())
        + f"otool -L:\n{libs.stdout}{libs.stderr}")
    lines: list[str] = []

    def note(line: str) -> None:
        line = mask(line)
        print(line, flush=True)
        lines.append(line)
        (logdir / "SUMMARY.txt").write_text("\n".join(lines) + "\n")

    ok, tries = probe_ok(bindir, env, logdir / "00-st-info-before.log")
    if not ok or tries > 1:
        note("the probe does not answer before the first write, nothing run")
        return 2
    duration = 0.0
    for step, name in enumerate(("B", "A"), 1):
        tag = f"00-reference{step}"
        rc, duration = reference(bindir, env, logdir / f"{tag}-st-flash-write.log", paths[name])
        ok, _ = probe_ok(bindir, env, logdir / f"{tag}-st-info.log")
        state = read_back(bindir, env, logdir, tag, images[name], None) if ok else "not read"
        note(f"reference write {step} (image {name}) without a signal: rc={rc}, {duration:.1f} s after "
             f"\"{WRITE_LINE}\", {'PROBE_OK' if ok else 'PROBE_HUNG'}, flash {state}")
        errors = ERROR_RE.findall((logdir / f"{tag}-st-flash-write.log").read_text(errors="replace"))
        if rc != 0 or not ok or state != "NEW" or duration < 1.0 or errors:
            note(f"the reference write did not succeed, was shorter than 1 s or logged an error ({len(errors)}), "
                 "no signal sent")
            return 2
    wait = max(120.0, 3 * duration)
    note(f"signal {sig.name} sent with kill() at {args.fractions} of T = {duration:.1f} s after "
         f"\"{WRITE_LINE}\", {args.repeat} time(s) each; st-flash gets {wait:.0f} s to end")
    if args.second_after is not None:
        return run_second(args, bindir, env, sig, fractions, logdir, images, paths, duration, wait, note)
    in_flash = "A"
    index = stopped = bad = 0
    halted = ""
    for fraction in fractions:
        for attempt in range(1, args.repeat + 1):
            index += 1
            new = "B" if in_flash == "A" else "A"
            ok, result, state = cycle(bindir, env, logdir, f"{index:02d}", paths[new], images[new],
                                      images[in_flash], sig, fraction * duration, wait)
            kind = result.split()[0]
            good = ok and kind in GOOD_WITH_NEW and state == "NEW" and "PROBE_SLOW" not in result
            stopped += good and kind == "STOPPED"
            bad += not good
            note(f"{index:02d} at {fraction:.2f} attempt {attempt}, image {new}: "
                 f"{'PROBE_OK' if ok else 'PROBE_HUNG'} {result}; flash {state}"
                 f"{'' if good else '   <-- not as expected'}")
            if "unkillable" in result:
                halted = "a st-flash process could not be ended and may still hold the probe"
            elif not ok:
                halted = "the probe no longer answers"
            elif state.startswith("READ_FAILED"):
                halted = "the flash cannot be read back"
            elif state != "NEW" and state != "OLD":
                halted = "the flash holds neither image, the next cycle could not be classified"
            if halted:
                break
            if state == "NEW":
                in_flash = new
        if halted:
            break
    note(f"HALTED: {halted}" if halted else "the probe answered and the flash was read back after every cycle")
    note(f"{stopped} of {index} cycles STOPPED with the new image in the flash, {bad} not as expected")
    return 1 if halted or bad or not stopped else 0


def run_second(args, bindir: Path, env: dict, sig: signal.Signals, fractions: list[float], logdir: Path,
               images: dict, paths: dict, duration: float, wait: float, note) -> int:
    """Cycles with the signal sent twice; image A is in the flash at the start and after each cycle."""
    note(f"the same signal is sent again {args.second_after:.2f} s after the first one")
    index = killed = hung = 0
    halted = ""
    for fraction in fractions:
        for attempt in range(1, args.repeat + 1):
            index += 1
            tag = f"{index:02d}"
            ok, result, state = cycle(bindir, env, logdir, tag, paths["B"], images["B"], images["A"], sig,
                                      fraction * duration, wait, args.second_after)
            handler_ran = HANDLER_TEXT.decode() in (logdir / f"{tag}-st-flash-write.log").read_text(errors="replace")
            was_killed = result.split()[0] == "KILLED" and "second signal sent" in result \
                and "had to be" not in result and handler_ran
            killed += was_killed
            hung += was_killed and not ok
            note(f"{tag} at {fraction:.2f} attempt {attempt}: {'PROBE_OK' if ok else 'PROBE_HUNG'} {result}; "
                 f"flash {state}")
            if "unkillable" in result:
                halted = "a st-flash process could not be ended and may still hold the probe"
            elif not ok:
                halted = "the probe failed three checks in 30 s" if was_killed else \
                    "the probe failed three checks, but not after a kill by the second signal: not counted"
            elif state.startswith("READ_FAILED"):
                halted = "st-info answered but the flash cannot be read back: possible hang, not counted as one"
            else:
                rc, _ = reference(bindir, env, logdir / f"{tag}-restore-st-flash-write.log", paths["A"])
                ok, _ = probe_ok(bindir, env, logdir / f"{tag}-restore-st-info.log")
                state = read_back(bindir, env, logdir, f"{tag}-restore", images["A"], None) if ok else "not read"
                if rc != 0 or not ok or state != "NEW":
                    halted = f"image A could not be written back (rc={rc}, flash {state})"
            if halted:
                break
        if halted:
            break
    note(f"HALTED: {halted}" if halted else "the probe answered after every cycle and image A was written back")
    note(f"{killed} of {index} cycles KILLED by the second signal, probe failing three checks after {hung} of them "
         "(the run stops at the first one, so this is not a rate)")
    return 0 if killed == index and (not halted or halted == "the probe failed three checks in 30 s") else 1


if __name__ == "__main__":
    sys.exit(main())
