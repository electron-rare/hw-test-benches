#!/usr/bin/env python3
"""Report what macOS sees of the Teensy. Standard library only.

  python3 -I usb_report.py --phase before         state before flashing
  python3 -I usb_report.py --variant midi2 --hex ../bench/.pio/build/midi2/firmware.hex
          [--traffic] [--test flexdata]
  python3 -I usb_report.py --variant midi2 --hex ... --test reenum   (alone)
  python3 -I usb_report.py --self-test            offline checks

Sources: ioreg, system_profiler and, when built, build/teensy_probe.
--traffic and --test make the probe transmit MIDI to the device; nothing is
sent unless the USB identity and the build id of the sketch match --variant
and --hex. The serial port is never opened.

Exit codes: 0 bench checks passed and every requested experiment observed
(read the RESULT lines, a PR defect can be among them); 1 a check or an
experiment failed; 2 error; 4 incomplete, an experiment is inconclusive.
"""
import argparse
import contextlib
import datetime
import hashlib
import importlib.util
import io
import json
import plistlib
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
VID = 0x16C0
PROBE = HERE / "build" / "teensy_probe"
GROUPS = {"midi2": 1, "midi2_serial": 1, "midi2_audio_serial": 1,
          "midi2_x4": 4, "midi2_x16": 16}
# Copied by hand from the table in the PR description (idProduct, bcdDevice,
# groups), so that one check does not come from the build being tested.
PR_TABLE = {"midi2": (0x0485, 0x0220, 1), "midi2_serial": (0x0489, 0x0230, 1),
            "midi2_audio_serial": (0x048A, 0x0240, 1), "midi2_x4": (0x0485, 0x0221, 4),
            "midi2_x16": (0x0485, 0x0222, 16)}
SPEEDS = {480000000: "config480", 12000000: "config12"}
# USB MIDI 2.0 (Release 2.0), Table 3-1: words per message type.
UMP_WORDS = (1, 1, 1, 2, 2, 4, 1, 1, 2, 2, 2, 3, 3, 4, 4, 4)
STATUS = {1: "alt", 2: "groups", 3: "sent", 4: "dropped", 6: "reconnects",
          7: "alt_at_reconfig", 8: "alt_after_config", 12: "alt0_calls",
          13: "alt0_nonzero", 14: "race", 5: "primed", 0x40: "midi1_took_at_1", 0x41: "midi1_sent_at_1", 15: "later_requests", 9: "vel_ok", 10: "vel_bad", 11: "arms"}
PR_HEAD = "40d88d3c70d7b772fd2cd08095eb62af6e82d661"


def run(cmd, timeout=60):
    """Return (exit code, stdout bytes, stderr text). Never hides a failure."""
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, b"", str(exc)
    return p.returncode, p.stdout, p.stderr.decode(errors="replace")


def walk(node):
    yield node
    for child in node.get("IORegistryEntryChildren", []):
        yield from walk(child)


def teensy_nodes(plist_bytes):
    """One dict per Teensy device found in `ioreg -a -r` output."""
    if not plist_bytes.strip():
        return []
    found = {}
    for root in plistlib.loads(plist_bytes):
        for node in walk(root):
            if node.get("idVendor") != VID or node.get("IOObjectClass") != "IOUSBHostDevice":
                continue
            interfaces, serials, ttys = [], set(), []
            for sub in walk(node):
                for key in ("USB Serial Number", "kUSBSerialNumberString", "IOTTYSuffix"):
                    if sub.get(key):
                        serials.add(str(sub[key]))
                if sub.get("IOCalloutDevice"):
                    ttys.append(sub["IOCalloutDevice"])
                if sub.get("IOObjectClass") == "IOUSBHostInterface":
                    interfaces.append(tuple(sub.get(k) for k in (
                        "bInterfaceNumber", "bAlternateSetting", "bNumEndpoints",
                        "bInterfaceClass", "bInterfaceSubClass", "bInterfaceProtocol")))
            key = (node.get("locationID"), node.get("idProduct"))
            found[key] = {
                "pid": node.get("idProduct"), "bcdDevice": node.get("bcdDevice"),
                "speed": node.get("UsbLinkSpeed"), "location": node.get("locationID"),
                "product": node.get("USB Product Name"),
                "interfaces": sorted(interfaces), "serials": serials, "ttys": ttys,
            }
    return list(found.values())


def descriptors(raw):
    """Split a configuration descriptor; raise ValueError if inconsistent."""
    if len(raw) < 9 or raw[1] not in (2, 7):
        raise ValueError("not a configuration descriptor")
    total = raw[2] | raw[3] << 8
    if total != len(raw):
        raise ValueError("wTotalLength %d, got %d bytes" % (total, len(raw)))
    out, i = [], 0
    while i < len(raw):
        n = raw[i]
        if n < 2 or i + n > len(raw):
            raise ValueError("bad bLength %d at offset %d" % (n, i))
        out.append(raw[i:i + n])
        i += n
    return out


def summarize_config(raw):
    """Interfaces with their alternate settings and MIDI class data."""
    result, current = [], None
    for d in descriptors(raw):
        if d[1] == 4:
            current = {"if": d[2], "alt": d[3], "eps": d[4], "class": d[5],
                       "sub": d[6], "bcdMSC": None, "ms_total": None, "ep_addr": [], "blocks": []}
            result.append(current)
        elif current is None:
            continue
        elif d[1] == 5:
            current["ep_addr"].append(d[2])
        elif current["class"] == 1 and current["sub"] == 3 and d[1] == 0x24 and d[2] == 1:
            current["bcdMSC"] = d[3] | d[4] << 8
            current["ms_total"] = d[5] | d[6] << 8
        elif d[1] == 0x25 and d[2] == 2:
            if len(d) != 4 + d[3]:
                raise ValueError("CS endpoint length does not match block count")
            current["blocks"].append(list(d[4:]))
    for itf in result:
        if len(itf["ep_addr"]) != itf["eps"]:
            raise ValueError("interface %d alt %d: bNumEndpoints mismatch" % (itf["if"], itf["alt"]))
    return result


def summarize_gtb(raw):
    if len(raw) < 5 or raw[:3] != b"\x05\x26\x01" or (raw[3] | raw[4] << 8) != len(raw) \
            or (len(raw) - 5) % 13:
        raise ValueError("bad Group Terminal Block header or length")
    blocks = []
    for i in range(5, len(raw), 13):
        b = raw[i:i + 13]
        if b[:3] != b"\x0d\x26\x02":
            raise ValueError("bad Group Terminal Block at offset %d" % i)
        blocks.append({"id": b[3], "type": b[4], "first_group": b[5], "groups": b[6],
                       "iBlockItem": b[7], "protocol": b[8]})
    return blocks


class Ambiguous(ValueError):
    """A capture that could mix two devices or two interfaces."""


def select_node(nodes):
    if len(nodes) != 1:
        raise Ambiguous("%d USB devices with VID 0x16c0, need exactly one" % len(nodes))
    return nodes[0]


def parse_probe(text):
    """`desc` output: one block per device, fields keyed by interface."""
    blocks = []
    for line in text.splitlines():
        f = line.split()
        if not f:
            continue
        if f[0] == "device" and len(f) == 4:
            blocks.append({"pid": int(f[1], 16), "bcd": int(f[2], 16), "location": int(f[3], 16),
                           "config": None, "alt": {}, "gtb": {}})
        elif blocks and len(f) == 3 and f[0] == "config":
            blocks[-1]["config"] = bytes.fromhex(f[2])
        elif blocks and len(f) == 3 and f[0] in ("alt", "gtb"):
            key = int(f[1])
            if key in blocks[-1][f[0]]:
                raise Ambiguous("two %s answers for interface %d" % (f[0], key))
            blocks[-1][f[0]][key] = int(f[2]) if f[0] == "alt" else bytes.fromhex(f[2])
    return blocks


def match_probe(blocks, node):
    found = [b for b in blocks if (b["location"], b["pid"], b["bcd"]) ==
             (node["location"], node["pid"], node["bcdDevice"])]
    if len(found) != 1:
        raise Ambiguous("%d probe captures match location, PID and bcdDevice" % len(found))
    return found[0]


def parse_midi(text):
    devices = []
    for line in text.splitlines():
        m = re.match(r"device offline=(-?\d+) protocol=(-?\d+) location=0x([0-9a-f]+)", line)
        if m:
            devices.append({"offline": int(m[1]), "protocol": int(m[2]), "location": int(m[3], 16),
                            "source": [], "destination": []})
            continue
        m = re.match(r'\s+(source|destination) name=".*" protocol=(-?\d+)$', line)
        if m and devices:
            devices[-1][m[1]].append(int(m[2]))
    return devices


def check_midi(devices, node):
    online = [d for d in devices if d["offline"] == 0]
    stale = len(devices) - len(online)
    out = [(None, "INFO %d offline CoreMIDI entr(y/ies) named Teensy (stale cache)" % stale)]
    if len(online) != 1:
        return out + [(False, "%d online CoreMIDI Teensy devices, need exactly one" % len(online))]
    d = online[0]
    out.append((bool(d["source"]), "CoreMIDI sources, protocols %s" % d["source"]))
    out.append((bool(d["destination"]), "CoreMIDI destinations, protocols %s" % d["destination"]))
    out.append((None, "INFO CoreMIDI device protocol %d (1 = MIDI 1.0, 2 = MIDI 2.0, -1 = none)"
                % d["protocol"]))
    out.append((None, "INFO CoreMIDI USBLocationID 0x%08x, USB location 0x%08x (property "
                "not validated on a real capture)" % (d["location"], node["location"])))
    return out


def check_variant(variant, expected, node, block):
    """List of (ok, text). ok None: information only (text starts with INFO)."""
    device = bytes.fromhex(expected["device"])
    pid, bcd = device[10] | device[11] << 8, device[12] | device[13] << 8
    pr_pid, pr_bcd, pr_groups = PR_TABLE[variant]
    out = [(node["pid"] == pid and node["bcdDevice"] == bcd,
            "matches the build: idProduct 0x%04x bcdDevice 0x%04x, build has 0x%04x 0x%04x"
            % (node["pid"], node["bcdDevice"], pid, bcd)),
           (node["pid"] == pr_pid and node["bcdDevice"] == pr_bcd,
            "matches the PR description: idProduct 0x%04x bcdDevice 0x%04x" % (pr_pid, pr_bcd))]
    key = SPEEDS.get(node["speed"])
    if key is None:
        return out + [(False, "unknown link speed %r" % node["speed"])]
    out.append((None, "INFO link speed %d, compared with %s" % (node["speed"], key)))
    config = summarize_config(bytes.fromhex(expected[key]))
    seen = sorted((i[0], i[3], i[4]) for i in node["interfaces"])
    out.append((sorted((i["if"], i["class"], i["sub"]) for i in config if i["alt"] == 0) == seen,
                "matches the build: interfaces (number, class, subclass) %s" % seen))
    midi = [i["if"] for i in config if i["class"] == 1 and i["sub"] == 3 and i["alt"] == 0]
    ifnum = midi[0]
    if block["config"] is None:
        out.append((False, "configuration descriptor not read"))
    else:
        out.append((block["config"] == bytes.fromhex(expected[key]),
                    "matches the build: configuration descriptor, byte for byte"))
        for i in summarize_config(block["config"]):
            if i["if"] == ifnum and i["alt"] == 1:
                out.append((i["ms_total"] == 7, "MS header wTotalLength on alternate 1, read from the "
                            "board: %s (USB MIDI 2.0 Table 5-2: 7)" % i["ms_total"]))
    if set(block["gtb"]) != {ifnum}:
        out.append((False, "Group Terminal Blocks: no answer for MIDI interface %d alone" % ifnum))
    else:
        out.append((block["gtb"][ifnum] == bytes.fromhex(expected["gtb"]),
                    "matches the build: Group Terminal Blocks, byte for byte"))
        out.append((len(summarize_gtb(block["gtb"][ifnum])) == pr_groups,
                    "matches the PR description: %d group(s)" % pr_groups))
    if set(block["alt"]) != {ifnum}:
        out.append((False, "GET_INTERFACE: no answer for MIDI interface %d alone" % ifnum))
    else:
        active = [i[1] for i in node["interfaces"] if i[0] == ifnum]
        out.append((None, "INFO device state: GET_INTERFACE says alternate %d; "
                    "ioreg bAlternateSetting %s (not validated on a real capture)"
                    % (block["alt"][ifnum], active)))
    return out


def split_ump(words, sizes):
    """Whole messages only; a partial tail is left out."""
    out, i = [], 0
    while i < len(words):
        n = sizes[words[i] >> 28]
        if i + n > len(words):
            break
        out.append(words[i:i + n])
        i += n
    return out


def decode_stream(messages):
    """Sketch status, logs and notes of one source."""
    state, half, log, raw, notes, build = {}, {}, [], [], [], {}
    for m in messages:
        if m[0] >> 28 == 3 and (m[0] & 0x00FFFF00) == 0x00067D00:
            ident, part = m[0] & 0xFF, m[1] >> 24
            v = ((m[1] >> 16 & 3) << 14) | ((m[1] >> 8 & 0x7F) << 7) | (m[1] & 0x7F)
            if part == 1:
                half[ident] = v
                continue
            if ident not in half:
                continue
            v |= half.pop(ident) << 16
            if ident == 0x20:
                log.append((v, []))
            elif ident == 0x21 and log:
                log[-1][1].append(v)
            elif ident == 0x22:
                raw.append(v)
            elif 0x30 <= ident <= 0x3F:
                build[ident - 0x30] = v.to_bytes(4, "big")
            elif 0x10 <= ident <= 0x1F:
                state["rx_type_%X" % (ident - 0x10)] = v
            elif ident in STATUS:
                state[STATUS[ident]] = v
        elif m[0] >> 28 in (2, 4) and (m[0] >> 16 & 0xF0) == 0x90:
            notes.append((m[0] >> 24 & 0xF, m[0] >> 8 & 0x7F,
                          m[1] >> 16 if m[0] >> 28 == 4 else None))
    joined = b"".join(build[k] for k in sorted(build))
    if build and sorted(build) == list(range(len(build))) and b"\0" in joined:
        state["build"] = joined.split(b"\0")[0].decode(errors="replace")
    return {"state": state, "log": log, "raw": raw, "notes": notes}


def decode_traffic(text):
    """`listen` output. macOS can expose several sources that each deliver the
    same stream, so every source is decoded on its own ("rx@N"). State and
    logs come from the source that carries the most of them; "disagree" is
    set if another source carries a different log. Notes are pooled."""
    streams = {}
    for line in text.splitlines():
        f = line.split()
        if f and (f[0] == "rx" or f[0].startswith("rx@")):
            streams.setdefault(f[0], []).extend(
                split_ump([int(x, 16) for x in f[1:]], UMP_WORDS))
    decoded = [decode_stream(streams[k]) for k in sorted(streams)]
    if not decoded:
        return {"state": {}, "log": [], "raw": [], "notes": [], "disagree": False}
    best = max(decoded, key=lambda d: (len(d["raw"]) + len(d["log"]), len(d["state"])))
    return {"state": best["state"], "log": best["log"], "raw": best["raw"],
            "notes": [n for d in decoded for n in d["notes"]],
            "disagree": any((d["log"] or d["raw"]) and
                            (d["log"], d["raw"]) != (best["log"], best["raw"]) for d in decoded)}


def hex_image(text):
    """Contiguous byte runs of an Intel HEX file."""
    runs, base = [], 0
    for line in text.split():
        if not line.startswith(":"):
            raise ValueError("not an Intel HEX file")
        rec = bytes.fromhex(line[1:])
        if len(rec) < 5 or len(rec) != rec[0] + 5 or sum(rec) & 0xFF:
            raise ValueError("bad Intel HEX record")
        kind, data = rec[3], rec[4:-1]
        if kind == 4:
            base = int.from_bytes(data, "big") << 16
        elif kind == 2:
            base = int.from_bytes(data, "big") << 4
        elif kind == 0:
            at = base + (rec[1] << 8 | rec[2])
            if runs and runs[-1][0] + len(runs[-1][1]) == at:
                runs[-1][1].extend(data)
            else:
                runs.append((at, bytearray(data)))
    return [bytes(d) for _, d in runs]


def check_hex(variant, expected, text):
    """Return the build id of an image that holds this variant, else raise."""
    runs = hex_image(text)
    for key in ("device", "config480", "config12", "gtb"):
        if not any(bytes.fromhex(expected[key]) in r for r in runs):
            raise ValueError("the .hex does not contain the %s descriptor of %s" % (key, variant))
    ids = {m.group(0).decode() for r in runs
           for m in re.finditer(rb"BENCHID\|[a-z0-9_]+\|[0-9a-f]{8}\|[A-Za-z0-9 :]+", r)}
    if len(ids) != 1:
        raise ValueError("the .hex holds %d build ids, need exactly one" % len(ids))
    build = ids.pop()
    if build.split("|")[1:3] != [variant, PR_HEAD[:8]]:
        raise ValueError("the .hex was built as %s" % build.split("|")[1:3])
    return build


def identity_problem(usb_checks, state, build):
    """None when the device may be transmitted to."""
    bad = [t for ok, t in usb_checks if ok is False]
    if bad:
        return "USB or CoreMIDI identity: " + bad[0]
    if state.get("build") != build:
        return "build id %r from the device, %r in the .hex" % (state.get("build"), build)
    return None


# Words per message type as ump_words_for_mt() in usb_midi2.c:39-48 has them
# at de46013b (type 0xD returned 2). Kept to recognise that defect: the
# candidate core returns 4.
PR_WORDS = (1, 1, 1, 2, 2, 4, 1, 1, 2, 2, 2, 3, 3, 2, 4, 4)


def sent_messages(text):
    """The words the probe sent, without the SysEx command."""
    out = []
    for line in text.splitlines():
        f = line.split()
        if f and f[0] == "tx" and f[-1] == "status=0":
            words = [int(x, 16) for x in f[1:-1]]
            if words[0] != 0x30047D7F:
                out.append(words)
        elif f and f[0] == "tx":
            return []
    return out


def flex_outcome(text):
    """(outcome, how) for one seq5/seqd capture: whole, split or unknown."""
    got, sent = decode_traffic(text), sent_messages(text)
    words = [w for m in sent for w in m]
    logged = [w for _, w in got["log"]]
    if not sent or not got["state"].get("arms"):
        return "inconclusive", "nothing sent, or the sketch did not report an open log"
    if got["disagree"]:
        return "inconclusive", "the CoreMIDI sources delivered different logs"
    if any(n != len(w) for n, w in got["log"]) or got["raw"] != words:
        return "inconclusive", "log incomplete, or the words received differ from the words sent"
    if logged == sent:
        return "whole", "read correctly"
    if logged == split_ump(words, PR_WORDS):
        return "split", "split by the firmware, the 4 words arrived"
    return "inconclusive", "neither the words as sent nor the split of usb_midi2.c"


def check_traffic(variant, text, before, protocols):
    """(outcome, checks) for one `listen N send GROUPS` capture."""
    got = decode_traffic(text)
    state, notes = got["state"], got["notes"]
    if not state or not notes:
        return "inconclusive", [(False, "empty capture: no sketch status or no note")]
    want = set(range(PR_TABLE[variant][2]))
    mine = {g for g, n, _ in notes if n == 60 + g}
    echo = {g for g, n, _ in notes if n == 36}
    out = [(None, "INFO sketch state %s" % json.dumps(state, sort_keys=True)),
           (mine == want, "device notes received on groups %s" % sorted(mine)),
           (echo == want, "host notes echoed on exactly the declared groups: %s" % sorted(echo))]

    def delta(key):
        if key not in state or key not in before:
            return None
        return state[key] - before[key]

    out.append((delta("dropped") == 0, "messages dropped by the device during the test: %s"
                % delta("dropped")))
    if state.get("alt") == 1 and protocols and all(p == 2 for p in protocols):
        velocities = {v for g, n, v in notes if n == 36 or n == 60 + g}
        out.append((velocities == {0xC123}, "16-bit velocity preserved to the host: %s"
                    % sorted("%04x" % v if v is not None else "7-bit" for v in velocities)))
        out.append(((delta("vel_ok") or 0) > 0 and delta("vel_bad") == 0,
                    "16-bit velocity preserved to the device: ok +%s bad +%s"
                    % (delta("vel_ok"), delta("vel_bad"))))
    else:
        out.append((None, "INFO 16-bit velocity not judged: alternate %s, CoreMIDI protocols %s"
                    % (state.get("alt"), protocols)))
    return ("observed" if all(ok is not False for ok, _ in out) else "failed"), out


def reenum_outcome(passes):
    """passes: {"rz": [(alt before the detach, alt before the core's reset,
    alt after it), ...], "rc": [...]}; the last two are read in the interrupt
    that handles SET_CONFIGURATION. Only the trace image reports the last."""
    rz, rc = passes.get("rz", []), passes.get("rc", [])
    if len(rz) != 3 or len(rc) != 3:
        return "inconclusive", "missing passes: %d control, %d run, need 3 and 3" % (len(rz), len(rc))
    if any(p[2] not in (0, 1) for p in rz + rc):
        return "inconclusive", "alternate after SET_CONFIGURATION not measured: this image has no witness"
    if rz != [(1, 0, 0)] * 3:
        return "inconclusive", "control did not read 0 three times: %s" % rz
    if any(p[:2] != (1, 1) for p in rc):
        return "inconclusive", "alternate 1 was not kept until SET_CONFIGURATION: %s" % rc
    if [p[2] for p in rc] == [0] * 3:
        return "observed", "alternate 1 on entry, 0 at the end of SET_CONFIGURATION, 3 of 3"
    if 1 in [p[2] for p in rc]:
        return "failed", "alternate 1 still set at the end of SET_CONFIGURATION: %s" % rc
    return "inconclusive", "runs disagree or were not measured: %s" % rc


def alt0_outcome(before, after):
    """UMP write() and read() called by the trace image at alternate 0."""
    keys = ("alt0_calls", "alt0_nonzero")
    if any(k not in before or k not in after for k in keys):
        return "inconclusive", "not measured: this image does not count these calls"
    calls, nonzero = after["alt0_calls"] - before["alt0_calls"], after["alt0_nonzero"]
    if nonzero:
        return "failed", "%d UMP call(s) at alternate 0 did not return 0" % nonzero
    if calls <= 0:
        return "inconclusive", "no UMP call was made at alternate 0"
    return "observed", "%d UMP calls at alternate 0, half write() and half read(), all returned 0 " \
        "(nothing was pending to read)" % calls


def verdict(check_failed, outcomes):
    """(exit code, verdict line). outcomes: one per requested experiment."""
    if "failed" in outcomes or check_failed:
        return 1, "NOT passed"
    if "inconclusive" in outcomes:
        return 4, "incomplete"
    return 0, "bench checks passed, see RESULT lines"


def redact(text, serials, hosts):
    for s in sorted(serials, key=len, reverse=True):
        for form in (s, s.encode("utf-16-le").hex()):
            text = re.sub(re.escape(form), "<serial>", text, flags=re.I)
    text = re.sub(r"usbmodem\w+", "usbmodem<redacted>", text, flags=re.I)
    text = re.sub(r"(Serial Number\s*[:=]\s*)(?!<serial>)\S+", r"\1<serial>", text, flags=re.I)
    text = re.sub(r"(/private)?/(Users|home)/[^\s\"':]+", "<path>", text, flags=re.I)
    names = {n for h in hosts for n in (h, h.split(".")[0])}
    for h in sorted(names, key=len, reverse=True):
        if h:
            text = re.sub(re.escape(h), "<host>", text, flags=re.I)
    return text


def host_names():
    code, out, _ = run(["/usr/sbin/scutil", "--get", "LocalHostName"])
    return [socket.gethostname()] + ([out.decode().strip()] if not code else [])


def profiler_blocks(text):
    """Indented blocks of system_profiler that mention the Teensy VID."""
    lines, out = text.splitlines(), []
    for i, line in enumerate(lines):
        if "0x16c0" not in line.lower():
            continue
        indent = len(line) - len(line.lstrip())
        start = i
        while start > 0 and len(lines[start]) - len(lines[start].lstrip()) >= indent:
            start -= 1
        end = i
        while end + 1 < len(lines) and (not lines[end + 1].strip() or
                                        len(lines[end + 1]) - len(lines[end + 1].lstrip()) >= indent):
            end += 1
        out.extend(x for x in lines[start:end + 1] if "Location ID" not in x)
    return out


def report(variant, outdir, phase="after", hexfile=None, traffic=False, tests=()):
    lines = ["Teensy USB report %s" % datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "phase: %s" % phase, "variant under test: %s" % (variant or "none")]
    serials, check_failed, errored = set(), False, False
    outcomes = {}
    requested = (["traffic"] if traffic else []) + list(tests)

    def add(checks):
        nonlocal check_failed
        for ok, text in checks:
            lines.append(text if ok is None else "%s %s" % ("PASS" if ok else "FAIL", text))
            check_failed = check_failed or ok is False

    def probe(*args, required=True):
        nonlocal check_failed
        code, out, err = run([str(PROBE)] + list(args))
        text = out.decode(errors="replace")
        lines.append("\n== teensy_probe %s (exit %d)" % (" ".join(args), code))
        lines.extend(text.splitlines() + err.splitlines())
        if required and (code or any(x.startswith("error") for x in text.splitlines())):
            check_failed = True
        return text

    def usb_nodes():
        nonlocal errored
        code, out, err = run(["/usr/sbin/ioreg", "-a", "-r", "-c", "IOUSBHostDevice", "-l", "-w0"])
        if code:
            lines.append("ERROR ioreg exit %d %s" % (code, err))
            errored = True
            return []
        found = teensy_nodes(out)
        for n in found:
            serials.update(n["serials"])
        return found

    expected, build = None, None
    if hexfile:
        expected = json.loads((HERE / "expected" / (variant + ".json")).read_text())
        data = hexfile.read_bytes()
        build = check_hex(variant, expected, data.decode("ascii", errors="replace"))
        lines.append("flashed image (as declared by the operator): sha256 %s" % hashlib.sha256(data).hexdigest())
        lines.append("build id in that image: %s" % build)
        lines.append("operator condition: captured right after flashing")

    nodes = usb_nodes()
    _, sw, _ = run(["/usr/bin/sw_vers", "-productVersion"])
    lines.append("macOS %s" % sw.decode().strip())
    lines.append("\n== ioreg")
    if not nodes:
        lines.append("no device with VID 0x16c0")
    for n in nodes:
        lines.append("idVendor=0x%04x idProduct=0x%04x bcdDevice=0x%04x speed=%s location=0x%08x product=%r" %
                     (VID, n["pid"], n["bcdDevice"], n["speed"], n["location"], n["product"]))
        for i in n["interfaces"]:
            lines.append("  interface %d alt=%d endpoints=%d class=%d subclass=%d protocol=%d" % i)
        for t in n["ttys"]:
            lines.append("  serial port %s" % t)
    lines.append("\n== system_profiler SPUSBHostDataType")
    code, out, err = run(["/usr/sbin/system_profiler", "SPUSBHostDataType"])
    lines.extend(profiler_blocks(out.decode(errors="replace")) if not code
                 else ["ERROR exit %d %s" % (code, err)])

    def identify(decode):
        """Fresh USB, CoreMIDI and build-id checks. Sends no MIDI."""
        found = usb_nodes() if decode is False else nodes
        desc, midi = probe("desc"), probe("midi")
        node = select_node(found)
        block = match_probe(parse_probe(desc), node)
        devices = parse_midi(midi)
        checks = check_variant(variant, expected, node, block) + check_midi(devices, node)
        if decode:
            if block["config"] is not None:
                lines.append("\n== decoded config")
                lines.extend(json.dumps(x) for x in summarize_config(block["config"]))
            for g in block["gtb"].values():
                lines.append("\n== decoded Group Terminal Blocks")
                lines.extend(json.dumps(x) for x in summarize_gtb(g))
            lines.append("\n== checks against %s" % variant)
        add(checks)
        state = {}
        if all(ok is not False for ok, _ in checks):
            state = decode_traffic(probe("listen", "3"))["state"]
        problem = identity_problem(checks, state, build)
        add([(problem is None, problem or "identity: USB variant and build id match, safe to transmit")])
        online = [d for d in devices if d["offline"] == 0]
        protocols = online[0]["source"] + online[0]["destination"] if len(online) == 1 else []
        return problem, state, protocols

    def experiments():
        problem, state, protocols = identify(True)
        if problem:
            for name in requested:
                outcomes[name] = ("inconclusive", "not run, nothing transmitted: identity not established")
            return
        if traffic:
            text = probe("listen", "4", "send", str(PR_TABLE[variant][2]))
            result, checks = check_traffic(variant, text, state, protocols)
            add(checks)
            outcomes["traffic"] = (result, "notes on the declared groups, both directions")
        if "flexdata" in tests:
            if state.get("alt") != 1:
                outcomes["flexdata"] = ("inconclusive", "alternate 1 not observed just before the test")
            else:
                got, how = flex_outcome(probe("listen", "3", "seq5"))
                add([(got == "whole", "control, type 0x5 packet: " + how)])
                if got != "whole":
                    outcomes["flexdata"] = ("inconclusive", "the control failed: " + how)
                else:
                    text = probe("listen", "3", "seqd")
                    got, how = flex_outcome(text)
                    log = decode_traffic(text)["log"]
                    lines.append("decoded sketch log (words per message as read):")
                    lines.extend("  %d: %s" % (n, " ".join("%08x" % w for w in words)) for n, words in log)
                    outcomes["flexdata"] = ({"whole": "observed", "split": "failed"}.get(got, "inconclusive"),
                                            "type 0xD packet: " + how)
        if "reenum" in tests:
            passes, after = {"rz": [], "rc": []}, {}
            for cmd in ["rz", "rc"] * 3:
                problem, before, _ = identify(False)
                if problem or before.get("alt") != 1 or "reconnects" not in before:
                    lines.append("re-enumeration stopped: identity or alternate 1 not established")
                    break
                probe("listen", "1", cmd)
                time.sleep(14)
                problem, after, _ = identify(False)
                if problem or after.get("reconnects") != before["reconnects"] + 1:
                    lines.append("re-enumeration stopped: the device did not come back configured")
                    break
                passes[cmd].append((before["alt"], after.get("alt_at_reconfig"),
                                    after.get("alt_after_config")))
            outcomes["reenum"] = reenum_outcome(passes)
            outcomes["alt0 io"] = alt0_outcome(state, after)

    if not PROBE.exists():
        lines.append("\n== teensy_probe not built: descriptors and CoreMIDI not read")
        check_failed = True
    elif phase == "before":
        probe("midi", required=False)
    elif variant:
        try:
            experiments()
        except (ValueError, TypeError) as exc:
            lines.append("\nERROR capture rejected: %s: %s" % (type(exc).__name__, exc))
            errored = True
    else:
        probe("desc")
        probe("midi")

    for name in requested + [n for n in outcomes if n not in requested]:
        result, how = outcomes.get(name, ("inconclusive", "not run"))
        outcomes[name] = (result, how)
        lines.append("RESULT %s: %s - %s" % (name, result, how))
    status, text = verdict(check_failed, [r for r, _ in outcomes.values()])
    if errored:
        status, text = 2, "error"
    if not variant:
        text = "information only"
    lines.append("\nverdict: %s" % text)
    text = redact("\n".join(lines) + "\n", serials, host_names())
    outdir.mkdir(parents=True, exist_ok=True)
    path = outdir / ("usb-%s-%s-%s.txt" % (variant or "any", phase,
                                           datetime.datetime.now().strftime("%Y%m%d-%H%M%S")))
    path.write_text(text)
    print(text + "written: %s" % path.name)
    return status


def make_hex(data):
    def record(addr, kind, payload):
        raw = bytes([len(payload), addr >> 8, addr & 0xFF, kind]) + payload
        return ":" + (raw + bytes([-sum(raw) & 0xFF])).hex().upper()

    out = [record(0, 4, b"\x60\x00")]
    out += [record(i, 0, data[i:i + 16]) for i in range(0, len(data), 16)]
    return "\n".join(out + [":00000001FF"]) + "\n"


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, HERE.parent / "bench/scripts" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def self_test():
    failures = []

    def check(name, cond):
        print("%s %s" % ("ok  " if cond else "FAIL", name))
        if not cond:
            failures.append(name)

    def rejects(fn, data):
        try:
            fn(data)
        except ValueError:
            return True
        return False

    recorded = (HERE / "testdata/ioreg-usb-serial.plist").read_bytes()
    nodes = teensy_nodes(recorded)
    check("recorded ioreg: one Teensy, PID 0x0483, 3 interfaces, high speed",
          len(nodes) == 1 and nodes[0]["pid"] == 0x0483 and len(nodes[0]["interfaces"]) == 3
          and nodes[0]["speed"] == 480000000)
    expected = json.loads((HERE / "expected/midi2.json").read_text())
    empty = {"config": None, "alt": {}, "gtb": {}}
    bad = check_variant("midi2", expected, nodes[0], empty)
    check("known bad: serial-only firmware fails the midi2 checks",
          [ok for ok, _ in bad[:2]] == [False, False])

    node = teensy_nodes((HERE / "testdata/ioreg-midi2-synthetic.plist").read_bytes())[0]
    config, gtb = expected["config480"], expected["gtb"]
    desc = "device 0x0485 0x0220 0x%08x\nconfig 0 %s\nalt 0 1\ngtb 0 %s\n" % (node["location"], config, gtb)
    midi = ('device offline=0 protocol=2 location=0x%08x entities=1 name="Teensy MIDI 2.0"\n'
            '  entity 0 name="x"\n    source name="x" protocol=2\n    destination name="x" protocol=2\n'
            % node["location"])

    def passes(results):
        return all(ok is not False for ok, _ in results)

    block = match_probe(parse_probe(desc), node)
    check("known good (synthetic): descriptors and CoreMIDI pass",
          passes(check_variant("midi2", expected, node, block)) and passes(check_midi(parse_midi(midi), node)))
    offline = midi.replace("offline=0", "offline=1")
    check("known bad: only an offline CoreMIDI device", not passes(check_midi(parse_midi(offline), node)))
    check("known bad: no CoreMIDI device", not passes(check_midi([], node)))
    check("known bad: two online CoreMIDI devices", not passes(check_midi(parse_midi(midi + midi), node)))
    check("known bad: two USB devices with the same PID",
          rejects(select_node, [node, dict(node, location=2)]))
    check("known bad: duplicate capture of one device",
          rejects(lambda b: match_probe(b, node), parse_probe(desc + desc)))
    check("known bad: capture from another location",
          rejects(lambda b: match_probe(b, node), parse_probe(desc.replace("0x%08x" % node["location"], "0x00000009"))))
    check("known bad: full speed link against high speed descriptor",
          not passes(check_variant("midi2", expected, dict(node, speed=12000000), block)))
    check("known bad: unknown link speed",
          not passes(check_variant("midi2", expected, dict(node, speed=None), block)))
    check("known bad: wrong bcdDevice",
          not passes(check_variant("midi2", expected, dict(node, bcdDevice=0x0221), block)))
    check("known bad: answer from the wrong interface",
          not passes(check_variant("midi2", expected, node, dict(block, alt={2: 1}))))

    def status(ident, value):
        out = []
        for part, h in ((1, value >> 16), (0, value & 0xFFFF)):
            out.append("rx %08x %08x" % (0x30067D00 | ident,
                       part << 24 | (h >> 14) << 16 | (h >> 7 & 0x7F) << 8 | (h & 0x7F)))
        return out

    def logged(*messages):
        lines = []
        for m in messages:
            lines += status(0x20, len(m))
            for w in m:
                lines += status(0x21, w)
        return "\n".join(lines)

    def status(ident, value):
        out = []
        for part, h in ((1, value >> 16), (0, value & 0xFFFF)):
            out.append("rx %08x %08x" % (0x30067D00 | ident,
                       part << 24 | (h >> 14) << 16 | (h >> 7 & 0x7F) << 8 | (h & 0x7F)))
        return out

    def capture(sent, read, raw=None, arms=True):
        lines = ["tx 30047d7f 4c470000 status=0"]
        lines += ["tx %s status=0" % " ".join("%08x" % w for w in m) for m in sent]
        for m in read:
            lines += status(0x20, len(m))
            for w in m:
                lines += status(0x21, w)
        for w in ([w for m in sent for w in m] if raw is None else raw):
            lines += status(0x22, w)
        if arms:
            lines += status(0x0B, 1)
        return "\n".join(lines)

    check("status decoder: 32-bit value",
          decode_traffic("\n".join(status(9, 0xC1234567)))["state"] == {"vel_ok": 0xC1234567})
    big = [0xD0100100, 0x54455854, 0x64657620, 0x41424344]
    note, clock = [0x40904000, 0xC1230000], [0x10F80000]
    sent = [big, note, clock, clock, clock, [0x40904100, 0xC1230000],
            [0x40804000, 0], [0x40804100, 0]]
    split = split_ump([w for m in sent for w in m], PR_WORDS)
    check("flex data: derived split starts D(2), 1, 2, C(3)", [len(m) for m in split[:4]] == [2, 1, 2, 3])
    check("flex data: read whole", flex_outcome(capture(sent, sent))[0] == "whole")
    check("flex data: split as usb_midi2.c", flex_outcome(capture(sent, split))[0] == "split")
    check("known bad: 0xD read as 3 words",
          flex_outcome(capture(sent, [big[:3], [big[3]] + note] + sent[2:]))[0] == "inconclusive")
    altered = [big[:1] + [0x54455800] + big[2:]] + sent[1:]
    check("known bad: 0xD payload altered",
          flex_outcome(capture(sent, altered, [w for m in altered for w in m]))[0] == "inconclusive")
    sx8 = [[0x500E0054] + big[1:]] + sent[1:]
    wrong = [[0x500E0054, big[1], 0, big[3]]] + sent[1:]
    check("control: SysEx8 read whole", flex_outcome(capture(sx8, sx8))[0] == "whole")
    check("known bad: SysEx8 altered", flex_outcome(capture(sx8, wrong))[0] == "inconclusive")
    check("known bad: log message missing", flex_outcome(capture(sent, sent[1:]))[0] == "inconclusive")
    check("known bad: log never opened", flex_outcome(capture(sent, sent, arms=False))[0] == "inconclusive")

    # real captures from a midi2_serial board, two CoreMIDI sources
    def recorded_capture(name):
        return (HERE / "testdata" / name).read_text()

    seq5, seqd = recorded_capture("listen-seq5.txt"), recorded_capture("listen-seqd.txt")
    check("recorded: SysEx8 control read whole", flex_outcome(seq5)[0] == "whole")
    check("recorded: type 0xD split as usb_midi2.c", flex_outcome(seqd)[0] == "split")
    merged = recorded_capture("listen-seq5-two-sources-merged.txt")
    got = decode_traffic(merged)
    check("known bad (recorded): two sources without tags give a doubled log, device counted one",
          flex_outcome(merged)[0] == "inconclusive" and got["state"]["rx_type_5"] == 1
          and sum(w[0] >> 28 == 5 for _, w in got["log"]) == 2)
    one_source = "\n".join(l for l in seq5.splitlines() if not l.startswith("rx@2"))
    check("recorded: one source alone gives the same answer", flex_outcome(one_source)[0] == "whole")
    other = seq5.replace("rx@2 30067d22 01012845", "rx@2 30067d22 01012846")
    check("known bad: sources that disagree", other != seq5 and flex_outcome(other)[0] == "inconclusive")

    check("known bad: unmeasured experiment gives a nonzero code",
          verdict(False, ["observed", "inconclusive"]) == (4, "incomplete"))
    check("known bad: failed experiment", verdict(False, ["failed"])[0] == 1)
    check("known good verdict", verdict(False, ["observed"]) == (0, "bench checks passed, see RESULT lines"))

    ok_checks = [(True, "x"), (None, "INFO")]
    check("identity: matching build id may transmit", identity_problem(ok_checks, {"build": "A"}, "A") is None)
    check("known bad: failed identity check blocks transmission",
          identity_problem([(False, "pid")], {"build": "A"}, "A") is not None)
    check("known bad: other build id blocks transmission",
          identity_problem(ok_checks, {"build": "B"}, "A") is not None)
    check("known bad: no build id blocks transmission", identity_problem(ok_checks, {}, "A") is not None)

    # known bad, whole report: identity fails, so the probe is never asked to send
    calls = []
    saved = globals()["run"], globals()["PROBE"]

    def fake_run(cmd, timeout=60):
        if cmd[0] == "/usr/sbin/ioreg":
            return 0, recorded, ""
        if cmd[0] == str(HERE):
            calls.append(cmd[1:])
        return 0, b"", ""

    with tempfile.TemporaryDirectory() as tmp:
        image = Path(tmp) / "a.hex"
        image.write_text(make_hex(b"".join(bytes.fromhex(expected[k]) for k in
                         ("device", "config480", "config12", "gtb")) + b"\0BENCHID|midi2|" + PR_HEAD[:8].encode() + b"|x\0"))
        globals()["run"], globals()["PROBE"] = fake_run, HERE
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                code = report("midi2", Path(tmp), hexfile=image, traffic=True, tests=("flexdata",))
        finally:
            globals()["run"], globals()["PROBE"] = saved
        check("known bad: failed identity, no listen at all, nonzero code",
              code != 0 and calls and not any(c[0] == "listen" for c in calls))

    body = b"".join(bytes.fromhex(expected[k]) for k in ("device", "config480", "config12", "gtb"))
    good_id = b"\0BENCHID|midi2|" + PR_HEAD[:8].encode() + b"|Jan 1 2026 00:00:00\0"
    check("hex: matching image accepted",
          check_hex("midi2", expected, make_hex(body + good_id)).startswith("BENCHID|midi2|"))
    other = json.loads((HERE / "expected/midi2_x4.json").read_text())
    check("known bad: .hex of another variant",
          rejects(lambda t: check_hex("midi2_x4", other, t), make_hex(body + good_id)))
    check("known bad: .hex without build id", rejects(lambda t: check_hex("midi2", expected, t), make_hex(body)))
    check("known bad: corrupted .hex record",
          rejects(lambda t: check_hex("midi2", expected, t), make_hex(body + good_id).replace("00000001FF", "00000001FE")))

    def traffic_text(groups, dropped):
        lines = []
        for g in groups:
            lines.append("rx %08x c1230000" % (0x40900000 | g << 24 | (60 + g) << 8))
            lines.append("rx %08x c1230000" % (0x40902400 | g << 24))
        for ident, v in ((1, 1), (4, dropped), (9, 2), (10, 0)):
            lines += status(ident, v)
        return "\n".join(lines)

    base = {"dropped": 0, "vel_ok": 1, "vel_bad": 0}
    check("traffic: good capture", check_traffic("midi2", traffic_text([0], 0), base, [2, 2])[0] == "observed")
    check("known bad: echo on an undeclared group",
          check_traffic("midi2", traffic_text([0, 1], 0), base, [2, 2])[0] == "failed")
    check("known bad: drops during the test",
          check_traffic("midi2", traffic_text([0], 3), base, [2, 2])[0] == "failed")
    check("known bad: empty capture", check_traffic("midi2", "", {}, [2, 2])[0] == "inconclusive")
    check("velocity not judged on a MIDI 1.0 endpoint",
          any("not judged" in t for _, t in check_traffic("midi2", traffic_text([0], 0), base, [1, 1])[1]))

    good = {"rz": [(1, 0, 0)] * 3, "rc": [(1, 1, 0)] * 3}
    check("re-enumeration: 3 and 3", reenum_outcome(good)[0] == "observed")
    check("known bad: alternate 1 left by the core", reenum_outcome(
        dict(good, rc=[(1, 1, 0), (1, 1, 1), (1, 1, 0)]))[0] == "failed")
    check("known bad: image without the after-reset witness", reenum_outcome(
        {"rz": [(1, 0, None)] * 3, "rc": [(1, 1, None)] * 3})[0] == "inconclusive")
    check("known bad: witness latched nothing", reenum_outcome(
        dict(good, rc=[(1, 1, 255)] * 3))[0] == "inconclusive")
    check("known bad: alternate already 0 on entry of a run", reenum_outcome(
        dict(good, rc=[(1, 0, 0)] * 3))[0] == "inconclusive")
    check("known bad: one pass missing", reenum_outcome({"rz": good["rz"], "rc": good["rc"][:2]})[0] == "inconclusive")
    check("known bad: control not zero", reenum_outcome({"rz": [(1, 1, 0)] * 3, "rc": good["rc"]})[0] == "inconclusive")

    zero = {"alt0_calls": 2, "alt0_nonzero": 0}
    check("alternate 0 calls: all returned 0", alt0_outcome(zero, dict(zero, alt0_calls=80))[0] == "observed")
    check("known bad: a UMP call at alternate 0 returned nonzero",
          alt0_outcome(zero, {"alt0_calls": 80, "alt0_nonzero": 1})[0] == "failed")
    check("known bad: no call at alternate 0, or no counter",
          (alt0_outcome(zero, zero)[0], alt0_outcome({}, {})[0]) == ("inconclusive",) * 2)

    guard = load_script("upload_guard")
    allowed = guard.upload_problem
    check("guard: one explicit environment", allowed(["upload"], "midi2", "midi2", ["midi2"]) is None)
    for name, args in (("no -e", (["upload"], "midi2", "midi2", [])),
                       ("two -e", (["upload"], "midi2", "midi2", ["midi2", "midi2_x4"])),
                       ("nobuild", (["nobuild", "upload"], "midi2", "midi2", ["midi2"])),
                       ("link probe", (["upload"], "probe_usbmidi2_symbol", "probe_usbmidi2_symbol",
                                       ["probe_usbmidi2_symbol"])),
                       ("variable unset", (["upload"], "midi2", None, ["midi2"]))):
        check("known bad: guard refuses " + name, allowed(*args) is not None)
    check("known bad: core at another commit", guard.core_problem("0" * 40, "") is not None)
    check("known bad: core tree modified", guard.core_problem(PR_HEAD, " M teensy4/usb.c") is not None)
    check("core at the PR head and clean", guard.core_problem(PR_HEAD, "") is None)

    for env, groups in GROUPS.items():
        e = json.loads((HERE / ("expected/%s.json" % env)).read_text())
        try:
            ok = True
            for key in ("config480", "config12"):
                alt1 = [i for i in summarize_config(bytes.fromhex(e[key]))
                        if i["class"] == 1 and i["sub"] == 3 and i["alt"] == 1]
                ids = list(range(1, groups + 1))
                ok = ok and len(alt1) == 1 and alt1[0]["bcdMSC"] == 0x200 and alt1[0]["blocks"] == [ids, ids]
            gtb = summarize_gtb(bytes.fromhex(e["gtb"]))
            ok = ok and [(b["id"], b["first_group"], b["protocol"]) for b in gtb] == \
                [(n + 1, n, 0x11) for n in range(groups)]
        except ValueError as exc:
            print(exc)
            ok = False
        check("%s: ELF descriptors are consistent, %d group(s)" % (env, groups), ok)

    raw = bytes.fromhex(expected["config480"])
    for env in GROUPS:
        e = json.loads((HERE / ("expected/%s.json" % env)).read_text())
        for key in ("config480", "config12"):
            totals = [i["ms_total"] for i in summarize_config(bytes.fromhex(e[key]))
                      if i["class"] == 1 and i["sub"] == 3 and i["alt"] == 1]
            check("%s %s: ELF has MS header wTotalLength 7 on alternate 1" % (env, key), totals == [7])
    check("known bad: truncated configuration is rejected", rejects(summarize_config, raw[:-1]))
    broken = bytearray(raw)
    broken[9] = 0
    check("known bad: zero bLength is rejected", rejects(summarize_config, bytes(broken)))
    check("known bad: truncated block descriptor is rejected",
          rejects(summarize_gtb, bytes.fromhex(expected["gtb"])[:-1]))
    r = redact("sn ABC45670 abc45670 /dev/cu.UsbModem123 on BOX.local my-Mac /Users/someone/x",
               {"Abc45670"}, ["box.local", "My-Mac"])
    check("redaction removes serial, port, host and path in any case",
          not re.search("45670|123|box|my-mac|someone", r, re.I))
    print("%d failure(s)" % len(failures))
    return 1 if failures else 0


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--variant", choices=sorted(GROUPS))
    ap.add_argument("--phase", choices=("before", "after"), default="after")
    ap.add_argument("--hex", type=Path, help="the image that was just flashed")
    ap.add_argument("--traffic", action="store_true", help="send test notes and check what comes back")
    ap.add_argument("--test", action="append", default=[], choices=("flexdata", "reenum"))
    ap.add_argument("--outdir", type=Path, default=HERE / "reports")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    if args.variant and (args.phase != "after" or not args.hex):
        ap.error("--variant goes with --phase after and needs --hex")
    if (args.traffic or args.test) and not args.variant:
        ap.error("--traffic and --test need --variant")
    if "reenum" in args.test and (args.traffic or args.test != ["reenum"]):
        ap.error("--test reenum runs alone, in its own invocation, after the others")
    return report(args.variant, args.outdir, args.phase, args.hex, args.traffic, args.test)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        print(redact("error: %s: %s" % (type(exc).__name__, exc), set(), host_names()))
        sys.exit(2)
