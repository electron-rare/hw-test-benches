#!/usr/bin/env python3
"""List the control requests sent to the Teensy in a usbmon pcap.

  python3 -I pcap_setups.py CAPTURE.pcap [--address BUS:DEV]... [--allow-orphans]
  python3 -I pcap_setups.py --self-test

A device address is taken for the Teensy when a GET_DESCRIPTOR(device) answer
in the capture carries idVendor 0x16c0; --address adds others. One line per
submitted control transfer on endpoint 0, named as trace_decode.py does, with
times from the first packet of the capture, whatever its type. Other addresses
are counted. Exit codes: 0 ok (with --address, "0 control requests" included);
1 damaged capture, orphan completion or no Teensy request; 2 usage, file error
or unsupported format, big-endian captures included. Standard library only.
"""
import argparse
import contextlib
import importlib.util
import io
import struct
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True  # leave ../host untouched
_spec = importlib.util.spec_from_file_location(
    "trace_decode", Path(__file__).resolve().parent.parent / "host/trace_decode.py")
trace_decode = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(trace_decode)

HEADER = {189: 48, 220: 64}  # LINKTYPE_USB_LINUX, ..._MMAPPED
CONTROL = 2
MAGIC = {b"\xd4\xc3\xb2\xa1": ("<", 1e-6), b"\xa1\xb2\xc3\xd4": (">", 1e-6),
         b"\x4d\x3c\xb2\xa1": ("<", 1e-9), b"\xa1\xb2\x3c\x4d": (">", 1e-9)}


class Damaged(Exception):
    code = 1


class Unsupported(Exception):
    code = 2


def packets(raw):
    """(link type, [(time, packet bytes)])."""
    if len(raw) < 24 or raw[:4] not in MAGIC:
        raise Unsupported("not a classic pcap file (pcapng is not read)")
    order, unit = MAGIC[raw[:4]]
    if order == ">":
        raise Unsupported("big-endian pcap: written on a big-endian machine, its usbmon "
                          "headers are not read")
    link = struct.unpack_from(order + "I", raw, 20)[0]
    if link not in HEADER:
        raise Unsupported("link type %d, need 189 or 220 (usbmon)" % link)
    out, at = [], 24
    while at < len(raw):
        if at + 16 > len(raw):
            raise Damaged("truncated record header at offset %d" % at)
        sec, frac, kept, full = struct.unpack_from(order + "IIII", raw, at)
        at += 16
        if at + kept > len(raw):
            raise Damaged("truncated record at offset %d" % at)
        if kept < HEADER[link]:
            raise Damaged("record shorter than the usbmon header at offset %d" % at)
        out.append((sec + frac * unit, raw[at:at + kept]))
        at += kept
    return link, out


def transfers(raw):
    """Control transfers on endpoint 0, in submission order."""
    link, found = packets(raw)
    out, pending = [], {}
    for when, p in found:
        # usbmon writes its header in the byte order of the capturing
        # machine: the guest is little-endian
        urb, event, kind, endpoint, dev, bus, flag_setup, flag_data = struct.unpack_from(
            "<QBBBBHBB", p, 0)
        status, length, kept = struct.unpack_from("<iII", p, 28)
        if kind != CONTROL or endpoint & 0x7F:
            continue
        data = p[HEADER[link]:HEADER[link] + kept]
        if len(data) != kept:
            raise Damaged("usbmon data of URB %x cut short" % urb)
        event = chr(event)
        if event == "S":
            if flag_setup != 0:
                raise Damaged("control submission of URB %x without SETUP" % urb)
            bm, req, value, index, wlength = struct.unpack_from("<BBHHH", p, 40)
            t = {"time": when, "bus": bus, "dev": dev, "setup": (bm, req, value, index, wlength),
                 "status": None, "data": b""}
            out.append(t)
            pending[urb] = t
        elif event in "CE":
            t = pending.pop(urb, None)
            if t is None:
                out.append({"time": when, "bus": bus, "dev": dev, "setup": None,
                            "status": status, "data": data})
                continue
            t["status"], t["data"] = status, data
        else:
            raise Damaged("unknown usbmon event %r" % event)
    return out


def teensy_addresses(items):
    found = set()
    for t in items:
        s, d = t["setup"], t["data"]
        if (s and s[0] == 0x80 and s[1] == 6 and s[2] == 0x0100 and len(d) >= 10
                and d[1] == 1 and d[8] | d[9] << 8 == 0x16C0):
            found.add((t["bus"], t["dev"]))
    return found


def listing(raw, addresses=(), allow_orphans=False):
    """Output lines, or raise."""
    link, found = packets(raw)
    items = transfers(raw)
    wanted = set(addresses) | teensy_addresses(items)
    if not wanted:
        raise Damaged("no device answered idVendor 0x16c0; give --address BUS:DEV")
    first = found[0][0] if found else 0.0
    last = found[-1][0] if found else 0.0

    def at(when):
        return (when - first) * 1000

    mine = [t for t in items if (t["bus"], t["dev"]) in wanted]
    orphans = [t for t in mine if t["setup"] is None]
    if orphans and not allow_orphans:
        raise Damaged("%d completion(s) without a submission (capture started during a "
                      "transfer? see --allow-orphans)" % len(orphans))
    mine = [t for t in mine if t["setup"]]
    if not mine and not addresses:
        raise Damaged("no control request to the Teensy")
    lines = ["# link type %d; %d packets; first packet at %.6f s; last packet at %.6f s "
             "(+%.3f ms)" % (link, len(found), first, last, at(last)),
             "# Teensy addresses: %s" % " ".join("%d:%d" % a for a in sorted(wanted))]
    others = {}
    for t in items:
        key = (t["bus"], t["dev"])
        if key not in wanted and t["setup"]:
            others[key] = others.get(key, 0) + 1
    lines += ["# other address %d:%d: %d control requests (not listed)" % (key + (n,))
              for key, n in sorted(others.items())]
    lines += ["# completion without submission at +%.3f ms dev=%d:%d status=%d"
              % (at(t["time"]), t["bus"], t["dev"], t["status"]) for t in orphans]
    if not mine:
        lines.append("# 0 control requests, %d packets" % len(found))
    for n, t in enumerate(mine):
        bm, req, value, index, wlength = t["setup"]
        what = trace_decode.describe(bm | req << 8 | value << 16, index | wlength << 16)
        lines.append("#%-4d +%12.3f ms  %-90s dev=%d:%d status=%s data=%s" % (
            n, at(t["time"]), what, t["bus"], t["dev"],
            "none" if t["status"] is None else t["status"], t["data"][:64].hex() or "-"))
    return lines


def make_pcap(events, link=220, magic=b"\xd4\xc3\xb2\xa1"):
    """events: (ms, urb, "S"/"C", dev, setup tuple or None, status, data)."""
    order = MAGIC[magic][0]
    out = magic + struct.pack(order + "HHiIII", 2, 4, 0, 0, 262144, link)
    for ms, urb, event, dev, setup, status, data in events:
        head = struct.pack("<QBBBBHBBqiiII", urb, ord(event), CONTROL,
                           0x80 if setup is None or setup[0] & 0x80 else 0, dev, 1,
                           0 if setup else ord("-"), 0 if data else ord("<"),
                           1000, int(ms * 1000), status, len(data), len(data))
        head += struct.pack("<BBHHH", *setup) if setup else bytes(8)
        head += bytes(HEADER.get(link, 64) - 48)
        body = head + data
        out += struct.pack(order + "IIII", 1000, int(ms * 1000), len(body), len(body)) + body
    return out


def self_test():
    failures = []

    def check(name, cond):
        print("%s %s" % ("ok  " if cond else "FAIL", name))
        if not cond:
            failures.append(name)

    descriptor = bytes([18, 1, 0, 2, 0, 0, 0, 64, 0xC0, 0x16, 0x85, 0x04]) + bytes(6)
    events = [(0, 1, "S", 5, (0x80, 6, 0x0100, 0, 18), -115, b""),
              (1, 1, "C", 5, None, 0, descriptor),
              (2, 9, "S", 2, (0x80, 6, 0x0100, 0, 18), -115, b""),  # another device
              (3, 9, "C", 2, None, 0, descriptor[:8] + b"\x6b\x1d" + descriptor[10:]),
              (4, 1, "S", 5, (0x00, 9, 1, 0, 0), -115, b""),
              (5, 1, "C", 5, None, 0, b""),
              (6, 1, "S", 5, (0x81, 10, 0, 0, 1), -115, b""),
              (7, 1, "C", 5, None, 0, b"\x01")]
    for link in (189, 220):
        lines = listing(make_pcap(events, link))
        check("known good, link type %d: three requests of the Teensy, header, other address" % link,
              "link type %d; 8 packets" % link in lines[0] and "(+7.000 ms)" in lines[0]
              and lines[1] == "# Teensy addresses: 1:5"
              and lines[2] == "# other address 1:2: 1 control requests (not listed)"
              and len(lines) == 6)
        check("known good, link type %d: names, delays, returned alternate" % link,
              "SET_CONFIGURATION" in lines[4] and "+       4.000 ms" in lines[4]
              and "GET_INTERFACE" in lines[5] and lines[5].endswith("status=0 data=01"))
    good = make_pcap(events)
    lines = listing(good, addresses=[(1, 2)])
    check("--address adds to the detected addresses",
          lines[1] == "# Teensy addresses: 1:2 1:5" and len(lines) == 6)
    lines = listing(make_pcap(events[2:4]), addresses=[(1, 5)])
    check("--address, no request for it: 0 control requests, others counted",
          "# 0 control requests, 2 packets" in lines and "other address 1:2" in lines[2])
    check("--address, empty capture: 0 control requests, 0 packets",
          "# 0 control requests, 0 packets" in listing(make_pcap([]), addresses=[(1, 5)]))
    stalled = events[:6] + [(6, 1, "S", 5, (0x01, 11, 1, 0, 0), -115, b""),
                            (7, 1, "C", 5, None, -32, b"")]
    check("status of a failed completion shown",
          listing(make_pcap(stalled))[-1].endswith("status=-32 data=-"))

    def bad(name, raw, message, code):
        try:
            listing(raw)
        except (Damaged, Unsupported) as exc:
            check("known bad refused: %s -> %s" % (name, exc),
                  message in str(exc) and exc.code == code)
        else:
            check("known bad refused: %s" % name, False)

    bad("big-endian pcap", make_pcap(events, magic=b"\xa1\xb2\xc3\xd4"), "big-endian pcap", 2)
    bad("truncated record", good[:-1], "truncated record", 1)
    bad("truncated record header", good + bytes(7), "truncated record header", 1)
    bad("unknown link type", make_pcap(events, link=1), "link type 1", 2)
    bad("pcapng", b"\x0a\x0d\x0d\x0a" + bytes(40), "not a classic pcap", 2)
    bad("completion without submission",
        make_pcap(events + [(8, 77, "C", 5, None, 0, b"")]), "without a submission", 1)
    bad("no Teensy", make_pcap(events[2:4]), "no device answered", 1)
    bad("empty capture", make_pcap([]), "no device answered", 1)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "c.pcap"
        path.write_bytes(good[:-1])
        with contextlib.redirect_stderr(io.StringIO()):
            code = main([str(path)])
        check("command line: nonzero exit on a truncated file", code == 1)
    print("self-test %s" % ("FAILED" if failures else "passed"))
    return 1 if failures else 0


def main(argv):
    if argv == ["--self-test"]:
        return self_test()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("capture", type=Path)
    ap.add_argument("--address", action="append", default=[],
                    type=lambda s: tuple(int(x) for x in s.split(":", 1)))
    ap.add_argument("--allow-orphans", action="store_true")
    a = ap.parse_args(argv)
    try:
        lines = listing(a.capture.read_bytes(), a.address, a.allow_orphans)
    except OSError as exc:
        print("ERROR %s" % exc, file=sys.stderr)
        return 2
    except (Damaged, Unsupported) as exc:
        print("ERROR %s" % exc, file=sys.stderr)
        return exc.code
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
