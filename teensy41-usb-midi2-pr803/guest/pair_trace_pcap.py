#!/usr/bin/env python3
"""Put the board's trace and the guest's usbmon listing side by side.

  python3 -I pair_trace_pcap.py TRACE.decoded.txt PCAP.setups.txt --attach K
  python3 -I pair_trace_pcap.py --self-test

TRACE is the output of trace_decode.py, PCAP that of pcap_setups.py, K the
attachment of the trace that the capture covers (0: before the first re-attach).
This is a report to be read; it gives no verdict. Requests are paired by their
fields and order only, which does not prove that two lines are one transfer.
Exit codes: 0 the report was written; 2 unusable input. Standard library only.
"""
import argparse
import contextlib
import io
import re
import statistics
import sys
import tempfile
from pathlib import Path

LINE = re.compile(r"#(\d+) +\+ *([\d.]+) ms  (.*?) +(?:alt=(\d+) config=\d+|"
                  r"dev=\S+ status=(\S+) data=(\S+))")
REQUEST = re.compile(r"(\S+) +bm=0x(\w\w) bReq=0x(\w\w) wValue=0x(\w{4}) wIndex=0x(\w{4}) "
                     r"wLength=(\d+)")
LAST = re.compile(r"# link type \d+; \d+ packets; first packet at .*\(\+([\d.]+) ms\)")
EMULATED = "emulated by QEMU, never reaches the board"
REPLAYED = "replayed through libusb on the Mac"
FORWARDED = "forwarded"


class Unusable(Exception):
    pass


def parse(text, board):
    if any(line.startswith("ERROR") for line in text.splitlines()):
        raise Unusable("the input holds an ERROR line of its decoder")
    out = []
    for line in text.splitlines():
        if not line.startswith("#") or line.startswith("# "):
            continue
        m = LINE.fullmatch(line)
        if not m or bool(m[4]) != board:
            raise Unusable("unreadable line: %r" % line[:100])
        r = REQUEST.fullmatch(m[3])
        if not r and not (board and m[3].startswith("-- ")):
            raise Unusable("unreadable request: %r" % m[3])
        out.append({"seq": int(m[1]), "ms": float(m[2]), "what": m[3], "alt": m[4],
                    "status": m[5], "data": m[6], "match": None,
                    "key": r and (int(r[2], 16), int(r[3], 16), int(r[4], 16),
                                  int(r[5], 16), int(r[6]))})
    return out


def window(records, attach):
    """(time of the attach record, records of that attachment)."""
    number, inside, start, out = 0, attach == 0, 0.0, []
    for r in records:
        if r["what"] == "-- software attach":
            number += 1
            inside = number == attach
            if inside:
                start = r["ms"]
        elif r["what"] == "-- software detach":
            inside = False
        elif inside:
            out.append(r)
    if not out:
        raise Unusable("the trace has no record in attachment %d (it has %d re-attaches)"
                       % (attach, number))
    return start, out


def kind(key):
    if key[:2] in ((0x00, 5), (0x00, 9)):
        return EMULATED
    if key[:2] == (0x01, 11) or key[:3] == (0x02, 1, 0):
        return REPLAYED
    return FORWARDED


def pair(board, guest):
    """Longest common subsequence by key; among equals, the latest board
    records are taken (the guest comes after macOS)."""
    n = [[0] * (len(guest) + 1) for _ in range(len(board) + 1)]
    for i, b in enumerate(board):
        for j, g in enumerate(guest):
            n[i + 1][j + 1] = (n[i][j] + 1 if b["key"] == g["key"]
                               else max(n[i][j + 1], n[i + 1][j]))
    i, j = len(board), len(guest)
    while i and j:
        if board[i - 1]["key"] == guest[j - 1]["key"] and n[i][j] == n[i - 1][j - 1] + 1:
            board[i - 1]["match"], guest[j - 1]["match"] = guest[j - 1], board[i - 1]
            i, j = i - 1, j - 1
        elif n[i - 1][j] == n[i][j]:
            i -= 1
        else:
            j -= 1


def report(trace_text, pcap_text, attach):
    start, records = window(parse(trace_text, True), attach)
    guest = parse(pcap_text, False)
    ends = [float(m[1]) for m in map(LAST.fullmatch, pcap_text.splitlines()) if m]
    if len(ends) != 1:
        raise Unusable("the pcap listing has no single header line with its last packet")
    last = ends[0]
    board = [r for r in records if r["key"]]
    for wanted in (FORWARDED, REPLAYED):
        pair([b for b in board if kind(b["key"]) == wanted],
             [g for g in guest if kind(g["key"]) == wanted])
    offsets = [g["match"]["ms"] - start - g["ms"] for g in guest
               if g["match"] and kind(g["key"]) == FORWARDED]
    offset = statistics.median(offsets) if offsets else None

    def b_line(b):
        return "board #%-5d +%10.3f ms %s alt=%s" % (
            b["seq"], b["ms"] - start, re.sub(r" +", " ", b["what"]), b["alt"])

    def g_line(g):
        return "pcap  #%-5d +%10.3f ms %s status=%s data=%s" % (
            g["seq"], g["ms"], re.sub(r" +", " ", g["what"]), g["status"], g["data"])

    lines = ["attachment %d of the trace; board times from its attach record, pcap times from "
             "the first packet; last pcap packet at +%.3f ms" % (attach, last)]
    if offsets:
        lines.append("clock offset (board - pcap), median of %d paired forwarded requests: "
                     "%.3f ms; from %.3f to %.3f" % (len(offsets), offset, min(offsets),
                                                     max(offsets)))
    else:
        lines.append("no forwarded request is paired: board records cannot be placed against "
                     "the capture")
    lines.append("")
    lines.append("== requests of the capture, with their class")
    for g in guest:
        lines.append(g_line(g))
        lines.append("    [%s] %s" % (
            kind(g["key"]), b_line(g["match"]) if g["match"] else "no counterpart"))

    def place(b):
        if offset is None:
            return "not placed"
        at = b["ms"] - start - offset
        if at < 0:
            return "before the first pcap packet"
        return "after the last pcap packet" if at > last else "within the capture"

    free = [b for b in board if not b["match"]]
    lines += ["", "== forwarded class: pcap requests without counterpart"]
    lines += [g_line(g) for g in guest if kind(g["key"]) == FORWARDED and not g["match"]] or ["none"]
    for title in ("within the capture", "not placed", "before the first pcap packet",
                  "after the last pcap packet"):
        chosen = [b for b in free if place(b) == title]
        if chosen or title == "within the capture":
            lines += ["", "== board requests without counterpart, %s" % title]
            lines += [b_line(b) for b in chosen] or ["none"]
    lines += ["", "== SET_INTERFACE and GET_INTERFACE seen on one side only"]
    one = lambda x: not x["match"] and x["key"][:2] in ((0x01, 11), (0x81, 10))
    lines += ([g_line(g) + "  [capture only]" for g in guest if one(g)]
              + [b_line(b) + "  [board only, no status is recorded; %s]" % place(b)
                 for b in board if one(b)]) or ["none"]
    lines += ["", "== bus resets the board recorded in this attachment"]
    resets = [r for r in records if r["what"] == "-- bus reset"]
    lines += ["board #%-5d +%10.3f ms" % (r["seq"], r["ms"] - start) for r in resets] or ["none"]
    lines += ["", "report only: no verdict"]
    return lines


def self_test():
    failures = []

    def check(name, cond):
        print("%s %s" % ("ok  " if cond else "FAIL", name))
        if not cond:
            failures.append(name)

    def req(name, bm, r, value=0, index=0, length=0):
        return "%-18s bm=0x%02x bReq=0x%02x wValue=0x%04x wIndex=0x%04x wLength=%d" % (
            name, bm, r, value, index, length)

    desc = req("GET_DESCRIPTOR", 0x80, 6, 0x100, 0, 18)
    gtb = req("GET_DESCRIPTOR", 0x81, 6, 0x2601, 0, 5)
    conf = req("SET_CONFIGURATION", 0, 9, 1)
    alt1 = req("SET_INTERFACE", 1, 11, 1)
    alt0 = req("SET_INTERFACE", 1, 11, 0)

    def trace(rows):
        """rows: (ms after attach, what)."""
        rows = [(-2000, "-- software detach"), (0, "-- software attach")] + rows
        return "".join("#%-5d +%12.3f ms  %-90s alt=0 config=1\n" % (i, 5000 + ms, w)
                       for i, (ms, w) in enumerate(rows))

    def pcap(rows, last, status=None):
        out = "# link type 220; 9 packets; first packet at 1.000000 s; last packet at 2 s "
        out += "(+%.3f ms)\n" % last
        for i, (ms, w) in enumerate(rows):
            out += "#%-4d +%12.3f ms  %-90s dev=1:5 status=%s data=-\n" % (
                i, ms, w, (status or {}).get(i, 0))
        return out

    board = [(100, desc), (900, desc), (910, gtb), (920, alt1)]
    guest = [(0, desc), (5, conf), (10, gtb), (20, alt1)]

    def run(b, g, last=30, status=None):
        return "\n".join(report(trace(b), pcap(g, last, status), 1))

    def section(text, title):
        return text.split("== " + title + "\n", 1)[1].split("\n\n")[0]

    out = run(board, guest)
    check("known good: classes, pairing with the latest board record, macOS request listed",
          "[%s] no counterpart" % EMULATED in out and "[%s] board #5" % REPLAYED in out
          and "[%s] board #3 " % FORWARDED in out
          and "+   100.000 ms GET_DESCRIPTOR" in section(
              out, "board requests without counterpart, before the first pcap packet")
          and section(out, "forwarded class: pcap requests without counterpart") == "none")
    check("last line says there is no verdict", out.splitlines()[-1] == "report only: no verdict")
    out = run(board + [(1720, alt0)], guest)
    one = "SET_INTERFACE and GET_INTERFACE seen on one side only"
    check("fault shown: SET_INTERFACE alt 0 on the board 800 ms after the last guest request",
          "wValue=0x0000" in section(out, one) and "after the last pcap packet" in section(out, one))
    out = run(board + [(930, desc), (2000, gtb)], guest[:2], last=8)
    check("fault shown: capture that stops early",
          all(x in section(out, "board requests without counterpart, after the last pcap packet")
              for x in ("wValue=0x2601", "+  2000.000 ms")))
    out = run([x for x in board if x[1] != gtb], guest)
    check("fault shown: read issued by the guest, absent from the board",
          "wValue=0x2601" in section(out, "forwarded class: pcap requests without counterpart"))
    out = run(board[:3], guest, status={3: -32})
    check("fault shown: SET_INTERFACE with status=-32",
          "status=-32" in section(out, one) and "[capture only]" in section(out, one))
    out = run(board[:2] + [(905, "-- bus reset")] + board[2:], guest)
    check("fault shown: bus reset in the middle",
          "+   905.000 ms" in section(out, "bus resets the board recorded in this attachment"))

    def unusable(name, message, *args):
        try:
            report(*args)
        except Unusable as exc:
            check("known bad refused: %s -> %s" % (name, exc), message in str(exc))
        else:
            check("known bad refused: %s" % name, False)

    good_t, good_p = trace(board), pcap(guest, 30)
    unusable("attachment not in the trace", "no record in attachment 2", good_t, good_p, 2)
    unusable("decoder error", "ERROR line", good_t + "ERROR 3 lost\n", good_p, 1)
    unusable("files swapped", "unreadable line", good_p, good_t, 1)
    unusable("listing without header", "header line", good_t, good_p.split("\n", 1)[1], 1)
    with tempfile.TemporaryDirectory() as tmp:
        a, b = Path(tmp) / "t", Path(tmp) / "p"
        a.write_text(good_t)
        b.write_text(good_p)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            codes = (main([str(a), str(b), "--attach", "1"]), main([str(a), str(b), "--attach", "9"]))
        check("command line: 0 when the report is written, 2 when it cannot be", codes == (0, 2))
    print("self-test %s" % ("FAILED" if failures else "passed"))
    return 1 if failures else 0


def main(argv):
    if argv == ["--self-test"]:
        return self_test()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("trace", type=Path)
    ap.add_argument("pcap", type=Path)
    ap.add_argument("--attach", type=int, required=True)
    a = ap.parse_args(argv)
    try:
        lines = report(a.trace.read_text(), a.pcap.read_text(), a.attach)
    except (OSError, UnicodeDecodeError, Unusable) as exc:
        print("ERROR %s" % exc, file=sys.stderr)
        return 2
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
