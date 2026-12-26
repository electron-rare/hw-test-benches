"""Reference models and strict comparator for the PR 508 flanger bench.

    python3 -I reference.py --self-test
    python3 -I reference.py [--base FILE] [--pr FILE]
                            [--base-sha SHA] [--pr-sha SHA]
                            [--allow-hostsim]

A capture must say hw=teensy41. --allow-hostsim also accepts hw=hostsim, the
captures written by sim/run.sh on a computer.

--base and --pr name the capture expected for each variant; the variant and
SHA in the capture header must agree. The SHA defaults are the two commits
built by platformio.ini. The before/after table is printed only when both
captures are given and both pass.

Columns are labelled by origin:
  meas    read from the capture only. "meas:|out|>8192" counts output samples
          above +8192 or below -8192, outside what the input can produce, so a
          sentinel was read. It is a lower bound on the out-of-bounds reads:
          not every such read shows up this way.
  model   computed here, not observed on the board. "model:taps_wrapped"
          counts delay taps folded by the modulo, not samples.
  vs      capture compared with a model. "rms_ideal" is the RMS gap, in LSB,
          to a floating-point fractional delay on the unlimited input history,
          over the samples whose requested delay fits the delay line
          (nan when that is under 1 % of them).

A capture passes when it matches, sample for sample, the model of its variant:
  "pr"    the corrected flanger, written from the input history;
  "base"  an emulation of the pre-PR code on a ring buffer surrounded by the
          same sentinel values.
"""

# The model of the "base" version below follows effect_flange.cpp of the Teensy
# Audio library (PaulStoffregen/Audio), which carries this notice:
#
#   Audio Library for Teensy 3.X
#   Copyright (c) 2014, Pete (El Supremo)
#
#   Permission is hereby granted, free of charge, to any person obtaining a copy
#   of this software and associated documentation files (the "Software"), to deal
#   in the Software without restriction, including without limitation the rights
#   to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
#   copies of the Software, and to permit persons to whom the Software is
#   furnished to do so, subject to the following conditions:
#
#   The above copyright notice and this permission notice shall be included in
#   all copies or substantial portions of the Software.
#
#   THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
#   IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
#   FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
#   AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
#   LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
#   OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
#   THE SOFTWARE.
#
import math
import re
import struct
import sys

BLOCK, FS, INPUT_BOUND, GUARD, LINE = 128, 44100.0, 8192, 1024, 1536
SHAS = {"base": "3039be2773e86daf1f381a1e8bdc1e6a55ed11f1",
        "pr": "c77a5f8e53fe45b6922595d3ce331d1f8299baa6"}
POS, NEG = 0x7000, -0x7000

# name, api, dlen, offset, depth, rate, blocks, canary -- as in src/main.cpp
CASE_LIST = [
    ("passthru", "begin", 512, 0, 0, 0.0, 32, POS),
    ("passthru_depth", "voices", 512, 0, 100, 17.0, 32, POS),
    ("static", "begin", 512, 100, 50, 0.0, 32, POS),
    ("depth0", "begin", 512, 100, 0, 17.0, 32, POS),
    ("inbounds", "voices", 512, 128, 60, 17.0, 32, POS),
    ("oob_begin", "begin", 512, 200, 100, 17.0, 32, POS),
    ("oob_begin_neg", "begin", 512, 200, 100, 17.0, 32, NEG),
    ("oob_voices", "voices", 512, 200, 100, 17.0, 32, POS),
    ("oob_voices_neg", "voices", 512, 200, 100, 17.0, 32, NEG),
    ("negdepth", "voices", 512, 20, -50, 17.0, 32, POS),
    ("example_begin", "begin", 768, 192, 192, 17.0, 32, POS),
    ("example_voices", "voices", 768, 192, 192, 17.0, 32, POS),
    ("example05_begin", "begin", 768, 192, 192, 0.5, 192, POS),
    ("example05_voices", "voices", 768, 192, 192, 0.5, 192, POS),
    ("doc_short_begin", "begin", 256, 128, 64, 3.0, 32, POS),
    ("doc_short_voices", "voices", 256, 128, 64, 3.0, 32, POS),
    ("doc_long_begin", "begin", 1536, 1152, 192, 0.0625, 64, POS),
    ("doc_long_voices", "voices", 1536, 1152, 192, 0.0625, 64, POS),
]
NAMES = [c[0] for c in CASE_LIST]
CASES = {c[0]: dict(zip(("api", "dlen", "offset", "depth", "rate", "blocks",
                         "canary"), c[1:])) for c in CASE_LIST}

# CMSIS-DSP sinTable_q15: 512 steps per period plus the closing entry.
TABLE = [min(32767, math.floor(math.sin(2 * math.pi * i / 512) * 32768 + 0.5))
         for i in range(513)]

_cache = {}


def sin_q15(x):
    i, f = x >> 6, (x & 63) << 9
    v = ((0x8000 - f) * TABLE[i]) >> 16
    v = ((v * 65536) + f * TABLE[i + 1]) >> 16
    return v * 2


def sine_sum():
    if "sum" not in _cache:
        h = 2166136261
        for x in range(32768):
            h = ((h ^ (sin_q15(x) & 0xFFFF)) * 16777619) & 0xFFFFFFFF
        _cache["sum"] = h
    return _cache["sum"]


def noise(count):
    s, out = 0x12345678, []
    for _ in range(count):
        s ^= (s << 13) & 0xFFFFFFFF
        s ^= s >> 17
        s ^= (s << 5) & 0xFFFFFFFF
        out.append(((s >> 16) & 0x3FFF) - 8192)
    return out


def wrap16(v):
    return ((v + 32768) & 0xFFFF) - 32768


def half(v):
    """C integer division by 2 (truncates toward zero)."""
    return v // 2 if v >= 0 else -((-v) // 2)


def f32(v):
    return struct.unpack("f", struct.pack("f", v))[0]


def lfo(rate, count):
    """Yield (phase, sine) for every sample."""
    incr = int(f32(rate) * 2147483648.0 / FS)
    phase = 0
    for _ in range(count):
        yield phase, sin_q15((phase >> 16) & 0x7FFF)
        phase = (phase + incr) & 0x7FFFFFFF


def setup(variant, name):
    """Return (effective offset, effective depth, begin(), voices())."""
    c = CASES[name]
    top = c["dlen"] // 2 - 1
    offset, depth = c["offset"], c["depth"]
    ok = 1
    if offset > top:
        offset, ok = top, 0
    if c["api"] == "begin":
        return offset, depth, ok, -1
    voices = ok
    if variant == "pr":
        limit = min(offset, top - offset)
        if abs(depth) > limit:
            depth, voices = max(-limit, min(limit, depth)), 0
    return offset, depth, 1, voices


def model(variant, name):
    """Return (output samples, statistics)."""
    key = (variant, name)
    if key not in _cache:
        _cache[key] = _model(variant, name)
    return _cache[key]


def _model(variant, name):
    c = CASES[name]
    offset, depth = setup(variant, name)[:2]
    n_len, count = c["dlen"] // 2, c["blocks"] * BLOCK
    x = noise(count)
    stats = {"oob_reads": 0, "taps_wrapped": 0, "interp_err": 0.0}
    if offset == 0:
        return x, stats
    out = []
    if variant == "pr":
        for n, (_, s) in enumerate(lfo(c["rate"], count)):
            k, frac = divmod(s * depth, 32768)
            taps = []
            for delay in (offset + k, offset + k + 1):
                m = delay % n_len          # the ring holds delays 0..n_len-1
                if m != delay and (delay == offset + k or frac):
                    stats["taps_wrapped"] += 1
                taps.append(x[n - m] if n >= m else 0)
            a, b = taps
            out.append(wrap16(half(x[n] + a + (((b - a) * frac) >> 15))))
        return out, stats

    mem = [c["canary"]] * (GUARD + LINE + GUARD)
    mem[GUARD:GUARD + n_len] = [0] * n_len
    circ = 0
    for n, (phase, s) in enumerate(lfo(c["rate"], count)):
        circ = (circ + 1) % n_len
        mem[GUARD + circ] = x[n]
        idx = circ - (offset + ((s * depth) >> 15))
        if idx < 0:
            idx += n_len
        if idx >= n_len:
            idx -= n_len
        idx1 = idx - 1 if s < 0 else idx + 1
        if idx1 < 0:
            idx1 += n_len
        if idx1 >= n_len:
            idx1 -= n_len
        bad = sum(not 0 <= i < n_len for i in (idx, idx1))
        stats["oob_reads"] += bad
        a, b = mem[GUARD + idx], mem[GUARD + idx1]
        weight = (phase >> 1) & 0x7FFF
        if not bad:  # interpolation error, valid taps only
            f = ((s * depth) % 32768) / 32768
            w = weight / 32768
            stats["interp_err"] = max(stats["interp_err"],
                                      abs((w if s < 0 else -w) - f))
        frac = wrap16(((b - a) * weight) >> 15)
        out.append(wrap16(half(mem[GUARD + circ] + a + frac)))
    return out, stats


def ideal(name):
    """Float flanger on the unlimited input history, parameters as requested
    after the offset limit of begin()/voices(). Returns (samples, in_range)."""
    key = ("ideal", name)
    if key not in _cache:
        c = CASES[name]
        offset = setup("base", name)[0]
        count = c["blocks"] * BLOCK
        x = noise(count)
        rate, top = f32(c["rate"]), c["dlen"] // 2 - 1
        out, valid = [], []
        for n in range(count):
            if offset == 0:
                out.append(float(x[n]))
                valid.append(True)
                continue
            delay = offset + c["depth"] * math.sin(2 * math.pi * n * rate / FS)
            valid.append(0 <= delay <= top)
            t = n - delay
            i = math.floor(t)
            f = t - i
            a = x[i] if 0 <= i <= n else 0
            b = x[i + 1] if 0 <= i + 1 <= n else 0
            out.append((x[n] + a + (b - a) * f) / 2)
        _cache[key] = (out, valid)
    return _cache[key]


def rms_ideal(data, name):
    ref, valid = ideal(name)
    sq = [(d - r) ** 2 for d, r, v in zip(data, ref, valid) if v]
    out_of_range = 100.0 * (1 - sum(valid) / len(valid))
    usable = len(sq) >= len(data) // 100   # a handful of samples says nothing
    return (math.sqrt(sum(sq) / len(sq)) if usable else float("nan")), out_of_range


def sentinel_hits(data):
    return sum(abs(v) > INPUT_BOUND for v in data)


def diff(a, b):
    idx = [i for i, (p, q) in enumerate(zip(a, b)) if p != q]
    return len(idx) + abs(len(a) - len(b)), idx


def take(lines, pos, prefix):
    if pos >= len(lines) or not lines[pos].startswith(prefix + " "):
        got = lines[pos][:40] if pos < len(lines) else "end of file"
        raise ValueError("line %d: expected %s, got %r" % (pos + 1, prefix, got))
    return lines[pos]


KEYS = {
    "BENCH flange 2": ("variant", "sha", "hw", "block", "fs", "audio_irq",
                       "sinsum"),
    "CASE": ("name", "api", "dlen", "offset", "depth", "rate", "blocks",
             "canary", "begin", "voices"),
    "ENDCASE": ("name", "samples", "updates", "canary_ok", "lost"),
}
SAMPLE = re.compile(r"-?[0-9]{1,5}")


def fields(lines, pos, prefix):
    """Read a key=value line: each expected key once, nothing else."""
    line = take(lines, pos, prefix)
    out = {}
    for token in line[len(prefix) + 1:].split(" "):
        key, sep, value = token.partition("=")
        if not sep or not key or not value:
            raise ValueError("line %d: bad field %r" % (pos + 1, token[:40]))
        if key in out:
            raise ValueError("line %d: field %s twice" % (pos + 1, key))
        out[key] = value
    if set(out) != set(KEYS[prefix]):
        raise ValueError("line %d: fields %s, expected %s" % (
            pos + 1, ",".join(out), ",".join(KEYS[prefix])))
    return out


def parse(text):
    """Parse a capture strictly. Raise ValueError on any deviation."""
    lines = text.replace("\r\n", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    header = fields(lines, 0, "BENCH flange 2")
    pos, cases = 1, {}
    for name in NAMES:
        c = CASES[name]
        info = fields(lines, pos, "CASE")
        if info.get("name") != name:
            raise ValueError("line %d: expected case %s, got %s"
                             % (pos + 1, name, info.get("name")))
        pos += 1
        data = []
        for _ in range(c["blocks"] * BLOCK // 16):
            values = take(lines, pos, "D").split(" ")[1:]
            if len(values) != 16 or not all(
                    SAMPLE.fullmatch(v) and -32768 <= int(v) <= 32767
                    for v in values):
                raise ValueError("line %d: not 16 samples" % (pos + 1))
            data.extend(int(v) for v in values)
            pos += 1
        end = fields(lines, pos, "ENDCASE")
        if end["name"] != name or end["samples"] != str(len(data)):
            raise ValueError("line %d: ENDCASE does not match case %s"
                             % (pos + 1, name))
        pos += 1
        cases[name] = {"info": info, "end": end, "data": data}
    foot = take(lines, pos, "END")
    if foot != "END cases=%d tx_dropped=0" % len(NAMES):
        raise ValueError("bad footer: %r" % foot)
    if pos + 1 != len(lines):
        raise ValueError("extra lines after END")
    return header, cases


def judge(text, variant, sha, say, allow_hostsim=False):
    """Return (passed, header, cases) for one capture."""
    header, cases = parse(text)
    ok_all = True
    expected = {"variant": variant, "sha": sha, "block": str(BLOCK),
                "fs": "44100.0", "audio_irq": "0",
                "sinsum": "%08x" % sine_sum()}
    for key, val in expected.items():
        if header.get(key) != val:
            say("header %s=%s, expected %s" % (key, header.get(key), val))
            ok_all = False
    accepted = ("teensy41", "hostsim") if allow_hostsim else ("teensy41",)
    if header.get("hw") not in accepted:
        say("header hw=%s, expected %s" % (header.get("hw"),
                                          " or ".join(accepted)))
        ok_all = False
    say("\n%s capture: source=%s sha=%s" % (variant, header.get("hw"),
                                            header.get("sha")))
    say("%-17s %-4s %15s %9s %8s %9s %9s %13s %5s %6s" % (
        "case", "", "meas:|out|>8192", "vs:!=base", "vs:!=pr", "vs:rms_id",
        "model:oob", "model:wrapped", "begin", "voices"))
    for name in NAMES:
        c, got = CASES[name], cases[name]
        info, end, data = got["info"], got["end"], got["data"]
        problems = []
        try:
            same = (info["api"] == c["api"]
                    and [int(info[k]) for k in ("dlen", "offset", "depth",
                                                "blocks", "canary")]
                    == [c[k] for k in ("dlen", "offset", "depth", "blocks",
                                       "canary")]
                    and abs(float(info["rate"]) - c["rate"]) < 5e-5)
        except (KeyError, ValueError):
            same = False
        if not same:
            problems.append("parameters differ")
        want = [str(v) for v in setup(variant, name)[2:]]
        if [info.get("begin"), info.get("voices")] != want:
            problems.append("begin/voices expected %s/%s" % tuple(want))
        want_end = {"name": name, "samples": str(c["blocks"] * BLOCK),
                    "updates": str(c["blocks"]), "canary_ok": "1", "lost": "0"}
        for key, val in want_end.items():
            if end.get(key) != val:
                problems.append("ENDCASE %s=%s, expected %s"
                                % (key, end.get(key), val))
        base, base_stats = model("base", name)
        pr, pr_stats = model("pr", name)
        n_own, where = diff(data, base if variant == "base" else pr)
        if n_own:
            problems.append("%d samples off the %s model, first at %d"
                            % (n_own, variant, where[0]))
        stats = base_stats if variant == "base" else pr_stats
        say("%-17s %-4s %15d %9d %8d %9.1f %9d %13d %5s %6s %s" % (
            name, "FAIL" if problems else "PASS", sentinel_hits(data),
            diff(data, base)[0], diff(data, pr)[0], rms_ideal(data, name)[0],
            stats["oob_reads"], stats["taps_wrapped"], info.get("begin"),
            info.get("voices"), "; ".join(problems)))
        ok_all = ok_all and not problems
    return ok_all, header, cases


def compare(captures, shas=SHAS, say=print, allow_hostsim=False):
    """captures maps "base"/"pr" to capture text. Return True if all pass."""
    runs, ok = {}, True
    for variant in ("base", "pr"):
        if variant not in captures:
            continue
        try:
            passed, header, cases = judge(captures[variant], variant,
                                          shas[variant], say, allow_hostsim)
        except ValueError as err:
            say("%s capture: FAIL %s" % (variant, err))
            ok = False
            continue
        runs[variant] = (header, cases)
        ok = ok and passed
    if ok and set(runs) == {"base", "pr"}:
        if runs["base"][0]["hw"] != runs["pr"][0]["hw"]:
            say("FAIL the two captures come from different sources")
            return False
        say("\nbefore/after, source=%s" % runs["pr"][0]["hw"])
        say("%-17s %9s %19s %17s %9s %s" % (
            "case", "meas:diff", "meas:|out|>8192 b/pr", "vs:rms_ideal b/pr",
            "out_rng%", "model:base interp error (smp)"))
        for name in NAMES:
            b, p = runs["base"][1][name]["data"], runs["pr"][1][name]["data"]
            db, dp = setup("base", name)[1], setup("pr", name)[1]
            if db == dp:
                err = "%.3f" % model("base", name)[1]["interp_err"]
            else:
                err = "n/a, PR depth %d -> %d" % (db, dp)
            (rb, gone), (rp, _) = rms_ideal(b, name), rms_ideal(p, name)
            say("%-17s %9d %11d/%-7d %8.1f/%-8.1f %8.1f %s" % (
                name, diff(b, p)[0], sentinel_hits(b), sentinel_hits(p),
                rb, rp, gone, err))
    return ok


def synth(variant, hw="teensy41"):
    """Build the capture a board would send if it behaved like the model."""
    out = ["BENCH flange 2 variant=%s sha=%s hw=%s block=128 fs=44100.0 "
           "audio_irq=0 sinsum=%08x" % (variant, SHAS[variant], hw,
                                        sine_sum())]
    for name in NAMES:
        c = CASES[name]
        begin, voices = setup(variant, name)[2:]
        out.append("CASE name=%s api=%s dlen=%d offset=%d depth=%d rate=%.4f "
                   "blocks=%d canary=%d begin=%d voices=%d" % (
                       name, c["api"], c["dlen"], c["offset"], c["depth"],
                       c["rate"], c["blocks"], c["canary"], begin, voices))
        data = model(variant, name)[0]
        out += ["D " + " ".join(map(str, data[i:i + 16]))
                for i in range(0, len(data), 16)]
        out.append("ENDCASE name=%s samples=%d updates=%d canary_ok=1 lost=0"
                   % (name, len(data), c["blocks"]))
    out.append("END cases=%d tx_dropped=0" % len(NAMES))
    return "\n".join(out) + "\n"


def self_test():
    failures = []

    def check(label, cond):
        print(("ok   " if cond else "FAIL ") + label)
        if not cond:
            failures.append(label)

    def accepted(**captures):
        return compare(captures, say=lambda *a: None)

    x = noise(4096)
    echo = [half(x[n] + (x[n - 100] if n >= 100 else 0)) for n in range(4096)]
    check("sine peaks", (sin_q15(0), sin_q15(8192), sin_q15(24576))
          == (0, 32766, -32768))
    check("static case equals plain echo, both models",
          model("pr", "static")[0] == echo == model("base", "static")[0])
    check("depth 0: pr equals plain echo, base does not",
          model("pr", "depth0")[0] == echo != model("base", "depth0")[0])
    check("ideal model agrees with pr at depth 0",
          rms_ideal(model("pr", "depth0")[0], "depth0")[0] < 1.0)
    check("ideal model: pr closer than base on inbounds",
          rms_ideal(model("pr", "inbounds")[0], "inbounds")[0]
          < rms_ideal(model("base", "inbounds")[0], "inbounds")[0] / 10)
    for name in ("oob_begin", "oob_begin_neg", "oob_voices",
                 "oob_voices_neg"):
        check(name + ": base output proves a sentinel read, pr does not",
              sentinel_hits(model("base", name)[0]) > 0
              and sentinel_hits(model("pr", name)[0]) == 0)

    good = {v: synth(v) for v in ("base", "pr")}
    check("known good pair passes", accepted(**good))

    def bad(label, pr=None, base=None, **kw):
        caps = dict(good)
        if pr is not None:
            caps["pr"] = pr
        if base is not None:
            caps["base"] = base
        check("known bad rejected: " + label, not accepted(**caps))

    lines = good["pr"].rstrip("\n").split("\n")
    text = lambda ls: "\n".join(ls) + "\n"
    rows = [i for i, l in enumerate(lines) if l.startswith("D ")]
    starts = [i for i, l in enumerate(lines) if l.startswith("CASE ")]
    ends = [i for i, l in enumerate(lines) if l.startswith("ENDCASE ")]

    swapped = list(lines)
    swapped[rows[300]], swapped[rows[301]] = lines[rows[301]], lines[rows[300]]
    bad("two D lines swapped", pr=text(swapped))
    bad("one D line lost", pr=text(lines[:rows[5]] + lines[rows[5] + 1:]))
    values = lines[rows[0]].split()
    values[3] = str(int(values[3]) + 1)
    bad("one sample off by 1",
        pr=text(lines[:rows[0]] + [" ".join(values)] + lines[rows[0] + 1:]))
    bad("base data labelled pr",
        pr=good["base"].replace("variant=base", "variant=pr")
        .replace(SHAS["base"], SHAS["pr"]))
    bad("pr capture labelled base",
        pr=good["pr"].replace("variant=pr", "variant=base"))
    bad("two base captures", pr=good["base"])
    bad("two pr captures", base=good["pr"])
    bad("wrong SHA", pr=good["pr"].replace(SHAS["pr"], "0" * 40))
    bad("update counter 33",
        pr=good["pr"].replace("updates=32", "updates=33", 1))
    bad("wrong footer sample count",
        pr=good["pr"].replace("samples=4096", "samples=4095", 1))
    bad("wrong ENDCASE name",
        pr=good["pr"].replace("ENDCASE name=static", "ENDCASE name=depth0"))
    bad("duplicated case", pr=text(lines[:ends[0] + 1]
                                   + lines[starts[0]:ends[0] + 1]
                                   + lines[ends[0] + 1:]))
    bad("two cases reordered", pr=text(
        lines[:starts[0]] + lines[starts[1]:ends[1] + 1]
        + lines[starts[0]:ends[0] + 1] + lines[ends[1] + 1:]))
    bad("missing END", pr=text(lines[:-1]))
    bad("extra line after END", pr=good["pr"] + "D 0\n")
    bad("output dropped by the board",
        pr=good["pr"].replace("tx_dropped=0", "tx_dropped=1"))
    bad("audio interrupt still enabled",
        pr=good["pr"].replace("audio_irq=0", "audio_irq=1"))
    pr = good["pr"]
    bad("duplicated field", pr=pr.replace("updates=32", "updates=33 updates=32",
                                          1))
    bad("duplicated header field",
        pr=pr.replace("hw=teensy41", "hw=hostsim hw=teensy41"))
    bad("missing field", pr=pr.replace(" lost=0", "", 1))
    bad("extra field", pr=pr.replace("lost=0", "lost=0 extra=1", 1))
    bad("stray token", pr=pr.replace("lost=0", "lost=0 junk", 1))
    bad("unknown hw", pr=pr.replace("hw=teensy41", "hw=teensy40"))
    sim = {v: synth(v, "hostsim") for v in ("base", "pr")}
    check("known bad rejected: simulated pair without --allow-hostsim",
          not accepted(**sim))
    check("known good simulated pair passes with --allow-hostsim",
          compare(sim, say=lambda *a: None, allow_hostsim=True))
    check("known bad rejected: one simulated and one board capture",
          not compare({"base": sim["base"], "pr": pr}, say=lambda *a: None,
                      allow_hostsim=True))
    print("self-test:", "FAILED" if failures else "passed")
    return not failures


def main(argv):
    if argv == ["--self-test"]:
        return 0 if self_test() else 1
    allow_hostsim = "--allow-hostsim" in argv
    argv = [a for a in argv if a != "--allow-hostsim"]
    opts = {}
    if len(argv) % 2 == 0:
        opts = dict(zip(argv[::2], argv[1::2]))
    allowed = {"--base", "--pr", "--base-sha", "--pr-sha"}
    if (len(opts) * 2 != len(argv) or not set(opts) <= allowed
            or not {"--base", "--pr"} & set(opts)):
        print(__doc__)
        return 2
    captures = {}
    for variant in ("base", "pr"):
        if "--" + variant in opts:
            with open(opts["--" + variant], encoding="ascii",
                      errors="replace") as fh:
                captures[variant] = fh.read()
    shas = {v: opts.get("--%s-sha" % v, SHAS[v]) for v in SHAS}
    ok = compare(captures, shas, allow_hostsim=allow_hostsim)
    print("overall:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
