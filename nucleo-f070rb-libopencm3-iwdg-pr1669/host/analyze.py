#!/usr/bin/env python3
"""Compare two serial captures of the PR 1669 bench (libraries: base and PR).

usage: python3 -I analyze.py BASE_CAPTURE PR_CAPTURE
       python3 -I analyze.py --self-test

A capture must hold the START line, the 16 DONE_RUN lines and, last, one
complete report block of the same session.

REFRESHED runs are validated against their prediction and decide the exit
status. LIBRARY runs are exploratory: they validate nothing, anomalies are
only reported.

Exit status: 0 accepted, 1 capture rejected or a REFRESHED run away from its
prediction (or self-test failure), 2 usage.
"""
import hashlib
import os
import re
import sys
import zlib

PERIODS_MS = (100, 409, 410, 500, 512, 513, 1000, 2000)
MODES = ("REFRESHED", "LIBRARY")
LIBS = (("base", "base"), ("pr", "PR"))
N_RUNS = len(MODES) * len(PERIODS_MS)
LSI_PERIODS = 40000
REF_HZ = 8000000
CSR_PINRSTF = 1 << 26
CSR_IWDGRSTF = 1 << 29
# OBL, POR, SFT, WWDG, LPWR reset flags: none may accompany the IWDG one.
CSR_FOREIGN = (1 << 25) | (1 << 27) | (1 << 28) | (1 << 30) | (1 << 31)
SHA = {
    "base": "a3977e14519e4cff8d1feb96445655465797908b",
    "pr": "9c0c87ba93829c33fd7462a94fc2f977befbe885",
}
HDR_LSI = {"base": "none", "pr": "40000"}
MAX_DRIFT = 0.01
# The firmware gives up after this long (NO_RESET_TICKS in main.c).
GUARD_TICKS = 10 * REF_HZ
U32 = 2 ** 32 - 1
# IWDG_PR is 3 bits, IWDG_RLR 12 bits, IWDG_SR 3 bits (RM0360 19.4).
PR_MAX, RLR_MAX, SR_MAX = 7, 4095, 7
# Software watchdog option; the firmware refuses to run without it.
FLASH_OBR_WDG_SW = 1 << 8
# tsu(LSI) max, DS10697 Rev 4 table 35.
LSI_STARTUP_S = 85e-6
NOTE = ("One board does not prove the nominal LSI value of the "
        "STM32F0 family.")


class CaptureError(Exception):
    pass


def source_sha():
    """Truncated sha256 of the bench source, as the Makefile computes it."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        os.pardir, "bench", "main.c")
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()[:16]


def expected_registers(variant, period_ms):
    """Mirror iwdg_set_period_ms() of each library."""
    count = period_ms * 8 if variant == "base" else period_ms * 40 // 4
    count = max(count, 1)
    prescale = 0
    while (count - 1) >> 12:
        count >>= 1
        prescale += 1
    count -= 1
    if prescale > 6:
        prescale, count = 6, 4095
    return prescale, count


def timeout_ms(pr, rlr, lsi_hz):
    return 4 * 2 ** min(pr, 6) * (rlr + 1) * 1000.0 / lsi_hz


def number(mapping, key, run=None, lo=0, hi=U32):
    """Return an unsigned decimal field within [lo, hi]."""
    where = "field %s" % key + ("" if run is None else ", run %d" % run)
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
    """Return (session, DONE_RUN records, block lines) of the last sequence.

    Only the last block counts: a truncated or corrupted one is an error, never
    a reason to fall back to an earlier block.
    """
    lines = text.replace("\r", "").split("\n")
    starts = [i for i, s in enumerate(lines)
              if s.startswith("START=IWDG1669 ")]
    if not starts:
        raise CaptureError("no START line")
    lines = lines[starts[-1]:]
    errors = [s for s in lines if s.startswith("ERROR=")]
    if errors:
        raise CaptureError("firmware reported " + errors[0])
    begins = [i for i, s in enumerate(lines) if s == "BEGIN=IWDG1669"]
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
    session = fields(lines[0]).get("SESSION")
    done = [fields(s) for s in lines[:begins[0]] if s.startswith("DONE_RUN=")]
    return session, done, block[1:-1]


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
    session, done, block = split_capture(text)
    keys, runs = {}, []
    for line in block:
        if line.startswith("RUN="):
            runs.append(fields(line))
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
        if keys["HDR_LSI_FREQUENCY"] != HDR_LSI[variant]:
            raise CaptureError("unexpected header LSI_FREQUENCY")
        number(keys, "SESSION")
        if number(keys, "REF_HZ") != REF_HZ:
            raise CaptureError("unexpected REF_HZ")
        if not number(keys, "FLASH_OBR") & FLASH_OBR_WDG_SW:
            raise CaptureError("field FLASH_OBR: WDG_SW is 0, the firmware "
                               "cannot have run")
        if keys["CLOCK"] not in ("HSE_BYPASS", "HSI"):
            raise CaptureError("unknown CLOCK")
        lsi = []
        for when in ("BEFORE", "AFTER"):
            ticks = number(keys, "LSI_%s_TICKS" % when, lo=1)
            periods = number(keys, "LSI_%s_PERIODS" % when, lo=1)
            number(keys, "LSI_%s_OVERCAP" % when)
            if periods != LSI_PERIODS:
                raise CaptureError("LSI measurement %s incomplete" % when)
            f = periods * REF_HZ / ticks
            if not 25000 <= f <= 65000:
                raise CaptureError("implausible LSI %.0f Hz" % f)
            lsi.append(f)
        drift = lsi[1] / lsi[0] - 1
        if abs(drift) > MAX_DRIFT:
            raise CaptureError("LSI drift %+.2f%% exceeds %.0f%%"
                               % (drift * 100, MAX_DRIFT * 100))
        expected = [(m, p) for m in MODES for p in PERIODS_MS]
        if number(keys, "RUNS") != N_RUNS or len(runs) != N_RUNS:
            raise CaptureError("expected %d runs, got %d"
                               % (N_RUNS, len(runs)))
        if len(done) != N_RUNS:
            raise CaptureError("expected %d DONE_RUN lines, got %d"
                               % (N_RUNS, len(done)))
        table = {}
        for i, (run, (mode, period)) in enumerate(zip(runs, expected)):
            # Every numeric field is checked before anything is computed.
            index = number(run, "RUN", i)
            req = number(run, "REQ_MS", i, lo=1)
            ticks = number(run, "TICKS", i)
            csr = number(run, "CSR", i)
            regs = (number(run, "PR", i, hi=PR_MAX),
                    number(run, "RLR", i, hi=RLR_MAX))
            start = (number(run, "PR_START", i, hi=PR_MAX),
                     number(run, "RLR_START", i, hi=RLR_MAX))
            sr_t0 = number(run, "SR_T0", i, hi=SR_MAX)
            pinrstf = number(run, "PINRSTF", i, hi=1)
            done_index = number(done[i], "DONE_RUN", i)
            done_ticks = number(done[i], "TICKS", i)
            number(done[i], "SESSION", i)
            if (index, run["MODE"], req) != (i, mode, period):
                raise CaptureError("run %d out of order" % i)
            if done[i]["SESSION"] != session:
                raise CaptureError("DONE_RUN %d: other session" % i)
            if (done_index, done_ticks) != (i, ticks):
                raise CaptureError("DONE_RUN %d disagrees with the report" % i)
            if not csr & CSR_IWDGRSTF or csr & CSR_FOREIGN:
                raise CaptureError("run %d: reset cause is not the IWDG" % i)
            if regs != expected_registers(variant, period):
                raise CaptureError("run %d: PR/RLR %s, expected %s" %
                                   (i, regs,
                                    expected_registers(variant, period)))
            if mode == "REFRESHED" and sr_t0 != 0:
                raise CaptureError("run %d: SR_T0 != 0 in REFRESHED" % i)
            if ticks <= 1:
                raise CaptureError("run %d: impossible duration, %d tick(s)"
                                   % (i, ticks))
            if ticks > GUARD_TICKS:
                raise CaptureError("run %d: duration beyond the guard" % i)
            pin = bool(csr & CSR_PINRSTF)
            if pinrstf != int(pin):
                raise CaptureError("run %d: PINRSTF contradicts CSR" % i)
            table[mode, period] = {
                "regs": regs,
                "start": start,
                "ms": ticks * 1000.0 / REF_HZ,
                "pin": pin,
            }
    except KeyError as err:
        raise CaptureError("missing key %s" % err)
    data = {"lsi": lsi, "f": (lsi[0] + lsi[1]) / 2, "drift": drift,
            "clock": keys["CLOCK"], "session": session, "runs": table}
    data["limits"] = {mode: limit(data, mode) for mode in MODES}
    data["failures"] = [
        period for period in PERIODS_MS
        if not on_delay(data, "REFRESHED", period,
                        table["REFRESHED", period]["regs"][1])]
    return data


def load(text, variant):
    """Full validation of one capture, as used by capture.py."""
    data = parse(text, variant)
    if data["failures"]:
        raise CaptureError("REFRESHED run(s) away from the prediction: "
                           "%s ms" % ", ".join(map(str, data["failures"])))
    return data


def limit(data, mode):
    """Return (quantisation, total budget, threshold) for one mode."""
    q = max(quantisation(*r["regs"], mode, data["f"])
            for (m, _), r in data["runs"].items() if m == mode)
    budget = q + abs(data["drift"])
    return q, budget, 0.01 if budget < 0.01 else 0.02


def on_delay(data, mode, period, rlr):
    """True if the measured delay is the one of this reload value."""
    r = data["runs"][mode, period]
    pred = timeout_ms(r["regs"][0], rlr, data["f"])
    return abs(r["ms"] / pred - 1) <= data["limits"][mode][2]


def quantisation(pr, rlr, mode, lsi_hz):
    """Relative uncertainty of one run, LSI drift excluded."""
    tick = 4 * 2 ** pr
    total = tick * (rlr + 1)
    # One prescaled tick of phase plus one LSI period (DS10697 table 53 note).
    q = (tick + 1) / total
    if mode == "LIBRARY":
        # The LSI may still be starting when the count begins.
        q += LSI_STARTUP_S / (total / lsi_hz)
    return q


def analyze(base_text, pr_text):
    """Return (report, ok). ok is False if a REFRESHED run is off."""
    data = {"base": parse(base_text, "base"), "pr": parse(pr_text, "pr")}
    out = [NOTE, ""]
    for key, name in LIBS:
        d = data[key]
        start, end = d["lsi"]
        out.append("%-4s session=%s CLOCK=%s LSI start=%.0f Hz end=%.0f Hz "
                   "drift=%+.2f%%" % (name, d["session"], d["clock"], start,
                                      end, d["drift"] * 100))
        if d["clock"] == "HSI":
            out.append("     warning: HSI reference, absolute times carry "
                       "its error (meas/pred does not)")
    pins = sum(r["pin"] for d in data.values() for r in d["runs"].values())
    out.append("PINRSTF also set on %d/%d IWDG resets (internal resets drive "
               "NRST, RM0360 7.1.2)" % (pins, 2 * N_RUNS))
    for mode in MODES:
        for key, name in LIBS:
            q, budget, threshold = data[key]["limits"][mode]
            out.append(
                "threshold %-9s %-4s |meas/pred - 1| <= %.0f%%: prescaler "
                "step, phase%s <= %.2f%% + LSI drift = %.2f%%, %s" % (
                    mode, name, threshold * 100,
                    " and LSI start" if mode == "LIBRARY" else "",
                    q * 100, budget * 100,
                    "below 1%" if threshold == 0.01 else
                    "1% or more, so 2%"))

    off, library_off, anomalies = 0, 0, 0
    for mode in MODES:
        out.append("")
        out.append("MODE=" + mode + (
            " (validated: decides the exit status)" if mode == "REFRESHED"
            else " (exploratory: validates nothing)"))
        head = ("req_ms lib  PR/RLR  start   meas_ms  pred_ms meas/pred "
                "meas/req PINRSTF")
        if mode == "LIBRARY":
            head += " pred_start_ms follows"
        out.append(head)
        for period in PERIODS_MS:
            for key, name in LIBS:
                d = data[key]
                r = d["runs"][mode, period]
                pr, rlr = r["regs"]
                pred = timeout_ms(pr, rlr, d["f"])
                on_pred = on_delay(d, mode, period, rlr)
                line = "%6d %-4s %d/%-4d %d/%-4d %8.1f %8.1f %9.4f %8.3f %7d" % (
                    period, name, pr, rlr, r["start"][0], r["start"][1],
                    r["ms"], pred, r["ms"] / pred, r["ms"] / period, r["pin"])
                if mode == "LIBRARY":
                    start_rlr = r["start"][1]
                    on_start = on_delay(d, mode, period, start_rlr)
                    follows = {(True, True): "both", (True, False):
                               "programmed", (False, True): "start-reload",
                               (False, False): "neither"}[on_pred, on_start]
                    line += " %13.1f %s" % (
                        timeout_ms(pr, start_rlr, d["f"]), follows)
                    if follows == "neither":
                        line += " ANOMALY"
                        anomalies += 1
                    library_off += not on_pred
                else:
                    off += not on_pred
                if not on_pred:
                    line += " !"
                out.append(line)
    out.append("")
    if library_off:
        out.append("! %d LIBRARY run(s) differ from the programmed delay "
                   "(exploratory)" % library_off)
    if anomalies:
        out.append("ANOMALY: %d LIBRARY run(s) match neither the programmed "
                   "nor the start reload value" % anomalies)
    if off:
        out.append("FAIL: %d REFRESHED run(s) away from the prediction" % off)
    else:
        out.append("REFRESHED: all runs match their prediction")
    return "\n".join(out), not off


def fake(variant, lsi_hz=40000.0, lsi_end_hz=None, from_start=False,
         session="111", done_session=None, sha=None,
         edit=lambda lines: lines):
    """Build a synthetic capture of an ideal part.

    from_start: LIBRARY runs count down from the reset reload value 0xFFF.
    edit: changes the report lines before the CRC is computed.
    """
    lsi_end_hz = lsi_end_hz or lsi_hz
    mean = (lsi_hz + lsi_end_hz) / 2
    block = ["BEGIN=IWDG1669", "SESSION=" + session,
             "SRC_SHA=" + (sha or source_sha()), "VARIANT=" + variant,
             "LIB_SHA=" + SHA[variant],
             "HDR_LSI_FREQUENCY=" + HDR_LSI[variant], "CLOCK=HSE_BYPASS",
             "REF_HZ=%d" % REF_HZ, "FLASH_OBR=%d" % FLASH_OBR_WDG_SW]
    for when, f in (("BEFORE", lsi_hz), ("AFTER", lsi_end_hz)):
        block += ["LSI_%s_TICKS=%d" % (when, round(LSI_PERIODS * REF_HZ / f)),
                  "LSI_%s_PERIODS=%d" % (when, LSI_PERIODS),
                  "LSI_%s_OVERCAP=0" % when]
    block.append("RUNS=%d" % N_RUNS)
    done, i = [], 0
    for mode in MODES:
        for period in PERIODS_MS:
            pr, rlr = expected_registers(variant, period)
            loaded = 4095 if from_start and mode == "LIBRARY" else rlr
            ticks = round(timeout_ms(pr, loaded, mean) * REF_HZ / 1000)
            block.append(
                "RUN=%d REQ_MS=%d MODE=%s PR_START=0 RLR_START=4095 PR=%d "
                "RLR=%d SR_T0=%d TICKS=%d CSR=%d PINRSTF=1"
                % (i, period, mode, pr, rlr, 3 if mode == "LIBRARY" else 0,
                   ticks, CSR_IWDGRSTF | CSR_PINRSTF))
            done.append("DONE_RUN=%d TICKS=%d SESSION=%s"
                        % (i, ticks, done_session or session))
            i += 1
    block = edit(block)
    crc = zlib.crc32("".join(s + "\n" for s in block).encode("latin-1"))
    lines = (["noise", "START=IWDG1669 SESSION=" + session] + done + block +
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

    def replace(old, new):
        def edit(lines):
            text = "\n".join(lines)
            assert old in text, old
            return text.replace(old, new, 1).split("\n")
        return edit

    def rows(report, word):
        return sum(word in line.split() for line in report.split("\n")
                   if line[:6].strip().isdigit())

    def marked(report):
        return sum(line.endswith(" !") for line in report.split("\n"))

    def set_ticks(variant, run, ticks):
        """A capture where one run reports another duration, consistently."""
        def edit(lines):
            for i, line in enumerate(lines):
                if line.startswith("RUN=%d " % run):
                    lines[i] = " ".join(
                        "TICKS=%d" % ticks if f.startswith("TICKS=") else f
                        for f in line.split())
            return lines
        text = fake(variant, edit=edit)
        head = "DONE_RUN=%d TICKS=" % run
        a = text.index(head) + len(head)
        return text[:a] + str(ticks) + text[text.index(" ", a):]

    good_base, good_pr = fake("base"), fake("pr")
    d = parse(good_base, "base")
    check("known good: base 1000 ms measures 800 ms",
          abs(d["runs"]["REFRESHED", 1000]["ms"] - 800) < 0.01)
    d = parse(good_pr, "pr")
    check("known good: PR 1000 ms measures 1000 ms",
          abs(d["runs"]["LIBRARY", 1000]["ms"] - 1000) < 0.01)
    report, ok = analyze(good_base, good_pr)
    check("known good: accepted, nothing flagged",
          ok and marked(report) == 0 and "threshold" in report
          and "ANOMALY" not in report)
    check("no closer column nor before/after wording",
          not any(w in report for w in ("closer", "before", "after")))
    check("register model", (expected_registers("base", 512),
                             expected_registers("base", 513),
                             expected_registers("pr", 409),
                             expected_registers("pr", 410))
          == ((0, 4095), (1, 2051), (0, 4089), (1, 2049)))

    report, ok = analyze(fake("base", 35000), fake("pr", 35000))
    check("LSI 35 kHz: both libraries match their prediction",
          ok and marked(report) == 0)

    report, ok = analyze(fake("base", from_start=True),
                         fake("pr", from_start=True))
    # base 512 ms (RLR=4095) and PR 409 ms (RLR=4089) are within 1% of the
    # start value: indistinct.
    check("LIBRARY from RLR=0xFFF: told apart, exit status unchanged",
          ok and rows(report, "start-reload") == 14
          and rows(report, "both") == 2
          and marked(report) == 14 and "ANOMALY" not in report)
    check("flagged rows still show meas/req",
          any(s.endswith(" !") and " 4.096 " in s
              for s in report.split("\n")))

    off = set_ticks("base", 0, 704000)      # 80 ms read as 88 ms
    report, ok = analyze(off, good_pr)
    check("REFRESHED off by 10%: flagged and failing",
          not ok and marked(report) == 1 and "FAIL" in report)
    try:
        load(off, "base")
    except CaptureError as err:
        check("REFRESHED off by 10%: refused by load()",
              "away from the prediction" in str(err))
    else:
        check("REFRESHED off by 10%: refused by load()", False)
    report, ok = analyze(set_ticks("base", 8, 2000000), good_pr)
    check("LIBRARY matching nothing: ANOMALY, exit status unchanged",
          ok and rows(report, "ANOMALY") == 1)

    for ticks, needle in ((0, "impossible"), (1, "impossible"),
                          (GUARD_TICKS + 1, "guard")):
        rejected("LIBRARY run of %d tick(s)" % ticks,
                 set_ticks("base", 8, ticks), good_pr, needle)
    def run8(old, new):
        def edit(lines):
            i = next(n for n, s in enumerate(lines) if s.startswith("RUN=8 "))
            assert old in lines[i], old
            lines[i] = lines[i].replace(old, new)
            return lines
        return fake("base", edit=edit)

    for old, new, field in (
            ("RLR_START=4095", "RLR_START=-1", "RLR_START"),
            ("PR_START=0", "PR_START=8888", "PR_START"),
            ("SR_T0=3", "SR_T0=xyz", "SR_T0"),
            ("RLR_START=4095", "RLR_START=", "RLR_START")):
        rejected(new + " on run 8", run8(old, new), good_pr,
                 "field %s, run 8" % field)
    rejected("FLASH_OBR without WDG_SW",
             fake("base", edit=replace("FLASH_OBR=256", "FLASH_OBR=0")),
             good_pr, "FLASH_OBR")
    rejected("contradictory PINRSTF",
             fake("base", edit=replace("PINRSTF=1", "PINRSTF=0")), good_pr,
             "PINRSTF")
    rejected("duplicate SESSION line",
             fake("base", edit=replace("SESSION=111",
                                       "SESSION=222\nSESSION=111")),
             good_pr, "duplicate")
    rejected("duplicate SESSION on a DONE_RUN line",
             good_base.replace("SESSION=111\r\nDONE_RUN=1",
                               "SESSION=111 SESSION=111\r\nDONE_RUN=1"),
             good_pr, "duplicate")
    for error in ("LSI_STILL_ON", "CONFIG_RESET", "CLOCK_CHANGED"):
        rejected("firmware " + error,
                 good_base.replace("DONE_RUN=0", "ERROR=%s RUN=0\r\n"
                                   "DONE_RUN=0" % error), good_pr, error)

    rejected("SR_T0=3 in REFRESHED",
             fake("base", edit=replace("SR_T0=0", "SR_T0=3")), good_pr,
             "SR_T0")
    rejected("11% LSI drift", fake("base", 40000, 44400), good_pr, "drift")
    newer = good_base[good_base.index("BEGIN=IWDG1669"):]
    rejected("truncated newer block after a valid one",
             good_base + newer[:200], good_pr, "truncated")
    rejected("partial BEGIN after a valid block", good_base + "BEG", good_pr,
             "truncated")
    rejected("corrupt newer block after a valid one",
             good_base + newer.replace("CLOCK=HSE", "CLOCK=HSX"), good_pr,
             "CRC")
    rejected("session mismatch with DONE_RUN",
             fake("base", done_session="222"), good_pr, "session")
    rejected("old block after a new START",
             "START=IWDG1669 SESSION=222\r\n" + newer, good_pr, "session")
    rejected("wrong source hash", fake("base", sha="0" * 16), good_pr,
             "source hash")
    rejected("swapped digits", good_base.replace("REQ_MS=409", "REQ_MS=490"),
             good_pr, "CRC")
    rejected("no START", newer, good_pr, "START")
    rejected("firmware error",
             good_base.replace("DONE_RUN=0", "ERROR=SR_TIMEOUT RUN=0\r\n"
                               "DONE_RUN=0"), good_pr, "ERROR")
    rejected("swapped variants", good_pr, good_base, "variant")
    rejected("wrong library SHA",
             fake("base", edit=replace(SHA["base"], "0" * 40)), good_pr, "SHA")
    rejected("PR label on base library", good_base,
             fake("pr", edit=replace("PR=0 RLR=999", "PR=0 RLR=799")),
             "PR/RLR")
    rejected("missing run",
             fake("base", edit=lambda ls: ls[:-1]), good_pr, "runs")
    rejected("pin reset instead of IWDG",
             fake("base", edit=replace(
                 "CSR=%d" % (CSR_IWDGRSTF | CSR_PINRSTF),
                 "CSR=%d" % CSR_PINRSTF)), good_pr, "reset cause")
    rejected("partial LSI measurement",
             fake("base", edit=replace("PERIODS=40000", "PERIODS=80")),
             good_pr, "incomplete")
    print("%d failure(s)" % len(failures))
    return 1 if failures else 0


def main(argv):
    if argv == ["--self-test"]:
        return self_test()
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        texts = []
        for path in argv:
            with open(path, encoding="latin-1", newline="") as f:
                texts.append(f.read())
        report, ok = analyze(*texts)
    except (CaptureError, OSError) as err:
        print("error: %s" % err, file=sys.stderr)
        return 1
    except Exception as err:    # never a traceback on a bad capture
        print("error: %s: %s" % (type(err).__name__, err), file=sys.stderr)
        return 1
    print(report)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
