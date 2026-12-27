#!/usr/bin/env python3
"""Turn what the guest received into "teensy_probe listen" lines.

  python3 -I midi_hex_to_listen.py midi-NAME.ump > listen-NAME.txt
  python3 -I midi_hex_to_listen.py midi-NAME.hex > listen-NAME.txt
  python3 -I midi_hex_to_listen.py --self-test

.ump: the UMP words read from /dev/snd/umpC*D0, little-endian: exact.
.hex: the text of "amidi -d", MIDI 1.0 converted by the kernel. A status
message of the sketch (F0 7D id part s2 s1 s0 F7) is one SysEx7 UMP and is
rebuilt exactly; channel and system messages become their one-word UMP. Any
other SysEx, or a message cut or damaged, is refused. 16-bit velocities and the
group are not recoverable and are not needed by the trace decoder.
Exit codes: 0 ok; 1 refused input; 2 usage or file error.
"""
import re
import struct
import sys
import tempfile
from pathlib import Path

# Words per message type, USB MIDI 2.0 Table 3-1.
UMP_WORDS = (1, 1, 1, 2, 2, 4, 1, 1, 2, 2, 2, 3, 3, 4, 4, 4)
# Data bytes after a status byte (MIDI 1.0).
SYSTEM = {0xF1: 1, 0xF2: 2, 0xF3: 1, 0xF6: 0, 0xF8: 0, 0xFA: 0, 0xFB: 0, 0xFC: 0,
          0xFE: 0, 0xFF: 0}


class Refused(ValueError):
    pass


def from_ump(raw):
    if not raw or len(raw) % 4:
        raise Refused("empty, or not a whole number of 32-bit words")
    words = struct.unpack("<%dI" % (len(raw) // 4), raw)
    out, i = [], 0
    while i < len(words):
        n = UMP_WORDS[words[i] >> 28]
        if i + n > len(words):
            raise Refused("last UMP message cut short")
        out.append(words[i:i + n])
        i += n
    return out


def from_hex(text):
    data = []
    for token in text.split():
        if not re.fullmatch(r"(?:[0-9A-Fa-f]{2})+", token):
            raise Refused("not a hex byte: %r" % token[:20])
        data.extend(bytes.fromhex(token))
    if not data:
        raise Refused("no byte")
    out, sysex, status, args = [], None, None, []
    for at, b in enumerate(data):
        if b >= 0xF8:  # real time, may come inside another message
            if b not in SYSTEM:
                raise Refused("unknown status 0x%02x at byte %d" % (b, at))
            out.append((0x10000000 | b << 16,))
        elif sysex is not None:
            if b == 0xF7:
                if len(sysex) != 6 or sysex[0] != 0x7D:
                    raise Refused("SysEx ending at byte %d is not a status message of the "
                                  "sketch (%d data bytes)" % (at, len(sysex)))
                d = sysex
                out.append((0x30060000 | d[0] << 8 | d[1],
                            d[2] << 24 | d[3] << 16 | d[4] << 8 | d[5]))
                sysex = None
            elif b >= 0x80:
                raise Refused("SysEx interrupted by 0x%02x at byte %d" % (b, at))
            else:
                sysex.append(b)
        elif b == 0xF0:
            if args:
                raise Refused("message cut at byte %d" % at)
            sysex, status = [], None
        elif b >= 0x80:
            if args or b == 0xF7 or (b >= 0xF0 and b not in SYSTEM):
                raise Refused("unexpected status 0x%02x at byte %d" % (b, at))
            status = b
            if b == 0xF6:
                out.append((0x10F60000,))
                status = None
        else:
            if status is None:
                raise Refused("data byte without status at byte %d" % at)
            args.append(b)
            need = SYSTEM[status] if status >= 0xF0 else (1 if status >> 4 in (0xC, 0xD) else 2)
            if len(args) == need:
                kind = 0x1 if status >= 0xF0 else 0x2
                out.append((kind << 28 | status << 16 | args[0] << 8
                            | (args[1] if need == 2 else 0),))
                args = []
                if status >= 0xF0:
                    status = None
    if sysex is not None or args:
        raise Refused("the input ends inside a message")
    return out


def lines(messages):
    return "".join("rx@1 %s\n" % " ".join("%08x" % w for w in m) for m in messages)


def self_test():
    failures = []

    def check(name, cond):
        print("%s %s" % ("ok  " if cond else "FAIL", name))
        if not cond:
            failures.append(name)

    status = [(0x30067D55, 0x01012345), (0x30067D55, 0x00037F00)]
    ump = struct.pack("<4I", *[w for m in status for w in m])
    hexed = "F0 7D 55 01 01 23 45 F7\n90 3C 64\nF0 7D 55 00 03 7F 00 F7\n3C 00\n"
    check("known good UMP", lines(from_ump(ump)) ==
          "rx@1 30067d55 01012345\nrx@1 30067d55 00037f00\n")
    got = from_hex("F0 7D 55 01 01 23 45 F7\n90 3C 64 3C 00 F8\nF0 7D 55 00 F8 03 7F 00 F7\n")
    check("known good hex: the same UMP, running status and real time handled",
          [m for m in got if m[0] >> 28 == 3] == status
          and (0x20903C64,) in got and (0x20903C00,) in got and got.count((0x10F80000,)) == 2)

    def bad(name, fn, data, message):
        try:
            fn(data)
        except Refused as exc:
            check("known bad refused: %s -> %s" % (name, exc), message in str(exc))
        else:
            check("known bad refused: %s" % name, False)

    bad("cut UMP word", from_ump, ump[:-1], "whole number")
    bad("cut UMP message", from_ump, ump[:-4], "cut short")
    bad("empty UMP", from_ump, b"", "empty")
    bad("cut SysEx", from_hex, hexed[:20], "ends inside")
    bad("starts inside a SysEx", from_hex, hexed[6:], "without status")
    bad("one byte of a status lost", from_hex, hexed.replace("23 45", "45"), "not a status")
    bad("SysEx interrupted", from_hex, hexed.replace("23 45 F7", "90 3C 64"), "interrupted")
    bad("other SysEx", from_hex, "F0 41 01 02 03 04 05 F7", "not a status")
    bad("not hex", from_hex, "F0 zz", "not a hex byte")
    bad("empty text", from_hex, "", "no byte")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "m.hex"
        path.write_text(hexed[:20])
        check("command line: nonzero exit on a cut input", main([str(path)]) == 1)
    print("self-test %s" % ("FAILED" if failures else "passed"))
    return 1 if failures else 0


def main(argv):
    if argv == ["--self-test"]:
        return self_test()
    if len(argv) != 1 or Path(argv[0]).suffix not in (".ump", ".hex"):
        print(__doc__, file=sys.stderr)
        return 2
    path = Path(argv[0])
    try:
        messages = (from_ump(path.read_bytes()) if path.suffix == ".ump"
                    else from_hex(path.read_text(encoding="ascii")))
    except OSError as exc:
        print("ERROR %s" % exc, file=sys.stderr)
        return 2
    except (Refused, UnicodeDecodeError) as exc:
        print("ERROR refused: %s" % exc, file=sys.stderr)
        return 1
    sys.stdout.write(lines(messages))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
