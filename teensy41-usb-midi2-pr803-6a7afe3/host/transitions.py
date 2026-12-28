#!/usr/bin/env python3
"""Count switches from alternate setting 0 to 1 and judge what arrives.

  python3 -I transitions.py --hex ../bench/.pio/build/midi2/firmware.hex \
          --count 30 --outdir ../reports/my-transitions
          [--variant midi2_x4] [--order direct] [--race]
  python3 -I transitions.py --replay REPORTS_DIR   classify the first listens
                                                   of old run-*.out reports
  python3 -I transitions.py --self-test

For the ordinary sketch (../bench), already flashed. --race is for the image of
../race instead: three MIDI 1.0 notes, and the switch lands inside the third
write (rc) or just after it (rz, control). One
attempt = the sketch detaches and re-attaches USB (rz and rc in turn, as in the
baseline), 14 s during which it calls the MIDI 1.0 functions, GET_INTERFACE,
then a program uses CoreMIDI and macOS selects alternate 1. The first capture
that follows is the one judged. macOS switches as soon as CoreMIDI is queried,
before any port is opened, so GET_INTERFACE is read before that query.
--order baseline: GET_INTERFACE, CoreMIDI query, capture, as in the reports on
de46013b. --order direct: GET_INTERFACE, then the capture at once. Every attempt is written to run-NNN.out,
including empty and invalid ones, and counted in summary.json.

An attempt is confirmed only if GET_INTERFACE said 0 before CoreMIDI was used
and 1 after, the sketch counted one more re-attach and went on calling the send
functions in between, and the first capture is not empty. Anything else is
inconclusive, except that MIDI 1.0 words, a shift or a message the sketch does
not send, in any capture that follows an alternate 0, always make it bad. The
"sent" counter of the sketch counts calls: the core may drop what it is given.

Exit codes: 0 every attempt confirmed and clean; 1 at least one confirmed
attempt is contaminated, shifted or otherwise bad; 2 error; 4 no bad attempt
but some inconclusive ones, or the series stopped early.
"""
import argparse
import datetime
import hashlib
import importlib.util
import json
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
# The frozen bench of de46013b: its captures are the known-bad inputs.
BASELINE = HERE.parent.parent / "teensy41-usb-midi2-pr803"


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ur, recount = load("usb_report"), load("recount")

NOTE_ON, VELOCITY = 0x40903C00, 0xC1230000
# Sketch and echo notes, MIDI 2.0, on each of the 16 groups.
ONS = {0x40900000 | g << 24 | n << 8 for g in range(16) for n in (60 + g, 36)}
OFFS = {w & ~0x00100000 for w in ONS}
# The sketch's MIDI 1.0 notes on each cable, as little-endian words.
MIDI1_NOTES = {"%08x" % (d << 24 | (60 + g) << 16 | s << 8 | g << 4 | c)
               for g in range(16) for c, s, d in ((9, 0x90, 100), (8, 0x80, 0))}
RACE = {"rc": 1, "rz": 2}  # outcomes of ../race/src/main.cpp
SETTLE_S = 14   # as in usb_report.py --test reenum
# The sketch makes 52 send calls a second. From the last state before the
# re-attach to the first "sent" after the switch, less than 2 s are spent at
# alternate 1: 500 calls mean several seconds at alternate 0.
MIN_CALLS = 500


def sources(text):
    """{source: [[words of one line], ...]} of a listen capture."""
    out = {}
    for line in text.splitlines():
        m = re.fullmatch(r"rx(@\d+)?((?: [0-9a-f]{8})+)", line.strip())
        if m:
            out.setdefault(m[1] or "@0", []).append(m[2].split())
    return out


def known(message):
    """True for a message this sketch sends at alternate 1."""
    head = message[0]
    if len(message) != 2:
        return False
    if head & 0xFFFFFF00 == 0x30067D00:  # status, 7-bit data
        return message[1] >> 24 <= 1 and not message[1] & 0x00FC8080
    return (head in ONS and message[1] == VELOCITY) or (head in OFFS and message[1] == 0)


def classify(rx):
    """What one first capture holds, over all its sources. The two sources of
    macOS carry the same stream: they are one observation, never two."""
    out = {"empty": not rx, "midi1": False, "shifted": False, "unknown": [], "notes": 0,
           "first_words": {}}
    for source, lines in sorted(rx.items()):
        flat = [w for words in lines for w in words]
        out["first_words"][source] = flat[:4]
        out["midi1"] |= any(recount.MIDI1.match(w) or w in MIDI1_NOTES for w in flat)
        out["shifted"] |= any(words[0] == "c1230000" for words in lines)
        numbers = [int(w, 16) for w in flat]
        for m in ur.split_ump(numbers, ur.UMP_WORDS):
            if not known(m):
                out["unknown"].append("%s %s" % (source, " ".join("%08x" % w for w in m)))
        out["notes"] += sum(numbers[i:i + 2] == [NOTE_ON, VELOCITY]
                            for i in range(len(numbers) - 1))
    out["clean"] = not (out["empty"] or out["midi1"] or out["shifted"] or out["unknown"]) \
        and out["notes"] > 0
    return out


def first_sent(text):
    """The first "sent" value received by each source, the smallest of them."""
    found = []
    for lines in sources(text).values():
        numbers, high = [int(w, 16) for words in lines for w in words], None
        for m in ur.split_ump(numbers, ur.UMP_WORDS):
            if m[0] != 0x30067D03:
                continue
            v = (m[1] >> 16 & 3) << 14 | (m[1] >> 8 & 0x7F) << 7 | m[1] & 0x7F
            if m[1] >> 24:
                high = v
            elif high is not None:
                found.append(high << 16 | v)
                break
    return min(found) if found else None


def merge(first, other, where):
    """What a later capture of the same attempt shows is not to be lost."""
    for key in ("midi1", "shifted"):
        first[key] = first[key] or other[key]
    first["unknown"] = first["unknown"] + ["%s %s" % (where, u) for u in other["unknown"]]


def judge(alt_before, alt_after, first, before, after, echo, calls, race=None):
    """(status, reasons). status: clean, bad or inconclusive.
    before, after: sketch state before the re-attach and after the capture.
    calls: first "sent" after the switch minus the last one before.
    race: the command, for the image of ../race."""
    why = []
    if first["midi1"]:
        why.append("MIDI 1.0 words after the switch")
    if first["shifted"]:
        why.append("shifted UMP stream")
    if first["unknown"]:
        why.append("%d message(s) the sketch does not send" % len(first["unknown"]))
    if why and alt_before == 0:
        if alt_after != 1:
            why.append("GET_INTERFACE said %s after the capture" % alt_after)
        return "bad", why
    if alt_before != 0:
        why.append("GET_INTERFACE said %s before CoreMIDI was used, not 0" % alt_before)
    if alt_after != 1:
        why.append("GET_INTERFACE said %s after the capture, not 1" % alt_after)
    if first["empty"]:
        why.append("empty first capture")
    if why:
        return "inconclusive", why
    keys = ("alt", "reconnects", "sent", "dropped", "vel_ok", "vel_bad")
    if any(k not in before or k not in after for k in keys):
        return "inconclusive", ["sketch state incomplete"]
    if after["alt"] != 1:
        why.append("the sketch reports alternate %d" % after["alt"])
    if after["reconnects"] != before["reconnects"] + 1:
        why.append("reconnects went from %d to %d" % (before["reconnects"], after["reconnects"]))
    if race:
        if after.get("race") != RACE[race]:
            why.append("the sketch reports race outcome %s, expected %d" % (after.get("race"), RACE[race]))
        # rc: the words wait in the buffer; rz: they are already queued
        elif after.get("primed", 0) & 1 != (race == "rz"):
            why.append("endpoint primed before the switch: %s" % after.get("primed"))
        elif after.get("later_requests") != 0:
            why.append("%s USB request(s) after the wait" % after.get("later_requests"))
        elif after["primed"] >> 8 & 1 and not why:
            return "bad", ["the endpoint sent something after the switch, before any UMP"]
    elif calls is None or calls < MIN_CALLS:
        why.append("%s send calls before the switch: no proof of MIDI 1.0 calls at alternate 0" % calls)
    if not first["notes"]:
        why.append("no note in the first capture")
    if why:
        return "inconclusive", why
    if after["dropped"] != before["dropped"]:
        why.append("dropped went from %d to %d" % (before["dropped"], after["dropped"]))
    if not echo:
        why.append("host notes not echoed")
    if after["vel_ok"] <= before["vel_ok"] or after["vel_bad"] != before["vel_bad"]:
        why.append("host velocity: ok %d to %d, bad %d to %d" % (
            before["vel_ok"], after["vel_ok"], before["vel_bad"], after["vel_bad"]))
    return ("bad", why) if why else ("clean", [])


def tally(rows):
    return {"attempted": len(rows),
            "confirmed": sum(r["status"] != "inconclusive" for r in rows),
            "clean": sum(r["status"] == "clean" for r in rows),
            "bad": sum(r["status"] == "bad" for r in rows),
            "inconclusive": sum(r["status"] == "inconclusive" for r in rows),
            "contaminated": sum(r["first"]["midi1"] for r in rows),
            "shifted": sum(r["first"]["shifted"] for r in rows),
            "unknown_messages": sum(bool(r["first"]["unknown"]) for r in rows),
            # the port was opened, the board is at alternate 1, nothing came:
            # also what a stuck transmit endpoint would look like
            "silent_after_switch": sum(r["first"]["empty"] and r.get("alt_before") == 0
                                       and r.get("alt_after") == 1 for r in rows),
            "dropped": sum(any(w.startswith("dropped") for w in r.get("why", ())) for r in rows)}


def exit_code(counts, asked):
    if counts["bad"]:
        return 1
    return 4 if counts["inconclusive"] or counts["attempted"] < asked else 0


class Session:
    """One attempt's log, and the probe calls written to it."""

    def __init__(self, variant="midi2"):
        self.lines, self.serials, self.variant = [], set(), variant

    def probe(self, *args):
        code, out, err = ur.run([str(ur.PROBE)] + list(args))
        text = out.decode(errors="replace")
        self.lines.append("\n== teensy_probe %s (exit %d)" % (" ".join(args), code))
        self.lines.extend(text.splitlines() + err.splitlines())
        return code, text

    def usb(self, expected):
        """Identity checks without opening the port: (problem, alternate)."""
        code, out, err = ur.run(["/usr/sbin/ioreg", "-a", "-r", "-c", "IOUSBHostDevice",
                                 "-l", "-w0"])
        if code:
            return "ioreg exit %d %s" % (code, err), None
        nodes = ur.teensy_nodes(out)
        for n in nodes:
            self.serials.update(n["serials"])
        _, desc = self.probe("desc")
        _, midi = self.probe("midi")
        try:
            node = ur.select_node(nodes)
            block = ur.match_probe(ur.parse_probe(desc), node)
            checks = ur.check_variant(self.variant, expected, node, block) \
                + ur.check_midi(ur.parse_midi(midi), node)
        except (ValueError, TypeError) as exc:
            return "%s: %s" % (type(exc).__name__, exc), None
        failed = [t for ok, t in checks if ok is False]
        self.lines.extend("FAIL " + t for t in failed)
        alts = list(block["alt"].values())
        return (failed[0] if failed else None), alts[0] if len(alts) == 1 else None

    def alternate(self):
        """GET_INTERFACE alone, for the instant before the port is opened."""
        try:
            blocks = ur.parse_probe(self.probe("desc")[1])
        except ValueError as exc:
            self.lines.append("FAIL %s" % exc)
            return None
        alts = [a for b in blocks for a in b["alt"].values()]
        return alts[0] if len(alts) == 1 else None

    def save(self, path):
        text = ur.redact("\n".join(self.lines) + "\n", self.serials, ur.host_names())
        with open(path, "x") as f:  # never overwrite evidence
            f.write(text)


def identified(session, build, tries=3, first=None):
    """Passive listens until the sketch gives its build id; {} if it does not."""
    for _ in range(tries):
        text = session.probe("listen", "3")[1]
        if first is not None:
            merge(first, classify(sources(text)), "later capture")
        state = ur.decode_traffic(text)["state"]
        if state.get("build") == build:
            return state
    return {}


def attempt(command, expected, build, before, session, direct=False, race=False):
    """One re-attach and one switch. Returns (row, state for the next one)."""
    problem, _ = session.usb(expected)
    if problem:
        nothing = classify({})
        session.lines.append("RESULT attempt %s: inconclusive - not sent: %s" % (command, problem))
        return {"command": command, "status": "inconclusive", "why": ["not sent: " + problem],
                "alt_before": None, "alt_after": None, "calls": None, "first": nothing,
                "state": {}}, {}
    session.probe("listen", "1", command)
    time.sleep(SETTLE_S)
    if direct:  # identity is checked after the capture, before transmitting
        problem, alt_before = None, session.alternate()
    else:
        problem, alt_before = session.usb(expected)
    # The words below are the ones recount.py looks for.
    session.lines.append("INFO device state: GET_INTERFACE says alternate %s" % alt_before)
    _, text = session.probe("listen", "3")
    first = classify(sources(text))
    problem_after, alt_after = session.usb(expected)
    session.lines.append("after the capture: GET_INTERFACE answer %s" % alt_after)
    state, echo = {}, False
    if not problem and not problem_after:
        state = ur.decode_traffic(text)["state"]
        if state.get("build") != build:
            state = identified(session, build, first=first)
    if state:  # identity established: transmitting is allowed
        _, reply = session.probe("listen", "3", "send", str(ur.GROUPS[session.variant]))
        got = ur.decode_traffic(reply)
        echo = {g for g, n, v in got["notes"] if n == 36 and v == 0xC123} \
            == set(range(ur.GROUPS[session.variant]))
        # what was seen in the first capture must not disappear in the second
        second = classify(sources(reply))
        session.lines.append("second capture clean: %s" % second["clean"])
        merge(first, second, "second capture")
        state = {**state, **got["state"]}
    sent = first_sent(text)
    calls = None if sent is None or "sent" not in before else sent - before["sent"]
    status, why = judge(alt_before, alt_after, first, before, state, echo, calls,
                        command if race else None)
    why += [p for p in (problem, problem_after) if p]
    if (problem or problem_after) and status == "clean":
        status = "inconclusive"
    row = {"command": command, "order": "direct" if direct else "baseline", "status": status, "why": why, "alt_before": alt_before,
           "alt_after": alt_after, "calls": calls, "first": first, "state": state}
    session.lines.append("RESULT attempt %s: %s%s" % (command, status,
                                                    " - " + "; ".join(why) if why else ""))
    return row, state


def series(hexfile, count, outdir, direct=False, variant="midi2", race=False):
    expected = json.loads((HERE / ("expected/%s.json" % variant)).read_text())
    data = hexfile.read_bytes()
    build = ur.check_hex(variant, expected, data.decode("ascii", errors="replace"))
    if build.endswith(" race") != race:
        raise ValueError("--race and the image do not go together: %s" % build)
    if "trace" in build:
        raise ValueError("this is the trace image: it sends nothing at alternate 0")
    outdir.mkdir(parents=True, exist_ok=False)
    head = ["alternate 0 to 1, series started %s" % datetime.datetime.now(
                datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "image: sha256 %s" % hashlib.sha256(data).hexdigest(), "build id: %s" % build,
            "order: %s" % ("direct" if direct else "baseline")]
    session = Session(variant)
    session.lines = list(head)
    problem, _ = session.usb(expected)
    before = {} if problem else identified(session, build)
    session.save(outdir / "start.txt")
    if not before:
        print("not started, nothing transmitted: %s" % (problem or "build id not received"))
        return 2
    rows = []
    for i in range(1, count + 1):
        session = Session(variant)
        session.lines = head + ["attempt %d of %d" % (i, count)]
        try:
            row, state = attempt(("rz", "rc")[(i - 1) % 2], expected, build, before, session, direct, race)
        finally:  # the evidence is kept even if the script fails
            session.save(outdir / ("run-%03d.out" % i))
        rows.append(dict(row, number=i))
        counts = tally(rows)
        (outdir / "summary.json").write_text(json.dumps(
            {"head": head, "asked": count, "counts": counts, "attempts": rows}, indent=1) + "\n")
        print("%3d %s %-12s %s" % (i, row["command"], row["status"], "; ".join(row["why"])),
              flush=True)
        if not state:
            print("stopped: identity lost, nothing more is sent")
            break
        before = state
    print(json.dumps(counts))
    if race:
        for command in RACE:
            print(command, json.dumps(tally([r for r in rows if r["command"] == command])))
    return exit_code(counts, count)


def replay(directory, pattern="run-*.out"):
    """Known-bad and known-good real captures: {alternate: [counts]}."""
    out = {}
    for path in sorted(directory.glob(pattern)):
        for number, alt, rx in recount.listens(path.read_text().splitlines()):
            got = classify({k or "@0": v for k, v in rx.items()})
            out.setdefault(alt, []).append((path.name, number, got))
    return out


def self_test():
    failures = []

    def check(name, cond):
        print("%s %s" % ("ok  " if cond else "FAIL", name))
        if not cond:
            failures.append(name)

    note = "rx@%d 40903c00 c1230000\nrx@%d 40803c00 00000000\n"
    status = "rx@%d 30067d01 01000000\nrx@%d 30067d01 00000001\n"
    good = "".join(note % (s, s) + status % (s, s) for s in (1, 2))
    marker = "rx@2 643c9009 003c8008 017df004 00000104 00f70006\n"
    first = classify(sources(good))
    check("known good: two sources, clean", first["clean"] and first["notes"] == 2)
    check("known bad: MIDI 1.0 words first, on one source",
          classify(sources(marker + good))["midi1"])
    check("known bad: MIDI 1.0 words after a valid message",
          classify(sources(good + marker))["midi1"])
    check("known bad: MIDI 1.0 SysEx start only",
          classify(sources("rx@1 307df004 04010104\n" + good))["midi1"])
    tail = classify(sources("rx@1 00f70006\n" + good))
    check("known bad: residual tail of a MIDI 1.0 SysEx is not clean",
          not tail["clean"] and bool(tail["unknown"]))
    shifted = classify(sources("rx@1 c1230000 40803c00 00000000\n" + good))
    check("known bad: shifted stream", shifted["shifted"] and not shifted["clean"])
    altered = classify(sources(good.replace("c1230000", "c1220000")))
    check("known bad: velocity altered", not altered["clean"] and bool(altered["unknown"]))
    check("known bad: no note at all is not clean", not classify(sources(status % (1, 1)))["clean"])
    empty = classify(sources("listening sources=2 seconds=3\n"))
    check("known bad: empty capture", empty["empty"] and not empty["clean"])

    old = {"alt": 1, "reconnects": 4, "sent": 1000, "dropped": 2, "vel_ok": 3, "vel_bad": 0}
    new = {"alt": 1, "reconnects": 5, "sent": 1900, "dropped": 2, "vel_ok": 4, "vel_bad": 0}

    def verdict(before=0, after=1, capture=first, state=new, echo=True, calls=700):
        return judge(before, after, capture, old, state, echo, calls)[0]

    check("known good: confirmed switch", verdict() == "clean")
    check("already at alternate 1: inconclusive", verdict(before=1) == "inconclusive")
    check("no answer before: inconclusive", verdict(before=None) == "inconclusive")
    check("switch not observed after: inconclusive", verdict(after=0) == "inconclusive")
    check("empty capture: inconclusive", verdict(capture=empty) == "inconclusive")
    check("no re-attach counted: inconclusive", verdict(state=dict(new, reconnects=4)) == "inconclusive")
    check("no traffic at alternate 0: inconclusive", (verdict(calls=310), verdict(calls=None)) == ("inconclusive",) * 2)
    check("state missing: inconclusive", verdict(state={}) == "inconclusive")
    check("known bad: contaminated, even with no state left",
          verdict(capture=classify(sources(marker + good)), state={}) == "bad")
    check("known bad: shifted", verdict(capture=shifted) == "bad")
    dirty = classify(sources(marker + good))
    check("known bad: contaminated, last GET_INTERFACE lost", verdict(after=None, capture=dirty) == "bad")
    late = classify({})
    merge(late, dirty, "second capture")
    check("known bad: first capture empty, second contaminated", verdict(capture=late) == "bad")
    late = classify(sources(good))
    merge(late, tail, "later capture")
    check("known bad: unknown message in a later capture only", verdict(capture=late) == "bad")
    check("contaminated but already at alternate 1: not a switch",
          verdict(before=1, capture=dirty) == "inconclusive")
    two = "rx@1 30067d03 01000000\nrx@1 30067d03 00000905\nrx@1 30067d03 01000000\nrx@1 30067d03 00000a05\n"
    check("first \"sent\" of a capture, not the last", first_sent(two) == 9 * 128 + 5)
    check("known bad: dropped message", verdict(state=dict(new, dropped=3)) == "bad")
    check("known bad: no echo", verdict(echo=False) == "bad")
    check("known bad: velocity to the device", verdict(state=dict(new, vel_bad=1)) == "bad")

    check("race: outcome as asked, no call count needed", judge(
        0, 1, first, old, dict(new, race=1, primed=2 << 16, later_requests=0), True, None, "rc")[0] == "clean")
    check("known bad: transfer sent after the switch, unseen by the host", judge(0, 1, first, old,
          dict(new, race=1, primed=2 << 16 | 256, later_requests=0), True, None, "rc")[0] == "bad")
    check("known bad: race set-up not as intended", {judge(0, 1, first, old, dict(new, **r), True, None,
          c)[0] for c, r in (("rc", {"race": 1, "primed": 1, "later_requests": 0}),
                             ("rz", {"race": 2, "primed": 0, "later_requests": 0}),
                             ("rc", {"race": 1, "primed": 0, "later_requests": 1}),
                             ("rc", {"race": 1, "primed": 0}))} == {"inconclusive"})
    check("known bad: race that did not take place", {judge(0, 1, first, old, dict(new, **r), True,
          None, "rc")[0] for r in ({"race": 3}, {"race": 4}, {"race": 0}, {})} == {"inconclusive"})
    check("known bad: MIDI 1.0 note on cable 15", classify(sources("rx@1 644b90f9\n" + good))["midi1"])
    x16 = "".join("rx@1 %08x c1230000 %08x 00000000\n" % (0x40900000 | g << 24 | (60 + g) << 8,
                  0x40800000 | g << 24 | (60 + g) << 8) for g in range(16))
    check("known good: notes of 16 groups", classify(sources(x16))["clean"])

    rows = [{"status": "clean", "first": first}, {"status": "inconclusive", "first": empty},
            {"status": "bad", "first": classify(sources(marker + good))}]
    counts = tally(rows)
    check("tally: attempts, not sources", counts == {
        "attempted": 3, "confirmed": 2, "clean": 1, "bad": 1, "inconclusive": 1,
        "contaminated": 1, "shifted": 0, "unknown_messages": 1, "silent_after_switch": 0,
        "dropped": 0})
    check("tally: silence after a confirmed switch is counted apart", tally(
        [{"status": "inconclusive", "first": empty, "alt_before": 0, "alt_after": 1}]
        )["silent_after_switch"] == 1)
    check("exit codes", (exit_code(counts, 3), exit_code(tally(rows[:2]), 2),
                         exit_code(tally(rows[:1]), 1), exit_code(tally(rows[:1]), 2)) == (1, 4, 0, 4))

    # the 13 published baseline reports, core de46013b
    real = replay(BASELINE / "host/reports")
    for path in (BASELINE / "arduino/reports",):
        for alt, items in replay(path).items():
            real.setdefault(alt, []).extend(items)
    zero = [g for _, _, g in real.get(0, [])]
    print("     baseline replay: %d first listens after alternate 0, %d with MIDI 1.0 words, "
          "%d shifted" % (len(zero), sum(g["midi1"] for g in zero), sum(g["shifted"] for g in zero)))
    check("known bad (recorded): every baseline switch is contaminated",
          len(zero) > 0 and all(g["midi1"] and not g["clean"] for g in zero))
    midi2 = [(f, n, g) for f, n, g in real.get(1, []) if f.startswith("run-midi2-")
             and not g["shifted"]]
    odd = [(f, n, g["unknown"][:3], g["midi1"]) for f, n, g in midi2 if not g["clean"]]
    for item in odd:
        print("     not clean: %s line %d %s midi1=%s" % item)
    check("known good (recorded): %d unshifted listens of midi2 at alternate 1 are clean"
          % len(midi2), len(midi2) > 0 and not odd)
    quiet = [g for _, _, g in replay(BASELINE / "trace/series-ard2-midi2_serial",
                                     "report-*.log").get(0, [])]
    check("known good (recorded): %d real switches of a sketch silent at alternate 0 are clean"
          % len(quiet), len(quiet) > 0 and all(g["clean"] for g in quiet))
    print("%d failure(s)" % len(failures))
    return 1 if failures else 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--replay", type=Path)
    ap.add_argument("--hex", type=Path)
    ap.add_argument("--count", type=int, default=30)
    ap.add_argument("--outdir", type=Path)
    ap.add_argument("--variant", choices=sorted(ur.GROUPS), default="midi2")
    ap.add_argument("--race", action="store_true")
    ap.add_argument("--order", choices=("baseline", "direct"), default="baseline")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    if args.replay:
        for alt, items in sorted(replay(args.replay).items()):
            print("alternate %d: %d first listens, %d with MIDI 1.0 words, %d shifted, %d clean"
                  % (alt, len(items), sum(g["midi1"] for _, _, g in items),
                     sum(g["shifted"] for _, _, g in items), sum(g["clean"] for _, _, g in items)))
        return 0
    if not args.hex or not args.outdir or args.count < 1:
        ap.error("--hex and --outdir are needed")
    return series(args.hex, args.count, args.outdir, args.order == "direct",
                  args.variant, args.race)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # 1 means a bad attempt, never a crash
        print("error: %s: %s" % (type(exc).__name__, exc))
        sys.exit(2)
