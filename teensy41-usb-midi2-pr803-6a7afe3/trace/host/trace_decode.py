#!/usr/bin/env python3
"""Decode the control request trace of bench-trace. Standard library only.

  python3 -I trace_decode.py CAPTURE     output of "teensy_probe listen N"
  python3 -I trace_decode.py --only A-B CAPTURE
                                         summary of attachments A to B only
  python3 -I trace_decode.py --self-test

Exit codes: 0 a complete pass was decoded and nothing was lost; 1 empty or
truncated trace, records lost, an unreadable line, or a count of attach
records that differs from the sketch's "reconnects"; 2 usage or file error.
"""
import contextlib
import io
import re
import sys
import tempfile
from pathlib import Path

# A GET_INTERFACE this long after the attach record, or later, is taken for
# the probe's: usb_report.py reads the device 14 s after the command. An
# earlier one is the host's own.
PROBE_GET_MIN_MS = 10000
# Words per message type, USB MIDI 2.0 Table 3-1.
UMP_WORDS = (1, 1, 1, 2, 2, 4, 1, 1, 2, 2, 2, 3, 3, 4, 4, 4)
# Status ids of src/main.cpp.
TOTAL, LOST, FIRST, ALT, SEQ, TIME, WORD1, WORD2, META, END = range(0x50, 0x5A)
RECONNECTS, BUILD = 0x06, range(0x30, 0x40)
TRACE_IDS = range(TOTAL, END + 1)
BROKEN = -1  # in a stream: a half of a trace value was lost
# MIDI_INTERFACE of each USB type, usb_desc.h.
MIDI_INTERFACE = {"midi2": 0, "midi2_serial": 2, "midi2_audio_serial": 2,
                  "midi2_x4": 0, "midi2_x16": 0}
SETUP, BUS_RESET, DETACH, ATTACH = 1, 2, 3, 4
# USB 2.0, Table 9-4.
STANDARD = {0: "GET_STATUS", 1: "CLEAR_FEATURE", 3: "SET_FEATURE", 5: "SET_ADDRESS",
            6: "GET_DESCRIPTOR", 7: "SET_DESCRIPTOR", 8: "GET_CONFIGURATION",
            9: "SET_CONFIGURATION", 10: "GET_INTERFACE", 11: "SET_INTERFACE",
            12: "SYNCH_FRAME"}
LINE = re.compile(r"rx(@\d+)?((?: [0-9a-f]{8})+)")


class Unreadable(ValueError):
    pass


def values(text):
    """{source: [(id, 32-bit value), ...]} from the probe output.

    A value is two messages: part 1, then as the very next message of the same
    source part 0 of the same id. Anything else drops it; if it was a trace
    value, (BROKEN, id) takes its place."""
    out, half = {}, {}
    if text and not text.endswith("\n"):
        raise Unreadable("last line is cut (no end of line)")
    for number, line in enumerate(text.split("\n"), 1):
        if not line or line.startswith(("listening ", "tx ")):
            continue
        m = LINE.fullmatch(line)
        if not m:
            raise Unreadable("line %d: %r" % (number, line[:80]))
        source = m[1] or "@0"
        words = [int(w, 16) for w in m[2].split()]
        stream = out.setdefault(source, [])
        i = 0
        while i < len(words):
            n = UMP_WORDS[words[i] >> 28]
            if i + n > len(words):
                raise Unreadable("line %d: message cut short" % number)
            head, pending = words[i], half.pop(source, None)
            ident, part = None, None
            if head >> 28 == 3 and head & 0x00FFFF00 == 0x00067D00:
                ident, second = head & 0xFF, words[i + 1]
                part = second >> 24
                v = ((second >> 16 & 3) << 14) | ((second >> 8 & 0x7F) << 7) | (second & 0x7F)
            if pending and (ident, part) == (pending[0], 0):
                stream.append((ident, v | pending[1] << 16))
            else:
                if pending and pending[0] in TRACE_IDS:
                    stream.append((BROKEN, pending[0]))
                if part == 1:
                    half[source] = (ident, v)
                elif ident in TRACE_IDS:
                    stream.append((BROKEN, ident))
            i += n
    for source, (ident, _) in half.items():
        if ident in TRACE_IDS:
            out[source].append((BROKEN, ident))
    return out


def passes(stream):
    """Dump passes of one source; "complete" only if no record is missing."""
    out, cur, rec = [], None, {}
    for ident, v in stream:
        if ident == TOTAL:
            cur, rec = {"total": v, "records": [], "complete": False}, {}
            out.append(cur)
        elif cur is None:
            continue
        elif ident == BROKEN:
            cur["broken"] = True
        elif ident in (LOST, FIRST, ALT):
            cur[ident] = v
        elif ident == SEQ:
            rec = {SEQ: v}
        elif ident in (TIME, WORD1, WORD2):
            rec[ident] = v
        elif ident == META:
            rec[ident] = v
            if len(rec) == 5:
                cur["records"].append(rec)
            rec = {}
        elif ident == END:
            first = cur.get(FIRST)
            cur["complete"] = (not cur.get("broken") and LOST in cur and ALT in cur and first is not None
                               and v == cur["total"] - first
                               and [r[SEQ] for r in cur["records"]]
                               == list(range(first, cur["total"])))
            cur = None
    return out


def describe(word1, word2):
    bm, req, value = word1 & 0xFF, word1 >> 8 & 0xFF, word1 >> 16
    index, length = word2 & 0xFFFF, word2 >> 16
    if bm & 0x60 == 0:
        name = STANDARD.get(req, "STANDARD_0x%02x" % req)
    else:
        name = "%s_0x%02x" % ({0x20: "CLASS", 0x40: "VENDOR"}.get(bm & 0x60, "RESERVED"), req)
    return "%-18s bm=0x%02x bReq=0x%02x wValue=0x%04x wIndex=0x%04x wLength=%d" % (
        name, bm, req, value, index, length)


def standard(r, request):
    word1 = r[WORD1]
    return r[META] & 0xFF == SETUP and word1 & 0x60 == 0 and word1 >> 8 & 0xFF == request


def alternate(r):
    return r[META] >> 8 & 0xFF


def segments(records):
    """(attachments, gaps). An attachment starts at an attach record; number 0
    is what precedes the first detach. A gap holds what was recorded between a
    detach and the next attach: it belongs to neither attachment."""
    cur = {"number": 0, "kind": "start of trace", "records": [], "detach_alt": None,
           "attach": None}
    out, gaps, gap = [cur], [], None
    for r in records:
        kind = r[META] & 0xFF
        if kind == DETACH:
            if cur is not None:
                cur["detach_alt"] = alternate(r)
            cur, gap = None, {"after": out[-1]["number"], "records": []}
            gaps.append(gap)
        elif kind == ATTACH:
            cur = {"number": out[-1]["number"] + 1, "kind": "rz" if r[WORD2] else "rc",
                   "records": [], "detach_alt": None, "attach": r}
            out.append(cur)
            gap = None
        elif cur is not None:
            cur["records"].append(r)
        else:
            gap["records"].append(r)
    return out, gaps


def summary(seg, midi_interface, dump_alt, t0):
    """Lines for one attachment. Delays count from its attach record."""
    start = seg["attach"][TIME] if seg["attach"] else t0

    def delay(r):
        return ((r[TIME] - start) & 0xFFFFFFFF) / 1000

    lines = ["attachment %d (%s)" % (seg["number"], seg["kind"]),
             "  bus resets: %d" % sum(r[META] & 0xFF == BUS_RESET for r in seg["records"])]
    probe, set_before, others = None, 0, []
    for r in seg["records"]:
        if standard(r, 11):
            text = "#%d SET_INTERFACE interface %d alternate %d at +%.3f ms" % (
                r[SEQ], r[WORD2] & 0xFFFF, r[WORD1] >> 16, delay(r))
            if r[WORD2] & 0xFFFF != midi_interface:
                others.append("    " + text)
                continue
            lines.append("  " + text)
            set_before += probe is None
        elif standard(r, 10) and r[WORD2] & 0xFFFF == midi_interface:
            if probe is None and delay(r) >= PROBE_GET_MIN_MS:
                probe, role = r, "probe GET_INTERFACE"
            elif probe is None:
                role = "early GET_INTERFACE (not the probe)"
            else:
                role = "later GET_INTERFACE"
            lines.append("  #%d %s interface %d at +%.3f ms: the board returns alternate %d"
                         % (r[SEQ], role, midi_interface, delay(r), alternate(r)))
    if probe is None:
        lines.append("  no GET_INTERFACE of interface %d at +%d ms or later: the probe did not "
                     "read it in this attachment" % (midi_interface, PROBE_GET_MIN_MS))
    if not set_before:
        lines.append("  the board accepted no SET_INTERFACE on interface %d %s"
                     % (midi_interface,
                        "before the probe read it" if probe else "in this attachment"))
    if others:
        lines.append("  SET_INTERFACE on other interfaces:")
        lines.extend(others)
    if seg["detach_alt"] is None:
        lines.append("  alternate on the board when the dump started: %d" % dump_alt)
    else:
        lines.append("  alternate on the board just before the next detach: %d" % seg["detach_alt"])
    return lines


def device_facts(streams):
    """(MIDI interface, reconnects) from the status messages of the capture."""
    builds, counts = set(), []
    for source in sorted(streams):
        parts, reconnects = {}, []
        for ident, v in streams[source]:
            if ident in BUILD:
                parts[ident - BUILD[0]] = v.to_bytes(4, "big")
                joined = b"".join(parts.get(i, b"") for i in range(len(parts)))
                if sorted(parts) == list(range(len(parts))) and b"\0" in joined:
                    builds.add(joined.split(b"\0")[0].decode("ascii", errors="replace"))
            elif ident == RECONNECTS:
                reconnects.append(v)
        if reconnects != sorted(reconnects):
            raise Unreadable("\"reconnects\" went backwards: the board restarted during the capture")
        counts += reconnects[-1:]
    if len(builds) != 1:
        raise Unreadable("%d build ids in the capture, need exactly one" % len(builds))
    fields = builds.pop().split("|")
    if len(fields) != 4 or fields[1] not in MIDI_INTERFACE:
        raise Unreadable("unknown build id %r" % "|".join(fields))
    if not counts:
        raise Unreadable("no \"reconnects\" status in the capture")
    return MIDI_INTERFACE[fields[1]], max(counts)


def choose(streams):
    """The complete pass to decode, and the lines that say which and why."""
    found = [(source, number, p) for source in sorted(streams)
             for number, p in enumerate(passes(streams[source]), 1)]
    complete = [f for f in found if f[2]["complete"]]
    if not complete:
        raise Unreadable("no complete trace pass (%d started)" % len(found))
    seen = {}
    for _, _, p in complete:
        for r in p["records"]:
            if seen.setdefault(r[SEQ], r) != r:
                raise Unreadable("two complete passes disagree on record %d: the board "
                                 "restarted during the capture" % r[SEQ])
    # the most records; among equals, the last one, whose snapshot is newest
    source, number, best = max(complete, key=lambda f: (f[2]["total"], f[1], f[0]))
    lines = ["pass used: source %s, pass %d, %d records, because it is the latest complete pass "
             "with the most records (%d complete, %d incomplete; totals of the complete ones: %s)"
             % (source, number, best["total"], len(complete), len(found) - len(complete),
                sorted({f[2]["total"] for f in complete}))]
    return best, max(f[2]["total"] for f in found), lines


def decode(text, only=None):
    """(exit code, lines). only: (first, last) attachment of the summary; the
    records are then not listed."""
    try:
        streams = values(text)
        best, newest, lines = choose(streams)
        midi_interface, reconnects = device_facts(streams)
    except Unreadable as exc:
        return 1, ["ERROR unreadable capture: %s" % exc]
    records = best["records"]
    if not records:
        return 1, lines + ["ERROR the trace is empty"]
    t0, last, elapsed = records[0][TIME], records[0][TIME], 0
    for r in records:
        # micros() wraps after about 71 minutes; a longer silence is not seen
        delta = (r[TIME] - last) & 0xFFFFFFFF
        elapsed, last = elapsed + delta, r[TIME]
        kind, alt, config = r[META] & 0xFF, alternate(r), r[META] >> 16 & 0xFF
        if kind == SETUP:
            what = describe(r[WORD1], r[WORD2])
        else:
            what = {BUS_RESET: "-- bus reset", DETACH: "-- software detach",
                    ATTACH: "-- software attach"}.get(kind)
            if what is None:
                return 1, lines + ["ERROR record %d has unknown kind %d" % (r[SEQ], kind)]
        if only is None:
            lines.append("#%-5d +%12.3f ms  %-90s alt=%d config=%d"
                             % (r[SEQ], elapsed / 1000, what, alt, config))
    lines.append("PROBE_GET_MIN_MS = %d" % PROBE_GET_MIN_MS)
    attachments, gaps = segments(records)
    first, final = only or (0, attachments[-1]["number"])
    for seg in attachments:
        if not first <= seg["number"] <= final:
            continue
        lines.extend(summary(seg, midi_interface, best[ALT], t0))
        for gap in gaps:
            odd = [r for r in gap["records"]]
            if gap["after"] == seg["number"] and odd:
                lines.append("between detach and the next attach, after attachment %d (counted "
                             "in neither):" % seg["number"])
                lines.extend("  #%d %s" % (r[SEQ], describe(r[WORD1], r[WORD2])
                                           if r[META] & 0xFF == SETUP else "bus reset")
                             for r in odd)
    status = 0
    if final > attachments[-1]["number"]:
        lines.append("ERROR attachment %d asked, the trace ends at %d"
                     % (final, attachments[-1]["number"]))
        status = 1
    if best[LOST] or best[FIRST]:
        lines.append("ERROR %d records lost (buffer overwritten)" % best[LOST])
        status = 1
    if newest > best["total"]:
        lines.append("ERROR a later pass with %d records is incomplete, only %d decoded"
                     % (newest, best["total"]))
        status = 1
    attaches = attachments[-1]["number"]
    lines.append("attachments since boot: %d" % attaches)
    if attaches != reconnects:
        lines.append("ERROR %d attach records but the sketch counts reconnects=%d (restart, "
                     "lost records or a dump older than the last re-attach)"
                     % (attaches, reconnects))
        status = 1
    lines.append("%d records, t0 = %d us" % (len(records), t0))
    return status, lines


def status_lines(source, ident, v):
    """One status value as the probe prints it."""
    return "".join("rx@%d %08x %08x\n" % (
        source, 0x30067D00 | ident,
        part << 24 | (h >> 14) << 16 | (h >> 7 & 0x7F) << 8 | (h & 0x7F))
        for part, h in ((1, v >> 16), (0, v & 0xFFFF)))


def encode(records, total=None, lost=0, alt=1, source=1):
    """One dump pass, as src/main.cpp sends it (for the self-test)."""
    def status(ident, v):
        return status_lines(source, ident, v)

    total = lost + len(records) if total is None else total
    out = status(TOTAL, total) + status(LOST, lost) + status(FIRST, lost) + status(ALT, alt)
    for i, (t, word1, word2, meta) in enumerate(records):
        out += "".join(status(k, v) for k, v in
                       ((SEQ, lost + i), (TIME, t), (WORD1, word1), (WORD2, word2), (META, meta)))
    return out + status(END, len(records))


def encode_state(reconnects, variant="midi2_serial", source=1):
    """The once-a-second messages of the sketch: a note, "reconnects", build id."""
    build = ("BENCHID|%s|6a7afe39|Jan  1 2026 00:00:00 trace" % variant).encode() + b"\0"
    build += b"\0" * (-len(build) % 4)
    out = "rx@%d 40903c00 c1230000 40803c00 00000000\n" % source
    out += status_lines(source, RECONNECTS, reconnects)
    for i in range(0, len(build), 4):
        out += status_lines(source, BUILD[0] + i // 4, int.from_bytes(build[i:i + 4], "big"))
    return out + "rx@%d 20903c64\n" % source


def self_test():
    failures = []

    def check(name, cond):
        print("%s %s" % ("ok  " if cond else "FAIL", name))
        if not cond:
            failures.append(name)

    def meta(kind, alt=0, config=0):
        return kind | alt << 8 | config << 16

    def setup(t, bm, req, value, index, alt, length=0):
        return (t, bm | req << 8 | value << 16, index | length << 16, meta(SETUP, alt, 1))

    def cycle(t, rz, sends_alt0, alt_left):
        """detach, attach, reset, configuration, maybe SET_INTERFACE 0, GET_INTERFACE"""
        before = 0 if rz else alt_left
        now = 0 if sends_alt0 else before
        out = [(t, 0, 0, meta(DETACH, alt_left, 1)), (t + 1000, 0, int(rz), meta(ATTACH, before, 1)),
               (t + 2000, 0, 0, meta(BUS_RESET, before, 1)), setup(t + 3000, 0, 9, 1, 0, before)]
        if sends_alt0:
            out.append(setup(t + 4000, 1, 11, 0, 2, before))
        out.append(setup(t + 14001000, 0x81, 10, 0, 2, now, 1))  # +14 s
        out.append(setup(t + 14001500, 1, 11, 1, 2, now))
        return out

    # 1: rz; 2: rc with SET_INTERFACE 0; 3: rc without it (the disagreement)
    records = (cycle(0xFFFFFF00, True, False, 1) + cycle(20000000, False, True, 1)
               + cycle(40000000, False, False, 1))
    first = records[:len(cycle(0, True, False, 1))]
    text = ("listening sources=1 seconds=60\n" + encode_state(3) + encode(first)
            + encode_state(3) + encode(records) + encode_state(3) + encode(records))
    code, lines = decode(text)
    out = "\n".join(lines)

    def part(number):
        begin = out.index("attachment %d (" % number)
        end = out.find("attachment %d (" % (number + 1), begin)
        return out[begin:end if end >= 0 else len(out)]

    check("known good: exit 0 with several passes, notes and states interleaved", code == 0)
    check("known good: the pass used is named, with the reason",
          "pass used: source @1, pass 3, %d records" % len(records) in out
          and "3 complete, 0 incomplete" in out)
    none = "the board accepted no SET_INTERFACE on interface 2 before the probe read it"
    check("rz: kind, no SET_INTERFACE, alternate 0 returned",
          "attachment 1 (rz)" in out and none in part(1) and "returns alternate 0" in part(1))
    check("rc normal: SET_INTERFACE 0 with its delay, alternate 0 returned",
          "attachment 2 (rc)" in out
          and "SET_INTERFACE interface 2 alternate 0 at +3.000 ms" in part(2)
          and "returns alternate 0" in part(2) and none not in part(2))
    check("rc disagreement: no SET_INTERFACE, alternate 1 returned",
          "attachment 3 (rc)" in out
          and none in part(3)
          and "probe GET_INTERFACE interface 2 at +14000.000 ms: the board returns "
          "alternate 1" in part(3))
    check("value before the next detach kept, under its new name",
          "just before the next detach: 1" in part(2))
    check("time goes on across the micros() wrap", "+       1.000 ms" in out)
    check("class request shown in hex", describe(0x00032221, 0).startswith("CLASS_0x22"))
    check("two sources carrying the same pass",
          decode(text + encode_state(3, source=2) + encode(records, source=2))[0] == 0)
    def one_attach(*requests):
        """Attach at t = 1 s, then the given (ms after attach, bm, req, value,
        index, alternate on the board). Returns the summary of attachment 1."""
        out = [(1000000, 0, 0, meta(ATTACH, 1, 1))]
        out += [setup(1000000 + ms * 1000, bm, req, v, i, alt) for ms, bm, req, v, i, alt
                in requests]
        code, lines = decode(encode_state(1) + encode(out), only=(1, 1))
        return "\n".join(lines) if code == 0 else ""

    got = one_attach((350, 0x81, 10, 0, 2, 1), (400, 1, 11, 0, 2, 1), (14000, 0x81, 10, 0, 2, 0))
    check("early GET then SET 0 then probe GET: no disagreement",
          "early GET_INTERFACE (not the probe) interface 2 at +350.000 ms: the board returns "
          "alternate 1" in got
          and "probe GET_INTERFACE interface 2 at +14000.000 ms: the board returns alternate 0"
          in got and "accepted no SET_INTERFACE" not in got)
    got = one_attach((400, 1, 11, 0, 1, 1), (14000, 0x81, 10, 0, 2, 1))
    check("SET on another interface only: still none on the MIDI interface, listed apart",
          none in got and "probe GET_INTERFACE interface 2 at +14000.000 ms: the board returns "
          "alternate 1" in got
          and "other interfaces:\n    #1 SET_INTERFACE interface 1 alternate 0" in got)
    got = one_attach((350, 0x81, 10, 0, 2, 1))
    check("no GET at +10 s or later: said, the early one is not taken",
          "the probe did not read it in this attachment" in got
          and "probe GET_INTERFACE interface" not in got)
    check("threshold is shown", "PROBE_GET_MIN_MS = 10000" in got)
    code, lines = decode(text, only=(2, 3))
    got = "\n".join(lines)
    check("--only 2-3: those attachments, no record lines",
          code == 0 and "attachment 2 (rc)" in got and "attachment 3 (rc)" in got
          and "attachment 1 (" not in got and "-- software attach" not in got)

    # records[6] is the detach of attachment 2
    stray = (records[:7] + [setup(20000100, 0x80, 6, 0x100, 0, 1, 18),
                            (20000200, 0, 0, meta(BUS_RESET, 1, 1))] + records[7:])
    code, lines = decode(encode_state(3) + encode(stray))
    gap = "\n".join(lines)
    check("records between detach and attach listed apart",
          code == 0 and "after attachment 1 (counted in neither):\n  #7 GET_DESCRIPTOR" in gap
          and "\n  #8 bus reset" in gap)

    def bad(name, capture, message):
        code, lines = decode(capture)
        hit = [x for x in lines if x.startswith("ERROR") and message in x]
        check("known bad refused: %s -> %s" % (name, hit[0] if hit else lines[-1]),
              code == 1 and bool(hit))

    one = encode_state(3) + encode(records)
    rows = one.splitlines(True)
    at = len(encode_state(3).splitlines()) + 20
    bad("empty capture", "", "no complete trace pass")
    bad("empty trace", encode_state(0) + encode([]), "the trace is empty")
    bad("truncated pass", "".join(rows[:-6]), "no complete trace pass")
    bad("cut line", one[:-5], "last line is cut")
    bad("garbled line", one.replace(rows[at], "rx@1 30067d5\n", 1), "line %d:" % (at + 1))
    bad("foreign line", "error 0 online Teensy MIDI devices\n" + one, "line 1:")
    bad("one message missing", "".join(rows[:at] + rows[at + 1:]), "no complete trace pass")
    bad("records lost", encode_state(3) + encode(records, lost=7), "7 records lost")
    bad("newer pass cut off", one + "".join(
        encode(records + first).splitlines(True)[:40]), "a later pass")
    bad("fewer attach records than reconnects", encode_state(4) + encode(records),
        "3 attach records but the sketch counts reconnects=4")
    bad("more attach records than reconnects", encode_state(0) + encode(records),
        "3 attach records but the sketch counts reconnects=0")
    bad("restart during the capture", one + encode_state(0) + encode(first), "went backwards")
    bad("passes that disagree", one + encode([setup(5, 0, 9, 1, 0, 0)] + records[1:]),
        "two complete passes disagree")
    bad("no build id", status_lines(1, RECONNECTS, 3) + encode(records), "0 build ids")
    bad("no reconnects", "".join(l for l in one.splitlines(True) if "30067d06" not in l),
        "no \"reconnects\" status")

    code, lines = decode(one, only=(2, 4))
    check("known bad refused: --only beyond the trace -> %s"
          % [x for x in lines if x.startswith("ERROR")],
          code == 1 and any("the trace ends at 3" in x for x in lines))

    # A first pass loses the low half of its last SET's word1 and a second one
    # the high half of its first SET's: joining the two survivors would turn
    # that "alternate 0" into 1 in a pass that looks complete
    sets = [setup(10, 1, 11, 0, 2, 0), setup(20, 1, 11, 1, 2, 0)]
    pass_rows = encode(sets).splitlines(True)
    word1 = [i for i, x in enumerate(pass_rows) if " 30067d56 " in x]  # hi, lo, hi, lo
    first_pass = "".join(x for i, x in enumerate(pass_rows) if i != word1[3])
    second_pass = "".join(x for i, x in enumerate(pass_rows) if i != word1[0])
    bad("halves of two records across passes", encode_state(0) + first_pass + second_pass,
        "no complete trace pass")
    bad("stray word before a message", one.replace(rows[at], "rx@1 387df004 " + rows[at][5:]
                                                   + "", 1), "no complete trace pass")
    code, lines = decode(encode_state(0) + first_pass + second_pass + encode(sets))
    got = "\n".join(lines)
    check("damaged passes set aside, the intact one decoded with its own values",
          code == 0 and "1 complete, 2 incomplete" in got and got.count("wValue=0x0000") == 1
          and got.count("wValue=0x0001") == 1)

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "c.txt"
        path.write_text(encode_state(3) + encode(records, lost=7))
        with contextlib.redirect_stdout(io.StringIO()):
            code = main([str(path)])
        check("command line: nonzero exit on losses", code == 1)

    print("self-test %s" % ("FAILED" if failures else "passed"))
    return 1 if failures else 0


def main(argv):
    if argv == ["--self-test"]:
        return self_test()
    only = None
    if len(argv) == 3 and argv[0] == "--only":
        m = re.fullmatch(r"(\d+)-(\d+)", argv[1])
        if m and int(m[1]) <= int(m[2]):
            only, argv = (int(m[1]), int(m[2])), argv[2:]
    if len(argv) != 1 or argv[0].startswith("--"):
        print(__doc__, file=sys.stderr)
        return 2
    try:
        text = Path(argv[0]).read_bytes().decode("ascii")
    except (OSError, UnicodeDecodeError) as exc:
        print("ERROR %s" % exc, file=sys.stderr)
        return 2
    code, lines = decode(text, only)
    print("\n".join(lines))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
