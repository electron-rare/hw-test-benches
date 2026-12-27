#!/usr/bin/env python3
"""Runs the OpenOCD command `test_swd_batch W R` on a CY8CKIT-059, one OpenOCD session per batch.

Two binaries carry the same command and differ only in src/jtag/drivers/kitprog.c:
`master` (3afb6b9) and `ps2` (Gerrit 10618 patch set 2, c27f4a1). Nothing is programmed:
a session resets and halts the PSoC 5LP, writes zero to DP SELECT, reads DPIDR, then lets
the target run again.

Session, in the order of the earlier series on firmware 2.11: listeners off, `kitprog
init_acquire_psoc`, init, `kitprog info`, `reset halt`, `poll off`, `psoc5lp.dap apreg 0 0`,
`psoc5lp.dap dpreg 0`, the batch, then `poll on`, `reset run`, 250 ms, `poll`, `targets`.
Unlike that series, the debug level stays at its default and LIBUSB_DEBUG is not set, so
the timing of the transfers may differ and their lengths are not captured. The binaries
are a new build of the same sources, not the files of that series.

Result of a batch:
  OK        the command printed "W writes, R reads and next DPIDR OK" and the target ran again;
  FAIL ...  anything else, with the first error line of OpenOCD (or "no result line").
After a FAIL the script waits, then opens a plain session with master (a 1/1 batch, `reset
run`, `targets`) to see whether the probe is in sync and the target runs again. If they do not after --recover-tries
sessions, the run stops: the probe may need to be unplugged.

Each session must report the firmware given with --firmware (default 2.21), or the run
stops before any batch.

Plans (--plan):
  witness  1/1 on both drivers (known good, run first)
  key      20/28 three times, then 24/8 and 8/24, alternating the drivers
  tail     59/1 on both drivers; on 2.11 it left the probe out of sync, so run it last
  aligned  on ps2 only: every W, R >= 1 with W + R <= 60 and 5W + R a multiple of 64
           (30 pairs), then the eight pairs of the 2.11 series that give one byte below and above
           64, 128, 192 and 256 bytes OUT
  edges    on master: the two pairs where both lengths are multiples of 64, and the eight
           neighbours
The byte counts are computed (5W + R out, W + 5R in); USB transfers are not captured here.

Standard library only; run with python3 -I.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
BIN = {"master": HERE / "build-master-util/src/openocd", "ps2": HERE / "build-ps2-util/src/openocd"}
TCL = HERE / "master-util/tcl"       # the scripts are the same in both trees
SESSION_S = 40                       # limit of one OpenOCD session
OK_RE = re.compile(r"(\d+) writes, (\d+) reads and next DPIDR OK \(0x([0-9a-f]+)\)")
FW_RE = re.compile(r"KitProg v(\d+\.\d+)")
RUNNING_RE = re.compile(r"psoc5lp\.cpu\s+cortex_m\s+little\s+psoc5lp\.cpu\s+running")
SERIAL_RE = re.compile(r"\b[0-9A-Fa-f]{16,}\b")
NEAR = [(2, 53), (2, 55), (20, 27), (20, 29), (34, 21), (34, 23), (50, 5), (50, 7)]   # as in the 2.11 series

PREAMBLE = """
gdb_port disabled
tcl_port disabled
telnet_port disabled
source [find interface/kitprog.cfg]
kitprog init_acquire_psoc
source [find target/infineon/psoc5lp.cfg]
init
kitprog info
"""


WITNESS = """
reset halt
poll off
psoc5lp.dap apreg 0 0
psoc5lp.dap dpreg 0
echo [psoc5lp.dap test_swd_batch 1 1]
poll on
reset run
sleep 250
poll
echo [targets]
"""


def session(binary: Path, body: str, log: Path) -> tuple[int | None, str]:
    """Run one OpenOCD session. Returns (exit code or None on timeout, output without serial numbers)."""
    cfg = log.with_suffix(".cfg")
    cfg.write_text(PREAMBLE + body + "\nshutdown\n")
    raw = log.with_suffix(".raw")
    with raw.open("wb") as fh:
        proc = subprocess.Popen([str(binary), "-s", str(TCL), "-f", str(cfg)], stdin=subprocess.DEVNULL,
                                stdout=fh, stderr=subprocess.STDOUT)
        try:
            rc = proc.wait(SESSION_S)
            end = ""
        except subprocess.TimeoutExpired:
            proc.terminate()                      # lets OpenOCD close the probe
            try:
                proc.wait(5)
                end = f"\n[bench] no end after {SESSION_S} s, OpenOCD terminated\n"
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(10)
                end = f"\n[bench] no end after {SESSION_S} s, OpenOCD killed\n"
            rc = None
    text = raw.read_text(errors="replace") + end
    raw.unlink()
    text = SERIAL_RE.sub("<serial>", text).replace(str(Path.home()), "<home>")
    log.write_text(f"[bench] exit code: {rc}\n{text}")
    return rc, text


def batch(driver: str, writes: int, reads: int, logdir: Path, tag: str, firmware: str) -> str:
    body = f"""
reset halt
poll off
psoc5lp.dap apreg 0 0
psoc5lp.dap dpreg 0
echo "KP_BATCH {writes} {reads}"
echo [psoc5lp.dap test_swd_batch {writes} {reads}]
echo "KP_AFTER"
poll on
reset run
sleep 250
poll
echo [targets]
"""
    rc, text = session(BIN[driver], body, logdir / f"{tag}.log")
    fw = FW_RE.search(text)
    if fw and fw.group(1) != firmware:
        return f"WRONG_FIRMWARE {fw.group(1)}"
    timeout = "TIMEOUT of the session; " if rc is None else ""
    if "KP_BATCH" not in text:
        return f"FAIL {timeout}before the batch: " + first_error(text)
    ok = OK_RE.search(text)
    if ok and (int(ok.group(1)), int(ok.group(2))) == (writes, reads):
        after = "target running" if RUNNING_RE.search(text) and rc == 0 else \
            f"BUT after the batch: exit code {rc}, target not reported running"
        return f"OK dpidr=0x{ok.group(3)}, {after}"
    return f"FAIL {timeout}" + first_error(text.split("KP_BATCH", 1)[1])


def first_error(text: str) -> str:
    for line in text.splitlines():
        if "Error:" in line or "expected 0x" in line or "failed" in line.lower() or "[bench]" in line:
            return line.strip()[:160]
    return "no result line"


def recover(logdir: Path, tag: str, tries: int) -> int:
    """Number of the plain session after which probe and target answered, 0 if none did."""
    for n in range(1, tries + 1):
        time.sleep(3)
        rc, text = session(BIN["master"], WITNESS, logdir / f"{tag}-recover{n}.log")
        if rc == 0 and RUNNING_RE.search(text) and "1 writes, 1 reads and next DPIDR OK" in text:
            return n
    return 0


def plan_pairs(name: str) -> list[tuple[str, int, int]]:
    aligned = [(w, r) for w in range(1, 60) for r in range(1, 61 - w) if (5 * w + r) % 64 == 0]
    near = NEAR
    both = [(w, r) for w, r in aligned if (w + 5 * r) % 64 == 0]
    if name == "witness":
        return [("master", 1, 1), ("ps2", 1, 1)]
    if name == "key":
        return [(d, w, r) for w, r in ((20, 28), (20, 28), (20, 28), (24, 8), (8, 24)) for d in ("master", "ps2")]
    if name == "tail":
        return [("master", 59, 1), ("ps2", 59, 1)]
    if name == "aligned":
        return [("ps2", w, r) for w, r in aligned + near]
    if name == "edges":
        return [("master", w, r) for w, r in both + near]
    raise SystemExit(f"unknown plan {name}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--log-dir", required=True)
    ap.add_argument("--plan", required=True, help="key, aligned, edges, or several separated by commas")
    ap.add_argument("--firmware", default="2.21")
    ap.add_argument("--recover-tries", type=int, default=3)
    ap.add_argument("--retry", action="store_true",
                    help="use the builds with the candidate change that repeats a control transfer without status byte")
    ap.add_argument("--pause", action="store_true",
                    help="use the diagnostic builds: same sources plus usleep(20000) before each USB control "
                         "transfer of kitprog.c (on firmware 2.21 the unmodified drivers rarely get through init)")
    ap.add_argument("--list", action="store_true", help="print the batches of the plan and exit")
    args = ap.parse_args()
    pairs = [p for name in args.plan.split(",") for p in plan_pairs(name)]
    if args.list:
        for d, w, r in pairs:
            print(f"{d} {w}/{r}: {5 * w + r} OUT, {w + 5 * r} IN")
        print(len(pairs), "batches")
        return 0
    if args.retry:
        BIN["master"] = HERE / "build-fix-util/src/openocd"
        BIN["ps2"] = HERE / "build-fixps2-util/src/openocd"
    if args.pause:
        BIN["master"] = HERE / "build-diag-util/src/openocd"
        BIN["ps2"] = HERE / "build-diagps2-util/src/openocd"
    for b in BIN.values():
        if not b.is_file():
            raise SystemExit(f"{b} not found")
    logdir = Path(args.log_dir) / time.strftime("kp221-%Y%m%d-%H%M%S")
    logdir.mkdir(parents=True)
    lines = ["builds: " + ("diagnostic, 20 ms before each control transfer" if args.pause else
                          "candidate retry of control transfers" if args.retry else "unmodified drivers")]
    lines += [f"{d}: sha256 {hashlib.sha256(b.read_bytes()).hexdigest()}" for d, b in BIN.items()]

    def note(line: str) -> None:
        print(line, flush=True)
        lines.append(line)
        (logdir / "SUMMARY.txt").write_text("\n".join(lines) + "\n")

    rc, text = session(BIN["master"], "reset run\nsleep 250\npoll\necho [targets]\n", logdir / "00-before.log")
    fw = FW_RE.search(text)
    hw = re.search(r"Hardware version: (\d+)", text)
    note(f"before: exit code {rc}, KitProg {fw.group(1) if fw else '?'}, hardware {hw.group(1) if hw else '?'}, "
         f"target {'running' if RUNNING_RE.search(text) else 'NOT reported running'}")
    if rc != 0 or not fw or fw.group(1) != args.firmware or not RUNNING_RE.search(text):
        note("the board is not in the expected state, nothing run")
        return 2
    failed = 0
    for index, (driver, w, r) in enumerate(pairs, 1):
        tag = f"{index:02d}-{driver}-{w}-{r}"
        result = batch(driver, w, r, logdir, tag, args.firmware)
        line = f"{index:02d} {driver:<6} {w:>2}/{r:<2} computed {5 * w + r:>3} OUT {w + 5 * r:>3} IN: {result}"
        if result.startswith("WRONG_FIRMWARE"):
            note(line)
            note("HALTED: unexpected firmware version")
            return 2
        if not result.startswith("OK") or "BUT" in result:
            failed += not result.startswith("OK")
            note(line)
            n = recover(logdir, tag, args.recover_tries)
            note(f"   recovery after {tag}: " + (f"probe and target answered at plain session {n}" if n else "NONE"))
            if not n:
                note("HALTED: no plain session ended with the target running; see the recover logs before "
                     "deciding whether the board has to be unplugged")
                return 1
        else:
            note(line)
    note(f"{len(pairs) - failed} of {len(pairs)} batches OK, {failed} failed (lengths are computed, not captured)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
