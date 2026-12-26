#!/usr/bin/env python3
"""Does the ST-LINK stop answering after st-util is interrupted?

Observed once on 2026-12-26 with stlink `testing` a3b7dac, ST-LINK/V2-1
V2J33S25, STM32F070RB: gdb sent `detach` (unanswered by st-util) and `vKill`,
st-util logged "cannot recv: -2", and a SIGINT reached st-util while it was
resuming the core. Afterwards every USB command to the probe timed out until
the probe was unplugged.

This script separates the two suspects, the `detach` session and the timing
of the signal. It runs the variants below in order and stops at the first one
after which the probe no longer answers. Nothing is written to the flash: gdb
only connects, and st-util resets and halts the target as on any connection.

  quit-late    : gdb closes the connection, SIGINT 3 s later
  detach-late  : gdb sends detach, SIGINT 3 s later
  quit-early   : gdb closes the connection, SIGINT at once
  detach-early : gdb sends detach, SIGINT at once (the case observed)

Each variant is run --repeat times. Standard library only; run with python3 -I.
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

WORK = Path.home() / "code/_workspaces/contrib-2026-12-26"
BIN = WORK / "stlink-build/bin"
GDB = Path.home() / ".platformio/packages/toolchain-gccarmnoneeabi/bin/arm-none-eabi-gdb"
ENV = dict(os.environ, STLINK_CHIPS_DIR=str(WORK / "stlink-src/config/chips"))
SIGNAL = signal.SIGINT
VERBOSE = ["-v"]
PORT = 4242


def probe_ok() -> tuple[bool, str]:
    """True if st-info sees exactly one probe with the STM32F07x behind it."""
    try:
        out = subprocess.run([str(BIN / "st-info"), "--probe"], capture_output=True, text=True, env=ENV, timeout=60)
    except subprocess.TimeoutExpired:
        return False, "st-info timed out"
    text = out.stdout + out.stderr
    return "Found 1 stlink programmers" in text and "chipid:     0x448" in text, text


def run_variant(name: str, last_cmd: str, delay: float, logdir: Path, index: int) -> str:
    log = logdir / f"{index:02d}-{name}-st-util.log"
    with log.open("wb") as fh:
        server = subprocess.Popen([str(BIN / "st-util"), *VERBOSE, "-p", str(PORT), "--multi"],
                                  stdout=fh, stderr=subprocess.STDOUT, env=ENV)
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and server.poll() is None and "Listening at *:" not in log.read_text(errors="replace"):
            time.sleep(0.1)
        if server.poll() is not None or "Listening at *:" not in log.read_text(errors="replace"):
            return "SERVER_NOT_LISTENING"
        gdb = subprocess.run([str(GDB), "-nx", "-batch", "-ex", "set confirm off",
                              "-ex", f"target remote 127.0.0.1:{PORT}", "-ex", last_cmd],
                             capture_output=True, text=True, timeout=60)
        (logdir / f"{index:02d}-{name}-gdb.log").write_text(f"rc={gdb.returncode}\n{gdb.stdout}{gdb.stderr}")
        time.sleep(delay)
        sent = time.strftime("%H:%M:%S")
        server.send_signal(SIGNAL)
        try:
            rc = server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            rc = "still running after 15 s"
    finally:
        if server.poll() is None:
            server.kill()
            server.wait()
    with log.open("a") as fh:
        fh.write(f"\n# {SIGNAL.name} sent at {sent}, {delay} s after gdb returned; st-util exit: {rc}\n")
    time.sleep(1.0)
    ok, text = probe_ok()
    (logdir / f"{index:02d}-{name}-st-info.log").write_text(text)
    return f"PROBE_OK st-util-exit={rc}" if ok else f"PROBE_HUNG st-util-exit={rc}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--log-dir", required=True)
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--variants", default="quit-late,detach-late,quit-early,detach-early",
                    help="comma separated list of variants to run, in order")
    ap.add_argument("--signal", choices=("INT", "TERM"), default="INT",
                    help="signal sent to st-util (default INT)")
    ap.add_argument("--quiet", action="store_true",
                    help="run st-util without -v: its log is then nearly empty, "
                         "but the timing is the one of normal use")
    ap.add_argument("--chips-dir", default=None,
                    help="chip description directory to use with --stlink-bin "
                         "(for a build that is not installed)")
    ap.add_argument("--stlink-bin", default=None,
                    help="directory of another stlink build to test (st-util, st-info), e.g. a released one; "
                         "its own chip files are used")
    args = ap.parse_args()
    global BIN, ENV
    global SIGNAL, VERBOSE
    SIGNAL = signal.SIGINT if args.signal == "INT" else signal.SIGTERM
    VERBOSE = [] if args.quiet else ["-v"]
    if args.stlink_bin:
        BIN = Path(args.stlink_bin).resolve()
        ENV = {k: v for k, v in os.environ.items() if k != "STLINK_CHIPS_DIR"}
        if args.chips_dir:
            ENV["STLINK_CHIPS_DIR"] = str(Path(args.chips_dir).resolve())
    logdir = Path(args.log_dir).resolve() / time.strftime("sigint-%Y%m%d-%H%M%S")
    logdir.mkdir(parents=True)
    ok, text = probe_ok()
    if not ok:
        print("the probe does not answer before the test: replug it first", file=sys.stderr)
        (logdir / "00-before-st-info.log").write_text(text)
        return 2
    known = {"quit-late": ("disconnect", 3.0), "detach-late": ("detach", 3.0),
             "quit-early": ("disconnect", 0.0), "detach-early": ("detach", 0.0)}
    wanted = [name for name in args.variants.split(",") if name]
    if not wanted or any(name not in known for name in wanted):
        print(f"unknown variant in {wanted}; known: {sorted(known)}", file=sys.stderr)
        return 2
    variants = [(name, *known[name]) for name in wanted]
    version = subprocess.run([str(BIN / "st-util"), "--version"], capture_output=True, text=True, env=ENV)
    (logdir / "00-st-util-version.txt").write_text(version.stdout + version.stderr)
    index = 0
    lines = []
    hung = False
    for name, last_cmd, delay in variants:
        for attempt in range(1, args.repeat + 1):
            index += 1
            result = run_variant(name, last_cmd, delay, logdir, index)
            line = f"{index:02d} {name:13s} attempt {attempt}: {result}"
            print(line, flush=True)
            lines.append(line)
            if not result.startswith("PROBE_OK"):
                hung = True
                break
        if hung:
            break
    lines.append("stopped at the first variant that left the probe unusable" if hung else "no variant left the probe unusable")
    (logdir / "SUMMARY.txt").write_text("\n".join(lines) + "\n")
    print(lines[-1], f"\nlogs: {logdir}", flush=True)
    return 1 if hung else 0


if __name__ == "__main__":
    sys.exit(main())
