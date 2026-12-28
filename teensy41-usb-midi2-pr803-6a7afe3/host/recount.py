#!/usr/bin/env python3
"""Recount, from the run reports, what the host received around the switch to
alternate setting 1.

usage: python3 -I recount.py [REPORTS_DIR]

A "listen" is one "teensy_probe listen" block that received words. It is
classed by the last "GET_INTERFACE says alternate N" line since the previous
listen: that line is read before any program opens the CoreMIDI port, so the
first listen after "alternate 0" is the one during which macOS switches to
alternate 1. Later listens of the same identification are not counted.

- MIDI 1.0 note: the word 643c9009 (USB-MIDI 1.0 note on, note 60, as a
  little-endian 32-bit word) appears in the block.
- MIDI 1.0 first: the first word of at least one source is that note or the
  start of a status SysEx of the sketch (xx7df004).
- shifted: a line starts with c1230000, the second word of the sketch's
  MIDI 2.0 note on, cut off from its first word.
"""
import re
import sys
from pathlib import Path

NOTE = "643c9009"
MIDI1 = re.compile(r"(643c9009|[0-9a-f]{2}7df004)$")


def listens(lines):
    """Yield (line number, alternate, {source: [line words, ...]})."""
    alt, i = None, 0
    while i < len(lines):
        found = re.search(r"GET_INTERFACE says alternate (\d)", lines[i])
        if found:
            alt = int(found[1])
        if lines[i].startswith("== teensy_probe listen") and alt is not None:
            first, rx, j = i + 1, {}, i + 1
            while j < len(lines) and not lines[j].startswith(("== ", "RESULT", "INFO", "PASS", "FAIL")):
                m = re.match(r"rx(@\d+)? (.*)", lines[j])
                if m:
                    rx.setdefault(m[1], []).append(m[2].split())
                j += 1
            if rx:  # a command-only listen receives nothing
                yield first, alt, rx
                alt = None
        i += 1


def main(argv):
    reports = Path(argv[0]) if argv else Path(__file__).resolve().parent / "reports"
    total = {0: [0, 0, 0, 0], 1: [0, 0, 0, 0]}  # listens, note, first, shifted
    files = sorted(reports.glob("run-*.out"))
    if not files:
        print("no run-*.out in %s" % reports, file=sys.stderr)
        return 2
    print("%-36s %-4s %-7s %s" % ("file", "alt", "listens", "shifted (line numbers)"))
    for path in files:
        per = {0: [0, []], 1: [0, []]}
        for number, alt, rx in listens(path.read_text().splitlines()):
            note = any(NOTE in words for src in rx.values() for words in src)
            first = any(MIDI1.match(src[0][0]) for src in rx.values())
            shifted = any(words[0] == "c1230000" for src in rx.values() for words in src)
            for k, v in enumerate((True, note, first, shifted)):
                total[alt][k] += v
            per[alt][0] += 1
            if shifted:
                per[alt][1].append(number)
        for alt, (count, shifted) in per.items():
            if count:
                print("%-36s %-4d %-7d %s" % (path.name, alt, count, shifted or "-"))
    for alt, (count, note, first, shifted) in total.items():
        print("\nfirst listen after GET_INTERFACE said alternate %d: %d" % (alt, count))
        print("  with the MIDI 1.0 note 643c9009: %d of %d" % (note, count))
        print("  starting with a MIDI 1.0 packet: %d of %d" % (first, count))
        print("  with a shifted UMP stream:       %d of %d" % (shifted, count))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
