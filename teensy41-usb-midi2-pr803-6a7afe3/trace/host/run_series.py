#!/usr/bin/env python3
"""Repeat "re-attach test, then trace capture and decode". Standard library only.

Does not flash and deletes nothing. Stops at the first command that fails and
exits with its code. Appended to OUTDIR/SERIES.txt: one header line per
launch, one line per run. The trace is cumulative since boot, so a run is
paired with its report by its range of attachments, not by the file number.
--expect-start is the number of software re-attaches the board has done since
boot before this launch (0 right after a flash).

  python3 -I run_series.py --type midi2_x16 --runs 8 \\
      --usb-report PATH --probe PATH --hex PATH --outdir DIR [--expect-start N]

The board must already run the image given with --hex.
"""
import argparse
import datetime
import hashlib
import re
import shlex
import subprocess
import sys
import traceback
from pathlib import Path

DECODER = Path(__file__).resolve().parent / "trace_decode.py"
PER_REPORT = 6  # re-attaches of one "--test reenum": 3 rz and 3 rc


def run(cmd, output, timeout, errors=None):
    """Run cmd into new files (stderr with stdout unless errors is given);
    return its code, 124 on timeout, 127 if it could not be started."""
    with open(output, "xb") as out:
        err = open(errors, "xb") if errors else None
        try:
            return subprocess.run(cmd, stdout=out, stderr=err or subprocess.STDOUT,
                                  timeout=timeout).returncode
        except subprocess.TimeoutExpired:
            return 124
        except OSError as exc:
            (err or out).write(str(exc).encode())
            return 127
        finally:
            if err:
                err.close()


def next_number(outdir, kind):
    used = [int(m[1]) for p in outdir.iterdir()
            if (m := re.match(r"(?:trace|report)-%s-(\d+)\." % re.escape(kind), p.name))]
    return max(used, default=0) + 1


def log(a, text):
    line = "%s %s\n" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), text)
    with open(a.outdir / "SERIES.txt", "a") as f:
        f.write(line)
    print(line, end="", flush=True)


def by_hand(a, stem):
    """The commands that save the trace still held by the board."""
    trace = a.outdir / ("trace-%s-manual.txt" % stem)
    q = lambda p: shlex.quote(str(p))
    return ("The trace is still in the board: do not power-cycle or reflash the board first.\n"
            "Run by hand:\n  %s listen 60 > %s 2> %s\n  python3 -I %s %s"
            % (q(a.probe), q(trace), q(trace.with_suffix(".err")), q(DECODER), q(trace)))


def meaning(code):
    return {124: " (timed out)", 127: " (could not start)"}.get(code, "")


def reads(summary):
    """[(attachment, rc or rz, alternate read by the probe or "-"), ...]"""
    out = []
    for block in re.split(r"^(?=attachment \d+ \()", summary, flags=re.M):
        head = re.match(r"attachment (\d+) \((rc|rz)\)", block)
        if head:
            alt = re.search(r"probe GET_INTERFACE .*returns alternate (\d+)", block)
            out.append((int(head[1]), head[2], alt[1] if alt else "-"))
    return out


def one_run(a, stem, previous):
    """(exit code, attachments) of one run; logs it in SERIES.txt."""
    console = a.outdir / ("report-%s.log" % stem)
    trace = a.outdir / ("trace-%s.txt" % stem)
    decoded = a.outdir / ("trace-%s.decoded.txt" % stem)
    summary = a.outdir / ("trace-%s.summary.txt" % stem)
    fields = {"report": "not run", "trace": "not run", "decoder": "not run"}

    def done(code, message, attachments=None):
        log(a, "run %s: %s; %s" % (stem, "; ".join("%s=%s" % kv for kv in fields.items()),
                                  message))
        if code:
            print(by_hand(a, stem), flush=True)
        return code, attachments

    code = run([sys.executable, "-I", "-B", str(a.usb_report), "--variant", a.type,
                "--hex", str(a.hex), "--test", "reenum", "--outdir", str(a.outdir)],
               console, 900)
    written = re.findall(r"^written: (\S+)$", console.read_text(errors="replace"), re.M)
    fields["report"] = "%s (exit %d)" % (written[-1] if written else console.name, code)
    if code:
        return done(code, "STOPPED: usb_report exit %d%s" % (code, meaning(code)))
    if not written:
        return done(1, "STOPPED: usb_report named no report")
    code = run([str(a.probe), "listen", "60"], trace, 180, trace.with_suffix(".err"))
    fields["trace"] = "%s (exit %d)" % (trace.name, code)
    if code:
        return done(code, "STOPPED: probe exit %d%s, see %s"
                    % (code, meaning(code), trace.with_suffix(".err").name))
    code = run([sys.executable, "-I", "-B", str(DECODER), str(trace)], decoded, 300)
    fields["decoder"] = "exit %d" % code
    if code:
        return done(code, "STOPPED: decoder exit %d%s, see %s"
                    % (code, meaning(code), decoded.name))
    found = re.findall(r"^attachments since boot: (\d+)$", decoded.read_text(), re.M)
    if len(found) != 1:
        return done(1, "STOPPED: no attachment count in %s" % decoded.name)
    count = int(found[0])
    if count != previous + PER_REPORT:
        return done(1, "STOPPED: %d attachments, expected %d: board restarted, another "
                    "re-attach, or wrong --expect-start" % (count, previous + PER_REPORT))
    code = run([sys.executable, "-I", "-B", str(DECODER), "--only",
                "%d-%d" % (previous + 1, count), str(trace)], summary, 300)
    if code:
        return done(code, "STOPPED: decoder --only exit %d%s, see %s"
                    % (code, meaning(code), summary.name))
    got = reads(summary.read_text())
    if [(n, kind) for n, kind, _ in got] != list(zip(range(previous + 1, count + 1),
                                                     ["rz", "rc"] * 3)):
        return done(1, "STOPPED: attachments are not rz, rc three times, see %s" % summary.name)
    return done(0, "ok, attachments %d..%d = passes 1..%d; probe read %s"
                % (previous + 1, count, PER_REPORT,
                   " ".join("%d(%s)=%s" % g for g in got)), count)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--type", required=True, choices=("midi2", "midi2_x16", "midi2_serial"))
    ap.add_argument("--runs", required=True, type=int)
    ap.add_argument("--usb-report", required=True, type=Path)
    ap.add_argument("--probe", required=True, type=Path)
    ap.add_argument("--hex", required=True, type=Path)
    ap.add_argument("--outdir", required=True, type=Path)
    ap.add_argument("--expect-start", type=int, default=0,
                    help="software re-attaches since boot before this launch (default 0)")
    a = ap.parse_args()
    if a.runs < 1 or a.expect_start < 0:
        ap.error("--runs must be at least 1 and --expect-start at least 0")
    for path in (a.usb_report, a.probe, a.hex, DECODER):
        if not path.is_file():
            ap.error("no such file: %s" % path)
    a.probe = a.probe.resolve()
    a.outdir = a.outdir.resolve()
    a.outdir.mkdir(parents=True, exist_ok=True)
    first, previous = next_number(a.outdir, a.type), a.expect_start
    log(a, "series: type=%s hex_sha256=%s runs=%d expect_start=%d"
        % (a.type, hashlib.sha256(a.hex.read_bytes()).hexdigest(), a.runs, a.expect_start))
    for number in range(first, first + a.runs):
        stem = "%s-%02d" % (a.type, number)
        try:
            code, previous = one_run(a, stem, previous)
        except BaseException as exc:  # Ctrl-C included: leave a trace of the stop
            log(a, "run %s: STOPPED: %s %s" % (stem, type(exc).__name__, exc))
            print(by_hand(a, stem), flush=True)
            if isinstance(exc, KeyboardInterrupt):
                return 130
            traceback.print_exc()
            return 1
        if code:
            return code if code > 0 else 128 - code  # killed by a signal
    return 0


if __name__ == "__main__":
    sys.exit(main())
