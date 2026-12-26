#!/usr/bin/env python3
"""Compare serial captures of the PR 1676 bench (libraries: base and PR).

usage: python3 -I analyze.py BASE_CAPTURE PR_CAPTURE
       python3 -I analyze.py --set BASE_CAPTURE... --pr PR_CAPTURE...
       python3 -I analyze.py --self-test

A capture must hold the START line and, last, one complete report block of the
same session. It is rejected if it is malformed or if a case did not reach its
starting state or did not bring the reference clock back. What the chip did
after the call under test is then compared with what the library code and
RM0360 predict.

A case is INCONCLUSIVE when it does not test what it is meant to: PENDING
without a switch still pending just before the call, a condition met between a
TIMEOUT and the next snapshot, a partial frequency measurement. What can still
be judged in such a case is, and a contradiction is a difference.

--set takes the same number of captures of each variant, from distinct resets,
and counts the outcomes per case. All captures must carry the same SRC_SHA,
DBGMCU_IDCODE and CLOCK. A pair gives MHz only if both used the HSE bypass
reference, else a ratio to the reference; --set always gives ratios.

Exit status: 0 the six cases judged and as predicted, 3 an observation away
from its prediction (or CLOCK or DBGMCU_IDCODE lines which differ), 4 nothing
away from the predictions but at least one case INCONCLUSIVE, 1 capture
rejected or self-test failure, 2 usage.
"""
import contextlib
import hashlib
import io
import os
import re
import statistics
import sys
import tempfile
import zlib

CASES = ("NEVER_STARTED", "FREE", "OFF_TWICE", "RECONFIG", "SYSCLK",
         "PENDING")
LIBS = (("base", "base"), ("pr", "PR"))
SHA = {
    "base": "a3977e14519e4cff8d1feb96445655465797908b",
    "pr": "8d55548153df66a0993b7402e007f757483ac5d0",
}
REF_HZ = 8000000
PLL_HZ_MUL6 = 24000000
WAIT_MS = 10
# 1000 captures of 8 edges of the reference / 32.
FREQ_PERIODS = 8000
FREQ_UNIT_HZ = REF_HZ // 32
# The PLL runs from HSI/2; the HSE reference does not cancel the HSI error.
FREQ_TOLERANCE = 0.03
U32 = 2 ** 32 - 1
# RCC_CR and RCC_CFGR fields (RM0360 7.4.1, 7.4.2).
CR_PLLON = 1 << 24
CR_PLLRDY = 1 << 25
SW_HSI, SW_HSE, SW_PLL = 0, 1, 2
PLLSRC_MASK = 3 << 15
MUL6, MUL12 = 0x4, 0xA
FLASH_OBR_WDG_SW = 1 << 8
# DBGMCU_IDCODE fields (libopencm3 stm32/dbgmcu.h:37-38).
IDCODE_DEV_ID_MASK = 0x00000FFF
IDCODE_REV_ID_MASK = 0xFFFF0000
EXIT_OK, EXIT_REJECTED, EXIT_USAGE, EXIT_DIFF, EXIT_INCONCLUSIVE = range(5)

NUMBERS = ("SETUP_OK", "EARLY_LOCK", "HCLK_HZ", "CR0", "CFGR0", "CR1", "CFGR1", "CR2",
           "CFGR2", "CALL_TICKS", "WAIT_TICKS", "TIMEOUT", "CFGR_SET",
           "RELOCK_OK", "ON_PLL", "FREQ_TICKS", "FREQ_PERIODS", "CR_END",
           "CFGR_END", "CLEAN")


class CaptureError(Exception):
    pass


def source_sha():
    """Truncated sha256 of the bench source, as the Makefile computes it."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        os.pardir, "bench", "main.c")
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()[:16]


def pll(cr):
    """Return (PLLON, PLLRDY)."""
    return int(bool(cr & CR_PLLON)), int(bool(cr & CR_PLLRDY))


def sw(cfgr):
    return cfgr & 3


def sws(cfgr):
    return (cfgr >> 2) & 3


def pllmul(cfgr):
    return (cfgr >> 18) & 0xF


def pllsrc(cfgr):
    return (cfgr & PLLSRC_MASK) >> 15


def timeout_ticks(hclk_hz):
    """The deadline of the firmware; a timeout is strictly later."""
    return hclk_hz // 1000 * WAIT_MS


def number(mapping, key, where="", lo=0, hi=U32):
    """Return an unsigned decimal field within [lo, hi]."""
    where = "field %s%s" % (key, where)
    if key not in mapping:
        raise CaptureError(where + ": missing")
    text = mapping[key]
    if not re.fullmatch("[0-9]{1,10}", text):
        raise CaptureError(where + ": not an unsigned number: %r" % text)
    value = int(text)
    if not lo <= value <= hi:
        raise CaptureError(where + ": %d is out of range %d..%d"
                           % (value, lo, hi))
    return value


def add_unique(mapping, key, value):
    if key in mapping:
        raise CaptureError("duplicate field " + key)
    mapping[key] = value


def fields(line):
    out = {}
    for f in line.split():
        add_unique(out, *f.partition("=")[::2])
    return out


def split_capture(text):
    """Return (session, block lines) of the last sequence.

    Only the last block counts: a truncated or corrupted one is an error, never
    a reason to fall back to an earlier block.
    """
    lines = text.replace("\r", "").split("\n")
    starts = [i for i, s in enumerate(lines)
              if s.startswith("START=PLL1676 ")]
    # The firmware sends ERROR= instead of START, so look for it first.
    if starts:
        lines = lines[starts[-1]:]
    errors = [s for s in lines if s.startswith("ERROR=")]
    if errors:
        raise CaptureError("firmware reported " + errors[0])
    if not starts:
        raise CaptureError("no START line")
    begins = [i for i, s in enumerate(lines) if s == "BEGIN=PLL1676"]
    if not begins:
        raise CaptureError("no report block after START")
    try:
        end = lines.index("END=OK", begins[-1])
    except ValueError:
        raise CaptureError("last report block is truncated")
    if any(lines[end + 1:]):
        raise CaptureError("last report block is truncated: data follows "
                           "the last END=OK")
    block = lines[begins[-1]:end]
    body = "".join(s + "\n" for s in block[:-1]).encode("latin-1")
    if block[-1] != "CRC=%d" % zlib.crc32(body):
        raise CaptureError("CRC mismatch in the last report block")
    return fields(lines[0]).get("SESSION"), block[1:-1]


def wait_met(name, r):
    """Is the condition the firmware waited for true in the last snapshot?"""
    if name == "PENDING":
        return sws(r["CFGR2"]) == SW_PLL
    return not pll(r["CR2"])[1]


def late_transition(name, r):
    return bool(r["TIMEOUT"]) and wait_met(name, r)


def partial_freq(r):
    return bool(r["ON_PLL"]) and (r["FREQ_PERIODS"] != FREQ_PERIODS
                                  or not r["FREQ_TICKS"])


def check_setup(name, r, ref):
    """The starting state and the way back, identical for both libraries."""
    def need(ok, what):
        if not ok:
            raise CaptureError("case %s: %s" % (name, what))

    cr0, cfgr0 = r["CR0"], r["CFGR0"]
    need(r["SETUP_OK"] == 1, "SETUP_OK is 0")
    need(r["HCLK_HZ"] == (PLL_HZ_MUL6 if name == "SYSCLK" else REF_HZ),
         "unexpected HCLK_HZ")
    need(not cfgr0 & PLLSRC_MASK, "PLL source is not HSI/2")
    if name == "SYSCLK":
        need((sw(cfgr0), sws(cfgr0)) == (SW_PLL, SW_PLL),
             "PLL is not the system clock before the call")
    elif name == "PENDING":
        # A PLL which locked early makes the case inconclusive, not the
        # capture invalid: see inconclusive().
        need(sw(cfgr0) == SW_PLL and sws(cfgr0) in (ref, SW_PLL),
             "PLL not selected before the call")
        need(sws(cfgr0) != SW_PLL or pll(cr0)[1] == 1,
             "switched to a PLL which is not ready")
    else:
        need((sw(cfgr0), sws(cfgr0)) == (ref, ref),
             "not on the reference clock before the call")
    if name == "NEVER_STARTED":
        need(pll(cr0) == (0, 0) and pllmul(cfgr0) == 0,
             "PLL not in its reset state")
    else:
        need(pllmul(cfgr0) == MUL6, "PLLMUL is not x6 before the call")
    if name in ("FREE", "RECONFIG", "SYSCLK"):
        need(pll(cr0) == (1, 1), "PLL not running before the call")

    need(r["EARLY_LOCK"] == (pll(cr0)[1] if name == "PENDING" else 0),
         "EARLY_LOCK contradicts CR0")

    # Internal consistency of the wait and of the measurement.
    # A TIMEOUT followed by a met condition is a late transition: see
    # late_transition(). The reverse cannot happen.
    need(r["TIMEOUT"] or wait_met(name, r),
         "no TIMEOUT contradicts the last snapshot")
    need(r["CALL_TICKS"] <= r["WAIT_TICKS"], "WAIT_TICKS before the return")
    need(not r["TIMEOUT"] or r["WAIT_TICKS"] > timeout_ticks(r["HCLK_HZ"]),
         "TIMEOUT before the deadline")
    if r["ON_PLL"]:
        # Fewer periods is a partial measurement: see partial_freq().
        need(r["FREQ_PERIODS"] <= FREQ_PERIODS
             and (r["FREQ_PERIODS"] or not r["FREQ_TICKS"]),
             "impossible frequency measurement")
    else:
        need(r["FREQ_PERIODS"] == 0 and r["FREQ_TICKS"] == 0,
             "frequency measured without the PLL")
    if name in ("RECONFIG", "SYSCLK", "PENDING"):
        if name != "RECONFIG":
            need(r["RELOCK_OK"] == 0 and r["CFGR_SET"] == 0,
                 "RECONFIG fields set")
    else:
        need(r["ON_PLL"] == 0 and r["RELOCK_OK"] == 0 and r["CFGR_SET"] == 0,
             "fields of another case set")

    need(r["CLEAN"] == 0, "cleanup status is %d" % r["CLEAN"])
    need(pll(r["CR_END"]) == (0, 0), "PLL not stopped by the cleanup")
    need((sw(r["CFGR_END"]), sws(r["CFGR_END"])) == (ref, ref),
         "not back on the reference clock")


def freq_hz(r):
    if not r["FREQ_PERIODS"]:
        return 0.0
    return r["FREQ_TICKS"] * FREQ_UNIT_HZ / r["FREQ_PERIODS"]


def inconclusive(name, r, ref):
    """Why the case does not test what it is meant to, or None."""
    why = []
    if name == "PENDING":
        # Only the samples before the call say if a switch was pending.
        if r["EARLY_LOCK"]:
            why.append("PLL locked before the call")
        if pll(r["CR0"]) != (1, 0):
            why.append("PLLON/RDY before is %d/%d" % pll(r["CR0"]))
        if sws(r["CFGR0"]) != ref:
            why.append("SWS before is %d" % sws(r["CFGR0"]))
    if late_transition(name, r):
        why.append("condition met between the TIMEOUT and the next snapshot")
    if partial_freq(r):
        why.append("partial frequency measurement, %d of %d periods"
                   % (r["FREQ_PERIODS"], FREQ_PERIODS))
    return ", ".join(why) or None


def late_lock(r):
    """Note that the pending state is not shown to last until the return."""
    if pll(r["CR1"])[1] or sws(r["CFGR1"]) == SW_PLL:
        return ("PLL seen locked in the samples taken after the call: the "
                "pending state at the register write is not shown")
    return None


def predictions(variant, name, r, ref):
    # The library of the base does nothing; the one of the PR clears PLLON,
    # which the hardware refuses if the PLL is or is about to be SYSCLK.
    held = name in ("SYSCLK", "PENDING")
    stops = variant == "pr" and not held
    out = []
    if name == "OFF_TWICE":
        out.append(("PLLON/RDY before", (0, 0) if variant == "pr" else (1, 1),
                    pll(r["CR0"])))
    if name == "NEVER_STARTED" or stops:
        after = (0, 0)
    else:
        after = (1, 1)
    out.append(("PLLON on return", after[0], pll(r["CR1"])[0]))
    # PLLRDY on return, where it is stable: not while a running PLL stops
    # (never started and OFF_TWICE are already stopped), nor while a requested
    # one still locks.
    stopping = stops and name in ("FREE", "RECONFIG")
    locking = name == "PENDING" and not pll(r["CR0"])[1]
    if not stopping and not locking:
        out.append(("PLLRDY on return", after[1], pll(r["CR1"])[1]))
    out.append(("PLLON/RDY after the wait", after, pll(r["CR2"])))
    if not late_transition(name, r):
        want = 0 if name == "PENDING" else after[1]
        out.append(("wait timed out", want, r["TIMEOUT"]))
    if held:
        out.append(("SWS after the wait is PLL", True,
                    sws(r["CFGR2"]) == SW_PLL))
    # Clock switch, PLL source and factor at every later snapshot.
    mul = 0 if name == "NEVER_STARTED" else MUL6
    final = MUL12 if name == "RECONFIG" and variant == "pr" else mul
    switch = {"CFGR1": (ref, ref), "CFGR2": (ref, ref), "CFGR_END": None}
    if name == "SYSCLK":
        switch.update(CFGR1=(SW_PLL, SW_PLL), CFGR2=(SW_PLL, SW_PLL))
    elif name == "PENDING":
        # The PLL may lock, and SYSCLK switch, before the return.
        switched = SW_PLL in (sws(r["CFGR0"]), sws(r["CFGR1"]))
        on_return = SW_PLL if switched else ref
        switch.update(CFGR1=(SW_PLL, on_return), CFGR2=(SW_PLL, SW_PLL))
    factor = {"CFGR1": mul, "CFGR2": mul, "CFGR_END": final}
    if name == "RECONFIG":
        switch["CFGR_SET"] = (ref, ref)
        factor["CFGR_SET"] = final
    for key in factor:
        # SW/SWS of CFGR_END is part of check_setup().
        if switch[key]:
            out.append((key + " SW/SWS", switch[key],
                        (sw(r[key]), sws(r[key]))))
        out.append((key + " PLL source", 0, pllsrc(r[key])))
        if key != "CFGR_SET":
            out.append((key + " PLLMUL", factor[key], pllmul(r[key])))
    mhz = None
    if name == "RECONFIG":
        mul = MUL12 if variant == "pr" else MUL6
        out.append(("PLLMUL after asking x12", mul, pllmul(r["CFGR_SET"])))
        out.append(("PLL ready again", 1, r["RELOCK_OK"]))
        mhz = 48 if variant == "pr" else 24
    elif held:
        mhz = 24
    if mhz:
        want = mhz * 1000000 / REF_HZ
        out.append(("on the PLL", 1, r["ON_PLL"]))
        if not partial_freq(r):
            out.append(("SYSCLK/REF within 3%% of %g" % want, True,
                        abs(freq_hz(r) / REF_HZ / want - 1)
                        <= FREQ_TOLERANCE))
    return out


def parse(text, variant):
    """Validate one capture. Raises CaptureError, whatever is malformed."""
    try:
        return _parse(text, variant)
    except CaptureError:
        raise
    except Exception as err:
        raise CaptureError("malformed capture: %s: %s"
                           % (type(err).__name__, err))


def _parse(text, variant):
    session, block = split_capture(text)
    keys, lines = {}, []
    for line in block:
        if line.startswith("CASE="):
            lines.append(fields(line))
        else:
            key, _, value = line.partition("=")
            add_unique(keys, key, value)
    try:
        if keys["VARIANT"] != variant:
            raise CaptureError("variant is %r, expected %r"
                               % (keys["VARIANT"], variant))
        if keys["LIB_SHA"] != SHA[variant]:
            raise CaptureError("unexpected library SHA " + keys["LIB_SHA"])
        if keys["SRC_SHA"] != source_sha():
            raise CaptureError("bench source hash %s is not main.c (%s)"
                               % (keys["SRC_SHA"], source_sha()))
        if keys["SESSION"] != session:
            raise CaptureError("session of the block differs from START")
        number(keys, "SESSION")
        idcode = number(keys, "DBGMCU_IDCODE")
        if number(keys, "REF_HZ") != REF_HZ:
            raise CaptureError("unexpected REF_HZ")
        if not number(keys, "FLASH_OBR") & FLASH_OBR_WDG_SW:
            raise CaptureError("field FLASH_OBR: hardware watchdog selected")
        if keys["CLOCK"] not in ("HSE_BYPASS", "HSI"):
            raise CaptureError("unknown CLOCK")
        ref = SW_HSE if keys["CLOCK"] == "HSE_BYPASS" else SW_HSI
        if number(keys, "CASES") != len(CASES) or len(lines) != len(CASES):
            raise CaptureError("expected %d cases, got %d"
                               % (len(CASES), len(lines)))
        cases = {}
        for i, (line, name) in enumerate(zip(lines, CASES)):
            where = ", case %s" % name
            if (number(line, "CASE", where), line["NAME"]) != (i, name):
                raise CaptureError("case %d out of order" % i)
            r = {k: number(line, k, where) for k in NUMBERS}
            check_setup(name, r, ref)
            cases[name] = r
    except KeyError as err:
        raise CaptureError("missing key %s" % err)
    diffs, unknown, notes = [], {}, {}
    for name in CASES:
        why = inconclusive(name, cases[name], ref)
        if why:
            unknown[name] = why
        if name == "PENDING" and not why and late_lock(cases[name]):
            notes[name] = late_lock(cases[name])
        diffs += ["%s: %s: predicted %s, observed %s" % (name, what, want, got)
                  for what, want, got in predictions(variant, name,
                                                     cases[name], ref)
                  if want != got]
    return {"clock": keys["CLOCK"], "session": session, "cases": cases,
            "idcode": idcode, "diffs": diffs, "inconclusive": unknown,
            "notes": notes}


def row(name, lib, r, mhz_valid):
    def state(cr):
        return "%d/%d" % pll(cr)

    scale = 1e6 / r["HCLK_HZ"]
    if name == "PENDING":
        # HCLK may change at any time here: raw SysTick ticks only.
        call = "%dt" % r["CALL_TICKS"]
        wait = "timeout" if r["TIMEOUT"] else "%dt" % r["WAIT_TICKS"]
    else:
        call = "%.1f" % (r["CALL_TICKS"] * scale)
        if r["TIMEOUT"]:
            wait = ">%d000" % WAIT_MS
        else:
            wait = "%.1f" % (r["WAIT_TICKS"] * scale)
    mul = "x%d" % min(pllmul(r["CFGR_SET"]) + 2, 16) if r["CFGR_SET"] else "-"
    if not r["ON_PLL"]:
        freq = "-"
    elif partial_freq(r):
        freq = "partial"
    elif mhz_valid:
        freq = "%.2f" % (freq_hz(r) / 1e6)
    else:
        freq = "x%.3f" % (freq_hz(r) / REF_HZ)
    return "%-13s %-4s %6s %7s %6s %3d %7s %8s %6s %7s" % (
        name, lib, state(r["CR0"]), state(r["CR1"]), state(r["CR2"]),
        sws(r["CFGR2"]), call, wait, mul, freq)


def analyze(base_text, pr_text):
    """Return (report, exit status) for one capture of each variant."""
    data = {"base": parse(base_text, "base"), "pr": parse(pr_text, "pr")}
    mhz_valid = all(d["clock"] == "HSE_BYPASS" for d in data.values())
    out = ["rcc_osc_off(RCC_PLL); PLL columns are PLLON/PLLRDY, SWS 0=HSI "
           "1=HSE 2=PLL, t = raw SysTick ticks", ""]
    for key, name in LIBS:
        idcode = data[key]["idcode"]
        out.append("%-4s session=%s CLOCK=%s DEV_ID=0x%03x REV_ID=0x%04x"
                   % (name, data[key]["session"], data[key]["clock"],
                      idcode & IDCODE_DEV_ID_MASK,
                      (idcode & IDCODE_REV_ID_MASK) >> 16))
    if not mhz_valid:
        out.append("ratio only: CLOCK is not HSE_BYPASS in both captures, the "
                   "last column is SYSCLK over the reference")
    out.append("")
    out.append("case          lib  before  return  after SWS call_us "
               "rdy_0_us askmul "
               + ("SYSCLK_MHz" if mhz_valid else "SYSCLK/ref"))
    for case in CASES:
        for key, name in LIBS:
            out.append(row(case, name, data[key]["cases"][case], mhz_valid))
    out.append("")
    diffs, unknown, info = [], [], []
    if data["base"]["idcode"] != data["pr"]["idcode"]:
        diffs.append("DBGMCU_IDCODE differs: base 0x%08x, PR 0x%08x"
                     % (data["base"]["idcode"], data["pr"]["idcode"]))
    if data["base"]["clock"] != data["pr"]["clock"]:
        diffs.append("CLOCK differs: base %s, PR %s"
                     % (data["base"]["clock"], data["pr"]["clock"]))
    for key, name in LIBS:
        diffs += ["%s %s" % (name, d) for d in data[key]["diffs"]]
        unknown += ["%s %s: %s" % (name, case, why)
                    for case, why in data[key]["inconclusive"].items()]
        info += ["%s %s: %s" % (name, case, note)
                 for case, note in data[key]["notes"].items()]
        if not data[key]["idcode"]:
            info.append("%s DBGMCU_IDCODE reads 0: device not identified"
                        % name)
    out += ["INFO " + i for i in info]
    out += ["INCONCLUSIVE " + u for u in unknown]
    if diffs:
        out += ["DIFF " + d for d in diffs]
        out.append("FAIL: %d observation(s) away from the prediction"
                   % len(diffs))
    elif unknown:
        out.append("All conclusive observations match the predictions; "
                   "%d case(s) INCONCLUSIVE" % len(unknown))
    else:
        out.append("All observations match the predictions")
    return "\n".join(out), exit_status(diffs, unknown)


def exit_status(diffs, unknown):
    if diffs:
        return EXIT_DIFF
    return EXIT_INCONCLUSIVE if unknown else EXIT_OK


def spread(values):
    """min/median/max (count), or - without a value."""
    if not values:
        return "-"
    return "%.3f/%.3f/%.3f(%d)" % (min(values), statistics.median(values),
                                   max(values), len(values))


def aggregate(captures):
    """Return (report, exit status) for several resets of each variant.

    captures: {"base": [(label, text), ...], "pr": [...]}. Raises
    CaptureError, naming the capture, if one of them is rejected.
    """
    data = {}
    for key, _ in LIBS:
        data[key], sessions = [], {}
        for label, text in captures[key]:
            try:
                d = parse(text, key)
            except CaptureError as err:
                raise CaptureError("%s: %s" % (label, err))
            if d["session"] in sessions:
                raise CaptureError("%s: same session as %s, not another reset"
                                   % (label, sessions[d["session"]]))
            sessions[d["session"]] = label
            data[key].append((label, d))
    # parse() has checked SRC_SHA against main.c, hence equal everywhere.
    everything = [item for key, _ in LIBS for item in data[key]]
    diffs, unknown, info = [], [], []
    for what, field, form in (("CLOCK", "clock", "%s"),
                              ("DBGMCU_IDCODE", "idcode", "0x%08x")):
        seen = sorted(set(d[field] for _, d in everything))
        if len(seen) > 1:
            diffs.append("%s differs between captures: %s"
                         % (what, ", ".join(form % v for v in seen)))
    out = ["rcc_osc_off(RCC_PLL), %d reset(s) per variant, SRC_SHA=%s"
           % (len(data["base"]), source_sha()),
           "PLLRDY fall: us at the nominal HCLK, call and polling included. "
           "Spreads are min/median/max(count).", "",
           "case          lib  ok DIFF INC  rdy_fall_us              "
           "SYSCLK/ref"]
    for case in CASES:
        for key, name in LIBS:
            ok, bad, inc, falls, ratios = 0, 0, 0, [], []
            for _, d in data[key]:
                r = d["cases"][case]
                if any(x.startswith(case + ":") for x in d["diffs"]):
                    bad += 1
                elif case in d["inconclusive"]:
                    inc += 1
                else:
                    ok += 1
                if (case != "PENDING" and pll(r["CR0"])[1]
                        and not r["TIMEOUT"]):
                    falls.append(r["WAIT_TICKS"] * 1e6 / r["HCLK_HZ"])
                if r["ON_PLL"] and not partial_freq(r):
                    ratios.append(freq_hz(r) / REF_HZ)
            out.append("%-13s %-4s %2d %4d %3d  %-24s %s"
                       % (case, name, ok, bad, inc, spread(falls),
                          spread(ratios)))
    for key, name in LIBS:
        for label, d in data[key]:
            where = "%s %s " % (name, label)
            diffs += [where + x for x in d["diffs"]]
            unknown += [where + "%s: %s" % item
                        for item in d["inconclusive"].items()]
            info += [where + "%s: %s" % item for item in d["notes"].items()]
            if not d["idcode"]:
                info.append(where + "DBGMCU_IDCODE reads 0: device not "
                            "identified")
    out.append("")
    out += ["INFO " + i for i in info]
    out += ["INCONCLUSIVE " + u for u in unknown]
    out += ["DIFF " + d for d in diffs]
    if diffs:
        out.append("FAIL: %d observation(s) away from the prediction"
                   % len(diffs))
    elif unknown:
        out.append("All conclusive observations match the predictions; "
                   "%d case(s) INCONCLUSIVE" % len(unknown))
    else:
        out.append("All observations match the predictions")
    return "\n".join(out), exit_status(diffs, unknown)


def fake_case(variant, name, ref=SW_HSE):
    """Registers of an ideal part for one case."""
    on, rdy = CR_PLLON, CR_PLLRDY
    held = name in ("SYSCLK", "PENDING")
    stops = variant == "pr" and not held

    def cfgr(s_w, s_ws, mul=MUL6):
        return s_w | s_ws << 2 | mul << 18

    r = {k: 0 for k in NUMBERS}
    r.update(SETUP_OK=1, HCLK_HZ=REF_HZ, CALL_TICKS=40, WAIT_TICKS=60,
             CFGR0=cfgr(ref, ref), CR0=on | rdy)
    if name == "NEVER_STARTED":
        r.update(CR0=0, CFGR0=cfgr(ref, ref, 0))
    elif name == "OFF_TWICE" and variant == "pr":
        r.update(CR0=0)
    elif name == "SYSCLK":
        r.update(HCLK_HZ=PLL_HZ_MUL6, CFGR0=cfgr(SW_PLL, SW_PLL))
    elif name == "PENDING":
        r.update(CR0=on, CFGR0=cfgr(SW_PLL, ref))
    after = 0 if (stops or name == "NEVER_STARTED") else on | rdy
    r.update(CR1=after, CR2=after, CFGR1=r["CFGR0"], CFGR2=r["CFGR0"])
    if name == "PENDING":
        r.update(CR1=on, CFGR2=cfgr(SW_PLL, SW_PLL))
    elif after:
        r.update(TIMEOUT=1, WAIT_TICKS=timeout_ticks(r["HCLK_HZ"]) + 10)
    mhz = 0
    if name == "RECONFIG":
        mul = MUL12 if variant == "pr" else MUL6
        r.update(CFGR_SET=cfgr(ref, ref, mul), RELOCK_OK=1)
        mhz = 48 if variant == "pr" else 24
    elif held:
        mhz = 24
    if mhz:
        r.update(ON_PLL=1, FREQ_PERIODS=FREQ_PERIODS,
                 FREQ_TICKS=mhz * 1000000 * FREQ_PERIODS // FREQ_UNIT_HZ)
    final = MUL6
    if name == "NEVER_STARTED":
        final = 0
    elif name == "RECONFIG" and variant == "pr":
        final = MUL12
    r.update(CR_END=0, CFGR_END=cfgr(ref, ref, final))
    return r


IDCODE_FAKE = 0x20000448     # any value, the same for base and PR


def fake(variant, session="111", sha=None, ref=SW_HSE, change=None,
         edit=lambda lines: lines, idcode=IDCODE_FAKE):
    """Build a synthetic capture.

    change: {case: {field: value}} applied to the ideal registers.
    edit: changes the report lines before the CRC is computed.
    """
    block = ["BEGIN=PLL1676", "SESSION=" + session,
             "SRC_SHA=" + (sha or source_sha()), "VARIANT=" + variant,
             "LIB_SHA=" + SHA[variant],
             "CLOCK=" + ("HSE_BYPASS" if ref == SW_HSE else "HSI"),
             "REF_HZ=%d" % REF_HZ, "FLASH_OBR=%d" % FLASH_OBR_WDG_SW,
             "DBGMCU_IDCODE=%d" % idcode,
             "CASES=%d" % len(CASES)]
    for i, name in enumerate(CASES):
        r = fake_case(variant, name, ref)
        r.update((change or {}).get(name, {}))
        block.append("CASE=%d NAME=%s " % (i, name)
                     + " ".join("%s=%s" % (k, r[k]) for k in NUMBERS))
    block = edit(block)
    crc = zlib.crc32("".join(s + "\n" for s in block).encode("latin-1"))
    lines = (["noise", "START=PLL1676 SESSION=" + session] + block +
             ["CRC=%d" % crc, "END=OK", ""])
    return "\r\n".join(lines)


def self_test():
    failures = []

    def check(name, ok):
        print("%s %s" % ("ok  " if ok else "FAIL", name))
        if not ok:
            failures.append(name)

    def rejected(name, base, pr, needle):
        try:
            analyze(base, pr)
        except CaptureError as err:
            check("%s rejected (%s)" % (name, err), needle in str(err))
        else:
            check(name + " rejected", False)

    def differs(name, variant, change, needle):
        texts = {"base": good_base, "pr": good_pr}
        texts[variant] = fake(variant, change=change)
        report, code = analyze(texts["base"], texts["pr"])
        check(name + ": reported as DIFF", code == EXIT_DIFF
              and "DIFF " in report and needle in report)
        check(name + ": listed by parse()",
              any(needle in d for d in parse(texts[variant], variant)["diffs"]))

    def unsure(name, variant, change, needle, case="PENDING"):
        texts = {"base": good_base, "pr": good_pr}
        texts[variant] = fake(variant, change={case: change})
        report, code = analyze(texts["base"], texts["pr"])
        data = parse(texts[variant], variant)
        check(name + ": %s INCONCLUSIVE, no DIFF, exit 4" % case,
              code == EXIT_INCONCLUSIVE and "DIFF " not in report
              and "INCONCLUSIVE " in report
              and needle in data["inconclusive"].get(case, "")
              and not data["diffs"])

    def replace(old, new):
        def edit(lines):
            text = "\n".join(lines)
            assert old in text, old
            return text.replace(old, new, 1).split("\n")
        return edit

    good_base, good_pr = fake("base"), fake("pr")
    report, code = analyze(good_base, good_pr)
    check("known good: accepted, as predicted",
          code == EXIT_OK and "DIFF" not in report)
    d = parse(good_pr, "pr")
    check("known good: PR reconfiguration runs at 48 MHz",
          abs(freq_hz(d["cases"]["RECONFIG"]) - 48e6) < 1)
    report, code = analyze(fake("base", ref=SW_HSI), fake("pr", ref=SW_HSI))
    check("known good on the HSI reference: ratio only, no MHz",
          code == EXIT_OK and "ratio only" in report and "MHz" not in report
          and "x6.000" in report and "x3.000" in report)
    check("known good on HSE: MHz shown",
          "SYSCLK_MHz" in analyze(good_base, good_pr)[0])
    report, code = analyze(fake("base", ref=SW_HSI), good_pr)
    check("CLOCK differs between base and PR: DIFF, no MHz",
          code == EXIT_DIFF and "DIFF CLOCK differs" in report and "MHz" not in report)

    # Known bad observations: well formed, but not what was predicted.
    on = CR_PLLON | CR_PLLRDY
    differs("PR leaves a free PLL running", "pr",
            {"FREE": {"CR1": on, "CR2": on, "TIMEOUT": 1,
                      "WAIT_TICKS": 80010}},
            "FREE: PLLON on return")
    differs("base stops a free PLL", "base",
            {"FREE": {"CR1": 0, "CR2": 0, "TIMEOUT": 0}},
            "FREE: PLLON/RDY after the wait")
    differs("PLL stopped while it is SYSCLK", "pr",
            {"SYSCLK": {"CR1": 0, "CR2": 0, "TIMEOUT": 0}},
            "SYSCLK: PLLON on return")
    differs("pending switch never happens", "pr",
            {"PENDING": {"TIMEOUT": 1, "CR2": 0, "WAIT_TICKS": 80010,
                         "CFGR2": fake_case("pr", "PENDING")["CFGR0"],
                         "ON_PLL": 0, "FREQ_TICKS": 0, "FREQ_PERIODS": 0}},
            "PENDING: wait timed out")
    differs("base accepts the new multiplier", "base",
            {"RECONFIG": {"CFGR_SET": fake_case("pr", "RECONFIG")["CFGR_SET"]}},
            "RECONFIG: PLLMUL after asking x12")
    differs("PR still at 24 MHz", "pr",
            {"RECONFIG": {"FREQ_TICKS": 768000}},
            "RECONFIG: SYSCLK/REF within 3% of 6")

    # Clock switch, PLL source and factor, one case per snapshot checked.
    def cfg(s_w, s_ws, mul=MUL6, src=0):
        return s_w | s_ws << 2 | src << 15 | mul << 18

    hse = SW_HSE
    differs("FREE ends the wait on the PLL", "pr",
            {"FREE": {"CFGR2": cfg(hse, SW_PLL)}}, "FREE: CFGR2 SW/SWS")
    differs("OFF_TWICE switched on return", "pr",
            {"OFF_TWICE": {"CFGR1": cfg(SW_PLL, hse)}},
            "OFF_TWICE: CFGR1 SW/SWS")
    differs("RECONFIG multiplier request moves SW", "base",
            {"RECONFIG": {"CFGR_SET": cfg(SW_HSI, hse)}},
            "RECONFIG: CFGR_SET SW/SWS")
    differs("SYSCLK leaves the PLL selected in SWS only", "pr",
            {"SYSCLK": {"CFGR1": cfg(hse, SW_PLL)}}, "SYSCLK: CFGR1 SW/SWS")
    differs("PENDING switch ends with SW changed", "pr",
            {"PENDING": {"CFGR2": cfg(hse, SW_PLL)}}, "PENDING: CFGR2 SW/SWS")
    differs("PLL source changes", "pr",
            {"FREE": {"CFGR1": cfg(hse, hse, src=2)}},
            "FREE: CFGR1 PLL source")
    differs("PLL factor changes during the wait", "pr",
            {"SYSCLK": {"CFGR2": cfg(SW_PLL, SW_PLL, MUL12)}},
            "SYSCLK: CFGR2 PLLMUL")
    differs("PLL factor at the end", "base",
            {"RECONFIG": {"CFGR_END": cfg(hse, hse, MUL12)}},
            "RECONFIG: CFGR_END PLLMUL")

    # PENDING which proves nothing: the other cases are kept.
    switched = cfg(SW_PLL, SW_PLL)
    early = {"CR0": on, "EARLY_LOCK": 1, "CR1": on}
    unsure("PENDING locked before the call", "pr", early, "locked before")
    unsure("PENDING already switched before the call", "pr",
           dict(early, CFGR0=switched, CFGR1=switched), "SWS before")

    # Early lock does not excuse what can still be judged.
    stopped = dict(early, CR1=0, CR2=0, TIMEOUT=1, WAIT_TICKS=80010,
                   ON_PLL=0, FREQ_TICKS=0, FREQ_PERIODS=0,
                   CFGR2=fake_case("pr", "PENDING")["CFGR0"])
    differs("PENDING locked early, PLL cleared, no switch", "pr",
            {"PENDING": stopped}, "PENDING: PLLON on return")
    differs("PENDING locked early, PLL cleared, switch kept", "pr",
            {"PENDING": dict(early, CR1=0)}, "PENDING: PLLON on return")
    differs("PENDING locked early, CFGR_END factor changed", "pr",
            {"PENDING": dict(early, CFGR_END=cfg(hse, hse, MUL12))},
            "PENDING: CFGR_END PLLMUL")
    differs("PENDING locked early, lock lost on return", "base",
            {"PENDING": dict(early, CR1=CR_PLLON)},
            "PENDING: PLLRDY on return")

    # PLLRDY on return.
    differs("NEVER_STARTED ready without PLLON", "pr",
            {"NEVER_STARTED": {"CR1": CR_PLLRDY}},
            "NEVER_STARTED: PLLRDY on return")
    differs("SYSCLK not ready on return", "pr",
            {"SYSCLK": {"CR1": CR_PLLON}}, "SYSCLK: PLLRDY on return")
    differs("OFF_TWICE still ready after the second call", "pr",
            {"OFF_TWICE": {"CR1": CR_PLLRDY}},
            "OFF_TWICE: PLLRDY on return")
    check("PR FREE still ready on return: stop latency, as predicted",
          analyze(good_base, fake("pr", change={
              "FREE": {"CR1": CR_PLLRDY}}))[1] == EXIT_OK)

    # Late transition after a real TIMEOUT.
    late = {"TIMEOUT": 1, "WAIT_TICKS": 80010}
    unsure("PLLRDY falls after the TIMEOUT", "pr", late, "between", "FREE")
    unsure("switch completes after the TIMEOUT", "pr", late, "between")
    differs("SYSCLK PLL stops after the TIMEOUT", "pr",
            {"SYSCLK": {"CR2": CR_PLLON}}, "SYSCLK: PLLON/RDY after the wait")

    # Partial frequency measurement: that case only.
    unsure("partial frequency measurement", "pr",
           {"FREQ_PERIODS": 80, "FREQ_TICKS": 7680}, "partial", "SYSCLK")
    unsure("no frequency capture at all", "base",
           {"FREQ_PERIODS": 0, "FREQ_TICKS": 0}, "partial", "RECONFIG")
    report, code = analyze(good_base, fake("pr", change={
        "SYSCLK": {"FREQ_PERIODS": 80, "FREQ_TICKS": 7680, "CR1": CR_PLLON}}))
    check("partial measurement does not hide a DIFF: exit 3",
          code == EXIT_DIFF and "INCONCLUSIVE PR SYSCLK" in report)
    report, code = analyze(good_base, good_pr)
    pending = [s for s in report.split("\n") if s.startswith("PENDING ")]
    check("PENDING shows raw ticks", len(pending) == 2
          and all("40t" in s and "60t" in s for s in pending))

    # Preconditions held: anything contrary is a DIFF, never INCONCLUSIVE.
    never = {"TIMEOUT": 1, "WAIT_TICKS": 80010, "ON_PLL": 0, "FREQ_TICKS": 0,
             "FREQ_PERIODS": 0,
             "CFGR2": fake_case("pr", "PENDING")["CFGR0"]}

    def pending_diff(name, variant, change, needle):
        differs(name, variant, {"PENDING": change}, needle)
        data = parse(fake(variant, change={"PENDING": change}), variant)
        check(name + ": not INCONCLUSIVE", not data["inconclusive"])

    pending_diff("PENDING PLLON cleared on return", "pr", {"CR1": 0},
                 "PENDING: PLLON on return")
    pending_diff("PENDING switch never happens, PLL on", "base",
                 dict(never, CR2=on), "PENDING: SWS after the wait")
    pending_diff("PENDING PLL stopped, no switch", "pr",
                 dict(never, CR1=0, CR2=0), "PENDING: PLLON on return")
    for name, change in (("locked on return", {"CR1": on}),
                         ("switched on return",
                          {"CR1": on, "CFGR1": switched})):
        report, code = analyze(good_base,
                               fake("pr", change={"PENDING": change}))
        check("PENDING %s: as predicted, with INFO" % name,
              code == EXIT_OK and "INFO PR PENDING: PLL seen locked" in report
              and "INCONCLUSIVE" not in report)

    # DBGMCU_IDCODE.
    report, code = analyze(good_base, fake("pr", idcode=IDCODE_FAKE + 1))
    check("IDCODE differs between base and PR: DIFF",
          code == EXIT_DIFF and "DIFF DBGMCU_IDCODE differs" in report)
    report, code = analyze(fake("base", idcode=0), fake("pr", idcode=0))
    check("IDCODE zero in both: INFO, no DIFF",
          code == EXIT_OK and "INFO base DBGMCU_IDCODE reads 0" in report
          and "INFO PR DBGMCU_IDCODE reads 0" in report)
    report, code = analyze(good_base, fake("pr", idcode=0))
    check("IDCODE zero in one capture: INFO and DIFF",
          code == EXIT_DIFF and "INFO PR DBGMCU_IDCODE reads 0" in report
          and "DIFF DBGMCU_IDCODE differs" in report)
    report, code = analyze(good_base, fake("pr", change={
        "PENDING": early,
        "FREE": {"CR1": on, "CR2": on, "TIMEOUT": 1, "WAIT_TICKS": 80010}}))
    check("inconclusive PENDING does not hide a DIFF in FREE",
          code == EXIT_DIFF and "DIFF PR FREE" in report
          and "INCONCLUSIVE PR" in report)

    # Known bad captures.
    def bad(name, case, change, needle):
        rejected(name, good_base, fake("pr", change={case: change}), needle)

    bad("PLL already on before the first call", "NEVER_STARTED",
        {"CR0": on}, "reset state")
    bad("failed setup", "FREE", {"SETUP_OK": 0}, "SETUP_OK")
    bad("EARLY_LOCK not set on a locked PLL", "PENDING", {"CR0": on},
        "EARLY_LOCK")
    bad("EARLY_LOCK set outside PENDING", "FREE", {"EARLY_LOCK": 1},
        "EARLY_LOCK")
    bad("PENDING without the PLL selected", "PENDING",
        {"CFGR0": fake_case("pr", "FREE")["CFGR0"]}, "not selected")
    bad("switched to a PLL not ready", "PENDING",
        {"CFGR0": SW_PLL | SW_PLL << 2 | MUL6 << 18}, "not ready")
    for case, ticks in (("FREE", 60), ("SYSCLK", 80010), ("SYSCLK", 240000)):
        change = {"TIMEOUT": 1, "WAIT_TICKS": ticks}
        if case == "FREE":
            change.update(CR1=on, CR2=on)
        bad("%s timeout after only %d ticks" % (case, ticks), case, change,
            "before the deadline")
    bad("cleanup status", "FREE", {"CLEAN": 1}, "cleanup status")
    bad("cleanup left the PLL on", "FREE", {"CR_END": on}, "cleanup")
    bad("PLLRDY still set without TIMEOUT", "FREE", {"CR2": on},
        "contradicts")
    bad("more periods than measured", "SYSCLK", {"FREQ_PERIODS": 8008},
        "impossible")
    bad("negative field", "FREE", {"CR1": -1}, "field CR1")
    rejected("hardware watchdog", good_base,
             fake("pr", edit=replace("FLASH_OBR=256", "FLASH_OBR=0")),
             "watchdog")
    rejected("no IDCODE line", good_base,
             fake("pr", edit=replace("DBGMCU_IDCODE=%d\n" % IDCODE_FAKE, "")),
             "DBGMCU_IDCODE")
    rejected("missing case", good_base,
             fake("pr", edit=lambda ls: ls[:-1]), "cases")
    rejected("duplicate field", good_base,
             fake("pr", edit=replace("SETUP_OK=1", "SETUP_OK=1 SETUP_OK=1")),
             "duplicate")
    rejected("swapped variants", good_pr, good_base, "variant")
    rejected("wrong library SHA", good_base,
             fake("pr", edit=replace(SHA["pr"], "0" * 40)), "SHA")
    rejected("wrong source hash", fake("base", sha="0" * 16), good_pr,
             "source hash")
    rejected("corrupted byte", good_base.replace("HCLK_HZ=8", "HCLK_HZ=9", 1),
             good_pr, "CRC")
    newer = good_base[good_base.index("BEGIN=PLL1676"):]
    rejected("truncated newer block", good_base + newer[:200], good_pr,
             "truncated")
    rejected("old block after a new START",
             "START=PLL1676 SESSION=222\r\n" + newer, good_pr, "session")
    rejected("no START", newer, good_pr, "START")
    # What the firmware really sends on this error: no START, repeated lines.
    error_only = "ERROR=CLOCK_SOURCE\r\n" * 3
    rejected("firmware error without START", good_base, error_only,
             "firmware reported ERROR=CLOCK_SOURCE")
    rejected("firmware error after a reset", good_base, good_pr + error_only,
             "firmware reported")
    rejected("firmware error", good_base.replace(
        "BEGIN=PLL1676", "ERROR=CLOCK_SOURCE\r\nBEGIN=PLL1676"), good_pr,
        "ERROR")

    # Exit statuses of the command line.
    with tempfile.TemporaryDirectory() as tmp:
        def status(*texts):
            paths = []
            for i, text in enumerate(texts):
                paths.append(os.path.join(tmp, str(i)))
                with open(paths[-1], "w", encoding="latin-1", newline="") as f:
                    f.write(text)
            sink = io.StringIO()
            with contextlib.redirect_stdout(sink), \
                    contextlib.redirect_stderr(sink):
                return main(paths)

        contrary = fake("pr", change={"RECONFIG": {"FREQ_TICKS": 768000}})
        unclear = fake("pr", change={"PENDING": early})
        check("exit 0 as predicted", status(good_base, good_pr) == EXIT_OK)
        check("exit 3 away from the prediction",
              status(good_base, contrary) == EXIT_DIFF)
        check("exit 1 rejected capture",
              status(good_base, error_only) == EXIT_REJECTED)
        check("exit 2 usage", status(good_base) == EXIT_USAGE)
        check("exit 4 inconclusive",
              status(good_base, unclear) == EXIT_INCONCLUSIVE)

        # --set: two resets of each variant.
        bases = [fake("base", session=s) for s in ("1", "2")]
        prs = [fake("pr", session=s) for s in ("3", "4")]

        def set_status(base, pr):
            paths = []
            for i, text in enumerate(base + pr):
                paths.append(os.path.join(tmp, "s%d" % i))
                with open(paths[-1], "w", encoding="latin-1", newline="") as f:
                    f.write(text)
            sink = io.StringIO()
            with contextlib.redirect_stdout(sink), \
                    contextlib.redirect_stderr(sink):
                code = main(["--set"] + paths[:len(base)] + ["--pr"]
                            + paths[len(base):])
            return code, sink.getvalue()

        def table(text, case, lib):
            return next(s.split() for s in text.split("\n")
                        if s.split()[:2] == [case, lib])

        code, text = set_status(bases, prs)
        check("set: exit 0, counts and spreads",
              code == EXIT_OK
              and table(text, "FREE", "PR")[2:5] == ["2", "0", "0"]
              and "7.500/7.500/7.500(2)" in text
              and "6.000/6.000/6.000(2)" in text)
        code, text = set_status(bases, [prs[0], fake(
            "pr", session="4", change={"RECONFIG": {"FREQ_TICKS": 768000}})])
        check("set: one DIFF, exit 3", code == EXIT_DIFF
              and table(text, "RECONFIG", "PR")[2:5] == ["1", "1", "0"])
        code, text = set_status(bases, [prs[0], fake(
            "pr", session="4", change={"PENDING": early})])
        check("set: one INCONCLUSIVE, exit 4", code == EXIT_INCONCLUSIVE
              and table(text, "PENDING", "PR")[2:5] == ["1", "0", "1"])
        code, text = set_status(bases, [prs[0], fake(
            "pr", session="4", idcode=IDCODE_FAKE + 1)])
        check("set: IDCODE differs, exit 3",
              code == EXIT_DIFF and "DBGMCU_IDCODE differs" in text)
        code, text = set_status(bases, [prs[0], fake("pr", session="4",
                                                     ref=SW_HSI)])
        check("set: CLOCK differs, exit 3",
              code == EXIT_DIFF and "CLOCK differs" in text)
        code, text = set_status(bases, [prs[0], fake("pr", session="4",
                                                     sha="0" * 16)])
        check("set: other SRC_SHA rejected",
              code == EXIT_REJECTED and "source hash" in text)
        code, text = set_status(bases, [prs[0], prs[0]])
        check("set: same capture twice rejected",
              code == EXIT_REJECTED and "same session" in text)
        check("set: swapped variants rejected",
              set_status(prs, bases)[0] == EXIT_REJECTED)
        check("set: unequal counts, usage",
              set_status(bases, prs[:1])[0] == EXIT_USAGE)
    print("%d failure(s)" % len(failures))
    return 1 if failures else 0


def read(path):
    with open(path, encoding="latin-1", newline="") as f:
        return f.read()


def main(argv):
    if argv == ["--self-test"]:
        return self_test()
    paths = None
    if argv[:1] == ["--set"] and argv.count("--pr") == 1:
        cut = argv.index("--pr")
        paths = {"base": argv[1:cut], "pr": argv[cut + 1:]}
        usable = 0 < len(paths["base"]) == len(paths["pr"])
    else:
        usable = len(argv) == 2 and not argv[0].startswith("--")
    if not usable:
        print(__doc__, file=sys.stderr)
        return EXIT_USAGE
    try:
        if paths:
            report, code = aggregate(
                {key: [(p, read(p)) for p in group]
                 for key, group in paths.items()})
        else:
            report, code = analyze(*[read(p) for p in argv])
    except (CaptureError, OSError) as err:
        print("error: %s" % err, file=sys.stderr)
        return EXIT_REJECTED
    except Exception as err:    # never a traceback on a bad capture
        print("error: %s: %s" % (type(err).__name__, err), file=sys.stderr)
        return EXIT_REJECTED
    print(report)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
