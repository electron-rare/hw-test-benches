#!/usr/bin/env python3
"""Record one bench sequence from a serial port and check it.

usage: python3 -I capture.py PORT {base|pr} OUTFILE [--timeout SECONDS]

Start it BEFORE resetting or flashing the board: it keeps what follows the
last START line and stops at the first complete report block after it.
OUTFILE is written only if the full validation of analyze.py accepts the
capture, REFRESHED timings included; otherwise the data goes to
OUTFILE.partial and the exit status is 1. Neither file is ever overwritten. The port is opened raw at
115200 8N1; DTR and RTS are never driven by this script.
"""
import os
import select
import sys
import termios
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import analyze  # noqa: E402  (-I drops the script directory from sys.path)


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
              if s.startswith("START=IWDG1669 ")]
    if not starts:
        return "\n".join(lines), False
    begun = False
    for i in range(starts[-1], len(complete)):
        line = complete[i]
        if line.startswith("ERROR=") or (begun and line == "END=OK"):
            return "\n".join(complete[starts[-1]:i + 1]) + "\n", True
        begun = begun or line == "BEGIN=IWDG1669"
    return "\n".join(lines[starts[-1]:]), False


def capture(fd, timeout):
    data, deadline = b"", time.monotonic() + timeout
    text, finished = "", False
    while not finished:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        if not select.select([fd], [], [], left)[0]:
            continue
        try:
            chunk = os.read(fd, 4096)
        except BlockingIOError:
            continue
        except OSError:
            break
        if not chunk:
            time.sleep(0.01)
            continue
        data += chunk
        text, finished = sequence(data)
    return text, finished


def main(argv):
    timeout = 60.0
    if len(argv) == 5 and argv[3] == "--timeout":
        timeout, argv = float(argv[4]), argv[:3]
    if len(argv) != 3 or argv[1] not in analyze.SHA:
        print(__doc__, file=sys.stderr)
        return 2
    port, variant, out = argv
    for path in (out, out + ".partial"):
        if os.path.exists(path):
            print("error: %s exists, refusing to overwrite" % path,
                  file=sys.stderr)
            return 1
    try:
        fd = open_port(port)
    except (OSError, termios.error) as err:
        print("error: %s: %s" % (port, err), file=sys.stderr)
        return 1
    print("listening on %s, reset or flash the board now" % port, flush=True)
    try:
        text, finished = capture(fd, timeout)
    finally:
        os.close(fd)
    try:
        if not finished:
            raise analyze.CaptureError("timeout without a complete block")
        analyze.load(text, variant)
    except analyze.CaptureError as err:
        with open(out + ".partial", "x", encoding="latin-1") as f:
            f.write(text)
        print("rejected: %s (kept in %s.partial)" % (err, out),
              file=sys.stderr)
        return 1
    with open(out, "x", encoding="latin-1") as f:
        f.write(text)
    print("accepted: %s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
