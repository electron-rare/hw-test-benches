#!/usr/bin/env python3
"""Record one bench sequence from a serial port and check it.

usage: python3 -I capture.py PORT {base|pr} OUTFILE [--timeout SECONDS]

Start it, then reset the board: it keeps what follows the last START line and
stops at the first complete report block after it, or at an ERROR= line.
OUTFILE is written if the capture is well formed (complete block, CRC, variant,
SHA, setup of every case), whether or not the observations match the
predictions. Otherwise the data goes to OUTFILE.partial. Neither file is ever
overwritten. The port is opened raw at 115200 8N1; DTR and RTS are never driven
by this script.

Exit status: 0 written, the six cases judged and as predicted; 3 written but away
from a prediction; 4 written, as predicted but at least one case INCONCLUSIVE;
1 no well formed capture; 2 usage.
The timeout is 180 s unless given.
"""
import math
import os
import select
import sys
import termios
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import analyze  # noqa: E402  (-I drops the script directory from sys.path)

DEFAULT_TIMEOUT = 180.0


def open_port(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    attr = termios.tcgetattr(fd)
    attr[0] = 0                                             # iflag
    attr[1] = 0                                             # oflag
    attr[2] = termios.CS8 | termios.CREAD | termios.CLOCAL  # no HUPCL
    attr[3] = 0                                             # lflag
    attr[4] = attr[5] = termios.B115200
    attr[6][termios.VMIN] = 0
    attr[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, attr)
    # Anything buffered before this point is from an older run.
    termios.tcflush(fd, termios.TCIFLUSH)
    return fd


def sequence(data):
    """Return (text from the last START, finished) from the raw bytes."""
    lines = data.decode("latin-1").replace("\r", "").split("\n")
    complete = lines[:-1]  # the last element is not newline-terminated yet
    starts = [i for i, s in enumerate(complete)
              if s.startswith("START=PLL1676 ")]
    if not starts:
        # The firmware sends ERROR= instead of START.
        for i, line in enumerate(complete):
            if line.startswith("ERROR="):
                return "\n".join(complete[:i + 1]) + "\n", True
        return "\n".join(lines), False
    begun = False
    for i in range(starts[-1], len(complete)):
        line = complete[i]
        if line.startswith("ERROR=") or (begun and line == "END=OK"):
            return "\n".join(complete[starts[-1]:i + 1]) + "\n", True
        begun = begun or line == "BEGIN=PLL1676"
    return "\n".join(lines[starts[-1]:]), False


def capture(fd, timeout):
    """Return (text, failure); failure is None once a sequence is complete."""
    data, deadline = b"", time.monotonic() + timeout
    text, eof = "", False
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            why = "timeout without a complete block"
            if eof:
                why += " (the port returned end of file: disconnected?)"
            return text, why
        try:
            if not select.select([fd], [], [], min(left, 1.0))[0]:
                continue
            chunk = os.read(fd, 4096)
        except BlockingIOError:
            continue
        except OSError as err:
            return text, "read error: %s" % err
        eof = not chunk
        if eof:
            time.sleep(0.01)
            continue
        data += chunk
        text, finished = sequence(data)
        if finished:
            return text, None


def parse_timeout(text):
    """Return a finite positive number of seconds, or None."""
    try:
        value = float(text)
    except ValueError:
        return None
    return value if math.isfinite(value) and value > 0 else None


def save(path, text):
    with open(path, "x", encoding="latin-1") as f:
        f.write(text)


def main(argv):
    timeout = DEFAULT_TIMEOUT
    if len(argv) == 5 and argv[3] == "--timeout":
        timeout, argv = parse_timeout(argv[4]), argv[:3]
    if len(argv) != 3 or argv[1] not in analyze.SHA or timeout is None:
        print(__doc__, file=sys.stderr)
        return analyze.EXIT_USAGE
    port, variant, out = argv
    for path in (out, out + ".partial"):
        if os.path.exists(path):
            print("error: %s exists, refusing to overwrite" % path,
                  file=sys.stderr)
            return analyze.EXIT_REJECTED
    try:
        fd = open_port(port)
    except (OSError, termios.error) as err:
        print("error: %s: %s" % (port, err), file=sys.stderr)
        return analyze.EXIT_REJECTED
    print("listening on %s, reset the board now" % port, flush=True)
    try:
        text, failure = capture(fd, timeout)
    finally:
        os.close(fd)
    data = None
    try:
        # A firmware ERROR= line says more than the end of the capture.
        if failure is None or "\nERROR=" in "\n" + text:
            data = analyze.parse(text, variant)
        if failure is not None:
            raise analyze.CaptureError(failure)
    except analyze.CaptureError as err:
        try:
            save(out + ".partial", text)
        except OSError as werr:
            print("rejected: %s" % err, file=sys.stderr)
            print("error: cannot write: %s" % werr, file=sys.stderr)
            return analyze.EXIT_REJECTED
        print("rejected: %s (kept in %s.partial)" % (err, out),
              file=sys.stderr)
        return analyze.EXIT_REJECTED
    try:
        save(out, text)
    except OSError as err:
        print("error: cannot write: %s" % err, file=sys.stderr)
        return analyze.EXIT_REJECTED
    print("written: %s (CLOCK=%s)" % (out, data["clock"]))
    for case, note in data["notes"].items():
        print("INFO %s: %s" % (case, note))
    if not data["idcode"]:
        print("INFO DBGMCU_IDCODE reads 0: device not identified")
    for case, why in data["inconclusive"].items():
        print("INCONCLUSIVE %s: %s" % (case, why))
    for diff in data["diffs"]:
        print("DIFF " + diff)
    return analyze.exit_status(data["diffs"], data["inconclusive"])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
