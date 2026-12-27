#!/usr/bin/env python3
"""Does a signal end st-util while the target waits for a character from stdin?

gdb resets and halts the core (`monitor reset`), then writes three
instructions to a part of the SRAM that the firmware of the board does not
use. Nothing is written to the flash.

    0x20002000  movs r0, #6      SYS_READ
    0x20002002  bkpt 0xab        semihosting call
    0x20002004  b    0x20002000

st-util is started with --semihosting and an empty pipe as stdin, so the call
blocks. One second after st-util has logged the call, the signal is sent to
st-util (the script assumes that the read has started by then). Results:

  EXITED              st-util ended within WAIT_S seconds, with the exit code
                      and the "Receive signal" message of a signal;
  EXITED_AFTER_INPUT  it did not; one byte was then written to the pipe and
                      st-util ended: the signal was only seen once the read
                      returned;
  NOT_EXITED          it still ran after the byte; it is then stopped;
  UNEXPECTED_EXIT     it ended in another way;
  SETUP_FAILED ...    the cycle did not reach the signal.

Modes: `local` (st-util opens the ST-LINK), `remote` (st-server opens it,
st-util is started with --remote 127.0.0.1:PORT; st-util then installs its
signal handlers with SA_RESTART).

After each cycle `st-info --probe` checks that the ST-LINK still answers. The
run stops at the first cycle after which it does not. The exit status is 0
only if the probe answered every time and every result is the one given with
--expect-local / --expect-remote.

Not covered: a signal that arrives between the check of the stop flag and the
start of the read.

Standard library only; run with python3 -I.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

GDB = Path.home() / ".platformio/packages/toolchain-gccarmnoneeabi/bin/arm-none-eabi-gdb"
GDB_PORT = 4242
SERVER_PORT = 4500
WAIT_S = 3.0          # time st-util gets to end after the signal, and again after the byte
CODE_ADDR = 0x20002000
STACK_ADDR = 0x20003000
CALL_TEXT = "Semihosting: read(0, target_addr:0x20002020, 1)"   # logged by do_semihosting() with -v, at the read of fd 0


def log_text(path: Path) -> str:
    return path.read_text(errors="replace") if path.exists() else ""


def wait_for(path: Path, text: str, proc: subprocess.Popen, seconds: float) -> bool:
    """True once `text` is in the log `path`; False if `proc` ends or the time has passed."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and proc.poll() is None:
        if text in log_text(path):
            return True
        time.sleep(0.1)
    return text in log_text(path)


def stop(proc: subprocess.Popen | None) -> str:
    """End a child: SIGTERM first so that it can close the ST-LINK, SIGKILL after 5 s."""
    if proc is None or proc.poll() is not None:
        return "ended"
    proc.terminate()
    try:
        proc.wait(5)
        return "terminated"
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(10)
        return "killed"


def probe_ok(bindir: Path, env: dict) -> tuple[bool, str]:
    try:
        out = subprocess.run([str(bindir / "st-info"), "--probe"], capture_output=True, text=True, env=env, timeout=60)
    except subprocess.TimeoutExpired:
        return False, "st-info timed out"
    text = out.stdout + out.stderr
    ok = out.returncode == 0 and "Found 1 stlink programmers" in text and "0x448" in text
    return ok, f"rc={out.returncode}\n{text}"


def signal_part(mode: str, sig: signal.Signals, bindir: Path, env: dict, logdir: Path, tag: str,
                procs: dict, rd: int, wr: int) -> str:
    """Start the tools, block st-util in SYS_READ, send the signal. Returns the result of the cycle."""
    util_log = logdir / f"{tag}-st-util.log"
    gdb_log = logdir / f"{tag}-gdb.log"
    util_cmd = [str(bindir / "st-util"), "-v", "-p", str(GDB_PORT), "--semihosting"]
    if mode == "remote":
        server_log = logdir / f"{tag}-st-server.log"
        with server_log.open("wb") as fh:
            procs["server"] = subprocess.Popen([str(bindir / "st-server"), f"--port={SERVER_PORT}"],
                                               stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT, env=env)
        if not wait_for(server_log, "Listening on", procs["server"], 20):
            return "SETUP_FAILED st-server is not listening"
        util_cmd += ["--remote", f"127.0.0.1:{SERVER_PORT}"]
    with util_log.open("wb") as fh:
        # cwd: semihosting file calls of st-util are limited to its working directory
        util = procs["util"] = subprocess.Popen(util_cmd, stdin=rd, stdout=fh, stderr=subprocess.STDOUT,
                                                env=env, cwd=logdir)
    if not wait_for(util_log, "Listening at *:", util, 20):
        return "SETUP_FAILED st-util is not listening"
    with gdb_log.open("wb") as fh:
        procs["gdb"] = subprocess.Popen(
            [str(GDB), "-nx", "-batch", "-ex", "set confirm off",
             "-ex", f"target remote 127.0.0.1:{GDB_PORT}",
             "-ex", "monitor reset",      # software reset with halt: the firmware no longer runs
             "-ex", "maintenance flush register-cache",
             "-ex", f"set {{unsigned short}}{CODE_ADDR:#x} = 0x2006",
             "-ex", f"set {{unsigned short}}{CODE_ADDR + 2:#x} = 0xbeab",
             "-ex", f"set {{unsigned short}}{CODE_ADDR + 4:#x} = 0xe7fc",
             "-ex", f"x/3xh {CODE_ADDR:#x}",
             "-ex", "set {unsigned int}0x20002010 = 0",
             "-ex", "set {unsigned int}0x20002014 = 0x20002020",
             "-ex", "set {unsigned int}0x20002018 = 1",
             "-ex", "x/3wx 0x20002010",
             "-ex", "set $r1 = 0x20002010",
             "-ex", f"set $sp = {STACK_ADDR:#x}",
             "-ex", f"set $pc = {CODE_ADDR:#x}",
             "-ex", "info registers pc sp xpsr",
             "-ex", "continue"],
            stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT)
    if not wait_for(util_log, CALL_TEXT, util, 20):
        return "SETUP_FAILED no SYS_READ call in the log of st-util"
    time.sleep(1.0)
    # R0=6 in the log shows that movs has run, and st-util only makes the call after it has read
    # the BKPT 0xAB at the PC; the read-back by gdb (x/3xh) is in the gdb log, once gdb has flushed it.
    if log_text(util_log).count("Do semihosting") != 1:
        return "SETUP_FAILED more than one semihosting call: the read did not block"
    if util.poll() is not None:
        return f"SETUP_FAILED st-util ended before the signal, rc={util.returncode}"
    if procs["gdb"].poll() is not None:
        return f"SETUP_FAILED gdb ended before the signal, rc={procs['gdb'].returncode}"
    if mode == "remote" and procs["server"].poll() is not None:
        return f"SETUP_FAILED st-server ended before the signal, rc={procs['server'].returncode}"

    def by_signal(rc: int) -> bool:
        return rc == (1 if sig == signal.SIGINT else 0) and f"Receive signal {int(sig)}." in log_text(util_log)

    t0 = time.monotonic()
    util.send_signal(sig)
    try:
        rc = util.wait(timeout=WAIT_S)
        kind = "EXITED" if by_signal(rc) else "UNEXPECTED_EXIT"
        return f"{kind} rc={rc} after {time.monotonic() - t0:.2f} s"
    except subprocess.TimeoutExpired:
        pass
    if util.poll() is not None:
        return f"UNEXPECTED_EXIT rc={util.returncode} just after {WAIT_S} s"
    t1 = time.monotonic()
    try:
        os.write(wr, b"A")
    except BrokenPipeError:
        return "UNEXPECTED_EXIT st-util closed stdin just before the byte was written"
    try:
        rc = util.wait(timeout=WAIT_S)
        kind = "EXITED_AFTER_INPUT" if by_signal(rc) else "UNEXPECTED_EXIT"
        return f"{kind} rc={rc}, {time.monotonic() - t1:.2f} s after the byte, {time.monotonic() - t0:.2f} s after the signal"
    except subprocess.TimeoutExpired:
        return "NOT_EXITED (still running after the signal and one byte of input)"


def cycle(mode: str, sig: signal.Signals, bindir: Path, env: dict, logdir: Path, index: int) -> tuple[bool, str]:
    """One cycle. Returns (probe answers, result)."""
    tag = f"{index:02d}-{mode}"
    procs: dict = {"server": None, "util": None, "gdb": None}
    rd, wr = os.pipe()
    result = "SETUP_FAILED exception"
    ended = {}
    try:
        try:
            result = signal_part(mode, sig, bindir, env, logdir, tag, procs, rd, wr)
        finally:
            os.close(wr)   # EOF first: it ends a read that the signal did not end
            os.close(rd)
            try:
                ended["st-util"] = stop(procs["util"])
            finally:
                try:
                    if procs["gdb"] is not None:
                        try:
                            procs["gdb"].wait(timeout=10)
                            ended["gdb"] = f"rc={procs['gdb'].returncode}"
                        except subprocess.TimeoutExpired:
                            ended["gdb"] = stop(procs["gdb"])
                finally:
                    ended["st-server"] = stop(procs["server"])
    finally:
        (logdir / f"{tag}-cleanup.txt").write_text("".join(f"{k}: {v}\n" for k, v in ended.items()))
    if "killed" in ended.values():
        result += " [cleanup needed SIGKILL]"
    time.sleep(1.0)
    ok, text = probe_ok(bindir, env)
    (logdir / f"{tag}-st-info.log").write_text(text)
    return ok, result


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--log-dir", required=True)
    ap.add_argument("--stlink-bin", required=True, help="directory with st-util, st-info and st-server")
    ap.add_argument("--chips-dir", required=True, help="chip description directory of that build")
    ap.add_argument("--modes", default="local,remote")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--signal", choices=("INT", "TERM"), default="INT")
    ap.add_argument("--expect-local", default="EXITED", choices=("EXITED", "EXITED_AFTER_INPUT"))
    ap.add_argument("--expect-remote", default="EXITED", choices=("EXITED", "EXITED_AFTER_INPUT"))
    args = ap.parse_args()
    for s in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, lambda *_: sys.exit(143))   # run the finally blocks
    bindir = Path(args.stlink_bin).resolve()
    env = dict(os.environ, STLINK_CHIPS_DIR=str(Path(args.chips_dir).resolve()))
    sig = signal.SIGINT if args.signal == "INT" else signal.SIGTERM
    modes = args.modes.split(",")
    expect = {"local": args.expect_local, "remote": args.expect_remote}
    for mode in modes:
        if mode not in expect:
            ap.error(f"unknown mode {mode}")
    if args.repeat < 1:
        ap.error("--repeat must be at least 1")
    for tool in ("st-util", "st-info", "st-server"):
        if not (bindir / tool).is_file():
            ap.error(f"{bindir / tool} not found")
    if not GDB.is_file():
        ap.error(f"{GDB} not found")
    logdir = (Path(args.log_dir) / time.strftime("semihost-%Y%m%d-%H%M%S")).resolve()
    logdir.mkdir(parents=True)
    version = subprocess.run([str(bindir / "st-util"), "--version"], capture_output=True, text=True, env=env)
    digest = hashlib.sha256((bindir / "st-util").read_bytes()).hexdigest()
    (logdir / "00-st-util-version.txt").write_text(f"{version.stdout}{version.stderr}sha256 of st-util: {digest}\n")
    ok, text = probe_ok(bindir, env)
    (logdir / "00-st-info-before.log").write_text(text)
    if not ok:
        print("the probe does not answer before the first cycle, nothing run")
        return 2
    lines = [f"signal {sig.name}, expected: " + ", ".join(f"{m} {expect[m]}" for m in modes)]
    index = 0
    dead = False
    unexpected = 0
    for mode in modes:
        for attempt in range(1, args.repeat + 1):
            index += 1
            ok, res = cycle(mode, sig, bindir, env, logdir, index)
            as_expected = res.split()[0] == expect[mode]
            unexpected += not as_expected
            line = (f"{index:02d} {mode:<6} attempt {attempt}: {'PROBE_OK' if ok else 'PROBE_HUNG'} {res}"
                    f"{'' if as_expected else '   <-- not ' + expect[mode]}")
            print(line, flush=True)
            lines.append(line)
            if not ok:
                dead = True
                break
        if dead:
            break
    lines.append("STOPPED: the probe no longer answers" if dead else "the probe answered after every cycle")
    lines.append(f"{unexpected} of {index} cycles did not give the expected result")
    (logdir / "SUMMARY.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines[-2:]))
    print(f"logs: {logdir}")
    return 1 if dead or unexpected else 0


if __name__ == "__main__":
    sys.exit(main())
