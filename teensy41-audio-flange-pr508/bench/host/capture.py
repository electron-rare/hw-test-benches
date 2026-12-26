"""Send RUN to the bench sketch and save what it prints.

    python3 -I capture.py /dev/cu.usbmodemXXXX capture_base.txt

Only for a board already running the bench sketch. The output file is written
only if the parser of reference.py (same directory) accepts the whole capture;
otherwise what was received goes to FILE.partial (FILE.partial.1, ... if that
exists) and the exit code is not zero. Model checks are left to reference.py.

Exit codes: 0 complete, 1 port or file error, 2 usage, 3 timeout,
4 invalid capture.
"""
import importlib.util
import os
import re
import select
import sys
import termios
import time

IDLE_TIMEOUT = 15.0    # seconds without a byte (the sketch gives up after 10)
TOTAL_TIMEOUT = 180.0  # seconds for the whole capture
MAX_BYTES = 8 * 1024 * 1024
FOOTER = re.compile(rb"\nEND cases=(\d+) tx_dropped=(\d+)\r?\n")


def load_reference():
    # "python3 -I" leaves the script directory out of sys.path.
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "reference.py")
    spec = importlib.util.spec_from_file_location("reference", path)
    module = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True
    spec.loader.exec_module(module)
    return module


def open_port(path):
    """Open in raw 8N1 mode, without any flow control."""
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        iflag, oflag, cflag, lflag, _, _, cc = termios.tcgetattr(fd)
        iflag &= ~(termios.IGNBRK | termios.BRKINT | termios.IGNPAR
                   | termios.PARMRK | termios.INPCK | termios.ISTRIP
                   | termios.INLCR | termios.IGNCR | termios.ICRNL
                   | termios.IXON | termios.IXOFF | termios.IXANY)
        oflag &= ~termios.OPOST
        lflag &= ~(termios.ECHO | termios.ECHONL | termios.ICANON
                   | termios.ISIG | termios.IEXTEN)
        cflag &= ~(termios.CSIZE | termios.PARENB | termios.CSTOPB)
        cflag &= ~getattr(termios, "CRTSCTS", 0)
        if sys.platform == "darwin":
            # CDTR_IFLOW, CDSR_OFLOW, CCAR_OFLOW from <sys/termios.h>
            cflag &= ~(0x00040000 | 0x00080000 | 0x00100000)
        cflag |= termios.CS8 | termios.CLOCAL | termios.CREAD
        cc[termios.VMIN], cc[termios.VTIME] = 1, 0
        # USB serial ignores the speed, except 134 baud, which makes a Teensy
        # reboot into its bootloader. A single tcsetattr sets it together with
        # everything else, so an inherited speed is never applied again.
        termios.tcsetattr(fd, termios.TCSANOW,
                          [iflag, oflag, cflag, lflag, termios.B115200,
                           termios.B115200, cc])
        termios.tcflush(fd, termios.TCIOFLUSH)
    except BaseException:
        os.close(fd)
        raise
    return fd


def receive(fd, buf):
    """Append to buf, which the caller keeps if this raises.
    Return (footer match or None, reason)."""
    command = b"RUN\n"
    start = last = time.monotonic()
    while command:
        if not select.select([], [fd], [], IDLE_TIMEOUT)[1]:
            return None, "port not writable"
        command = command[os.write(fd, command):]
    while True:
        now = time.monotonic()
        if now - start > TOTAL_TIMEOUT:
            return None, "total timeout"
        if now - last > IDLE_TIMEOUT:
            return None, "no data for %.0f s" % IDLE_TIMEOUT
        if not select.select([fd], [], [], 0.5)[0]:
            continue
        chunk = os.read(fd, 65536)
        if not chunk:
            return None, "port closed"
        last = now
        tail = max(0, len(buf) - 64)
        buf += chunk
        match = FOOTER.search(buf, tail)
        if match:
            return match, ""
        if len(buf) > MAX_BYTES:
            return None, "capture too large"


def validate(buf, footer):
    """Return (capture bytes, ""), or (None, reason)."""
    start = buf.find(b"BENCH flange ")
    if start < 0:
        return None, "no BENCH header"
    data = bytes(buf[start:footer.end()]).replace(b"\r\n", b"\n")
    try:
        load_reference().parse(data.decode("ascii"))
    except ValueError as err:  # includes UnicodeDecodeError
        return None, str(err)
    return data, ""


def keep_partial(out, buf, reason):
    name, n = out + ".partial", 0
    while os.path.exists(name):
        n += 1
        name = "%s.partial.%d" % (out, n)
    with open(name, "xb") as fh:
        fh.write(buf)
    print("incomplete: %s (%d bytes kept in %s)" % (reason, len(buf), name))


def main(argv):
    if len(argv) != 2:
        print(__doc__)
        return 2
    port, out = argv
    if os.path.exists(out):
        print("refusing to overwrite", out)
        return 1
    buf, saved, code, reason = bytearray(), False, 1, "interrupted"
    try:
        fd = open_port(port)
        try:
            footer, reason = receive(fd, buf)
        finally:
            os.close(fd)
        if footer is None:
            code = 3
        else:
            data, reason = validate(buf, footer)
            code = 4
            if data is not None:
                with open(out, "xb") as fh:
                    fh.write(data)
                saved, code = True, 0
                print("complete: %d bytes, %s cases, %s"
                      % (len(data), footer.group(1).decode(), out))
    except (OSError, termios.error) as err:
        code, reason = 1, "error: %s" % err
    finally:
        # Also runs on Ctrl-C or an unexpected exception.
        if not saved:
            if buf:
                try:
                    keep_partial(out, buf, reason)
                except OSError as err:
                    print("cannot save partial capture:", err)
            else:
                print("nothing received:", reason)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
