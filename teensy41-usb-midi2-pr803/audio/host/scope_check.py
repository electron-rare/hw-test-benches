#!/usr/bin/env python3
"""Reads a sigrok-cli CSV capture of an MQS pin and reports the audio tone in it.

  scope_check.py CAPTURE.csv --expect HZ [--also HZ ...] [--channel CH1|CH2]
  scope_check.py CAPTURE.csv --expect HZ --also HZ ... --expect-absent
  scope_check.py --self-test

The pin carries a pulse-width modulated carrier at 8 x 44100 Hz (measured:
352756.24 Hz). At 1 MS/s its harmonics alias into the audio band: the 17th,
34th, 51st, 68th and 85th fold to about 3144, 6288, 9432, 12576 and 15720 Hz.
The 17th shows without any sound. The averaging down to 100 kHz comes after the
sampling and does not remove such lines; a frequency within 20 Hz of one is refused. So a tone is
only accepted if it is also deep enough: its amplitude is compared with the
swing of the carrier (depth = amplitude / (high - low)).

The whole capture, past the first SKIP samples, is cut into 0.5 s segments; a
last incomplete one is ignored, and the number of complete ones must be exactly
--segments (2 for a capture of 1,000,000 samples or the 1,048,576 obtained). Each segment is averaged in blocks down to
100 kHz, the mean is removed and a Hann window applied. The strongest line and
the energy share come from a zero-padded FFT over 80 Hz to 16 kHz (bins 0.76 Hz
apart, the peak then refined to 1 Hz). The amplitudes at --expect and --also are
the exact DFT, 1 Hz apart within 5 Hz. All are divided by the exact response of
the block average. The verdict has to hold on every segment.

Both modes first require, on the raw samples, two levels and a carrier line
near 8 x 44100 Hz; a tone or noise without a carrier is refused. The duty cycle
printed is indicative: it is the mean level placed between the low and high
levels.

Tone expected: the strongest line is at --expect and holds --min-share of the
energy, and its depth is at least --min-depth.
--expect-absent: the depth at --expect and at every --also is below
--max-depth-absent.

Exit status: 0 passed; 1 a check failed; 2 the check could not be run.
Standard library only, run with python3 -I.
"""
import argparse
import cmath
import contextlib
import io
import math
import os
import random
import re
import sys
import tempfile
import traceback

sys.dont_write_bytecode = True

SKIP = 1000             # samples 515 and 516 of the captures are outliers
SEGMENT_SECONDS = 0.5
TARGET_RATE = 100000.0  # rate after averaging
BAND = (80, 16000)      # Hz
NEAR = 5                # Hz around a frequency
DUTY_RANGE = (0.2, 0.8)
MIN_SWING = 0.1         # V as reported; below it there is no carrier, only noise
CARRIER_NOMINAL = 8 * 44100         # Hz; 352756 was measured
CARRIER_TOLERANCE = 200             # Hz searched on each side
CARRIER_MIN_RATIO = 0.25            # carrier amplitude / swing; a square wave gives 0.64
CARRIER_MEASURED = 352756.24        # Hz, for the alias lines
ALIAS_HARMONICS = 100
ALIAS_GUARD = 20                    # Hz; no test frequency closer to an alias line
CARRIER_BLOCK = 100                 # samples averaged after the down-conversion
UNITS = {"Hz": 1.0, "kHz": 1e3, "MHz": 1e6, "GHz": 1e9}


class InputError(Exception):
    """The capture or the arguments cannot be used."""


def load(path, channel, rate=None):
    """(samples of one channel, sample rate, count of "CHn:" lines).

    libsigrok 0.5.2 writes comment lines, then each sample of the first channel
    as "CH1: 0.46 V", then a unit line ("V" or "V,V"), then the same samples
    as plain numbers, one column per channel. Only the plain numbers are used.
    """
    header_rate = None
    channels = None
    column = None
    values = []
    rounded = 0
    with open(path, "r", encoding="utf-8") as source:
        for number, line in enumerate(source, 1):
            line = line.strip()
            if not line:
                continue
            if line.startswith(";"):
                found = re.match(r"; Samplerate: ([\d.]+) (\w+)$", line)
                if found:
                    if found.group(2) not in UNITS:
                        raise InputError("unknown sample rate unit: %r" % line)
                    header_rate = float(found.group(1)) * UNITS[found.group(2)]
                found = re.match(r"; Channels \(\d+/\d+\): (.+)$", line)
                if found:
                    channels = [c.strip() for c in found.group(1).split(",")]
                continue
            if column is None:
                if re.match(r"CH\d+:", line):
                    rounded += 1
                    continue
                units = line.split(",")
                if channels is None:
                    raise InputError("no '; Channels' header before the data")
                if units != ["V"] * len(channels):
                    raise InputError("unit line %r does not match channels %s (volts only)"
                                     % (line, channels))
                if channel not in channels:
                    raise InputError("channel %s not in the capture, which has %s"
                                     % (channel, ", ".join(channels)))
                column = channels.index(channel)
                continue
            fields = line.split(",")
            try:
                if len(fields) != len(channels):
                    raise ValueError
                row = [float(f) for f in fields]
            except ValueError:
                raise InputError("line %d not understood: %r" % (number, line[:60]))
            if not all(map(math.isfinite, row)):
                raise InputError("non-finite value on line %d: %r" % (number, line[:60]))
            values.append(row[column])
    if column is None:
        raise InputError("no unit line: not a sigrok CSV capture")
    if header_rate is None and rate is None:
        raise InputError("no '; Samplerate' header: give --rate")
    if header_rate is not None and rate is not None and abs(header_rate - rate) > 0.5:
        raise InputError("--rate %.0f contradicts the header sample rate %.0f"
                         % (rate, header_rate))
    return values, header_rate if header_rate is not None else rate, rounded


def alias_lines(rate=1000000):
    """{Hz: harmonic} of the carrier harmonics that fold into BAND."""
    lines = {}
    for k in range(1, ALIAS_HARMONICS + 1):
        folded = (k * CARRIER_MEASURED) % rate
        folded = min(folded, rate - folded)
        if BAND[0] - ALIAS_GUARD <= folded <= BAND[1] + ALIAS_GUARD:
            lines[int(round(folded))] = k
    return lines


def fft(values):
    """Radix-2 discrete Fourier transform; len(values) is a power of two."""
    n = len(values)
    out = [complex(v) for v in values]
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j |= bit
        if i < j:
            out[i], out[j] = out[j], out[i]
    size = 2
    while size <= n:
        half = size // 2
        twiddles = [cmath.exp(-2j * math.pi * k / size) for k in range(half)]
        for first in range(0, n, size):
            for k, w in enumerate(twiddles, first):
                b = out[k + half] * w
                out[k + half] = out[k] - b
                out[k] += b
        size *= 2
    return out


class Spectrum:
    """Amplitudes of one segment, corrected for the block average."""

    def __init__(self, raw, rate, block):
        x = [sum(raw[i:i + block]) / block for i in range(0, len(raw) - block + 1, block)]
        n = len(x)
        mean = sum(x) / n
        w = [0.5 - 0.5 * math.cos(2 * math.pi * i / (n - 1)) for i in range(n)]
        self.x = [(v - mean) * wi for v, wi in zip(x, w)]
        self.norm = sum(w) / 2
        self.rate, self.block, self.raw_rate = rate / block, block, rate
        size = 1
        while size < 2 * n:
            size *= 2
        out = fft(self.x + [0.0] * (size - n))
        step = self.rate / size
        self.bins = {k * step: abs(out[k]) / self.norm / self.gain(k * step)
                     for k in range(int(BAND[0] / step) + 1, int(BAND[1] / step) + 1)}

    def gain(self, f):
        """Response of the average over `block` samples at f Hz."""
        t = math.pi * f / self.raw_rate
        return abs(math.sin(t * self.block) / (self.block * math.sin(t))) if f else 1.0

    def at(self, f):
        step = cmath.exp(-2j * math.pi * f / self.rate)
        total, phase = 0j, 1 + 0j
        for v in self.x:
            total += v * phase
            phase *= step
        return abs(total) / self.norm / self.gain(f)

    def near(self, f):
        """Largest amplitude within NEAR Hz, 1 Hz apart."""
        return max(self.at(g) for g in range(f - NEAR, f + NEAR + 1))

    def peak(self):
        """(Hz, amplitude) of the strongest line of the band."""
        coarse = int(round(max(self.bins, key=self.bins.get)))
        best = max(range(coarse - 1, coarse + 2), key=self.at)
        return best, self.at(best)

    def share(self, f):
        total = sum(v * v for v in self.bins.values())
        close = sum(v * v for g, v in self.bins.items() if abs(g - f) <= NEAR)
        return close / total if total else 0.0


def levels(x):
    """(low, high, swing, duty) of a two-level signal.

    The duty cycle is the mean level between low and high, so it does not hang
    on a threshold; spikes still displace it, hence indicative only.
    """
    ordered = sorted(x)
    middle = (ordered[len(x) // 100] + ordered[len(x) - 1 - len(x) // 100]) / 2
    below = [v for v in ordered if v <= middle]
    above = [v for v in ordered if v > middle]
    low = below[len(below) // 2] if below else middle
    high = above[len(above) // 2] if above else middle
    swing = high - low
    duty = (sum(x) / len(x) - low) / swing if swing > 0 else 0.0
    return low, high, swing, duty


def carrier_line(raw, rate):
    """(frequency, amplitude) of the strongest line near CARRIER_NOMINAL.

    The raw samples are shifted down by the nominal frequency and averaged in
    blocks, then a DFT is evaluated 1 Hz apart around zero.
    """
    if rate < 2 * (CARRIER_NOMINAL + CARRIER_TOLERANCE):
        raise InputError("sample rate %.0f too low to see the carrier" % rate)
    mean = sum(raw) / len(raw)
    step = cmath.exp(-2j * math.pi * CARRIER_NOMINAL / rate)
    shifted, phase = [], 1 + 0j
    for v in raw:
        shifted.append((v - mean) * phase)
        phase *= step
    blocks = [sum(shifted[i:i + CARRIER_BLOCK])
              for i in range(0, len(shifted) - CARRIER_BLOCK + 1, CARRIER_BLOCK)]
    count = len(blocks) * CARRIER_BLOCK
    best = (0, 0.0)
    for offset in range(-CARRIER_TOLERANCE, CARRIER_TOLERANCE + 1):
        step = cmath.exp(-2j * math.pi * offset * CARRIER_BLOCK / rate)
        total, phase = 0j, 1 + 0j
        for v in blocks:
            total += v * phase
            phase *= step
        amplitude = 2 * abs(total) / count
        if amplitude > best[1]:
            best = (offset, amplitude)
    return CARRIER_NOMINAL + best[0], best[1]


def judge_segment(raw, rate, block, args):
    """Print the measurements of one segment and return its problems."""
    low, high, swing, duty = levels(raw)
    sp = Spectrum(raw, rate, block)
    peak, strongest = sp.peak()
    share = sp.share(args.expect)
    print("  low=%.4f high=%.4f swing=%.4f duty=%.3f (indicative) min=%.4f max=%.4f" % (
        low, high, swing, duty, min(raw), max(raw)))
    carrier_hz, carrier = carrier_line(raw, rate)
    ratio = carrier / swing if swing > 0 else 0.0
    print("  carrier %d Hz amplitude %.5f (%.2f of swing)" % (carrier_hz, carrier, ratio))
    print("  strongest line %d Hz amplitude %.5f; share at %d Hz %.3f"
          % (peak, strongest, args.expect, share))
    depth = {}
    for f in [args.expect] + args.also:
        amplitude = sp.near(f)
        depth[f] = amplitude / swing if swing > 0 else 0.0
        print("  at %d Hz: amplitude %.5f depth %.4f" % (f, amplitude, depth[f]))

    problems = []
    if swing < MIN_SWING or not DUTY_RANGE[0] <= duty <= DUTY_RANGE[1]:
        problems.append("pin not switching: swing=%.4f (min %.2f) duty=%.3f (%.1f..%.1f)"
                        % ((swing, MIN_SWING, duty) + DUTY_RANGE))
    elif not ratio >= CARRIER_MIN_RATIO:
        problems.append("no carrier: %.5f at %d Hz is %.3f of the swing, need %.2f"
                        % (carrier, carrier_hz, ratio, CARRIER_MIN_RATIO))
    elif args.expect_absent:
        for f in depth:
            if not depth[f] < args.max_depth_absent:
                problems.append("tone present at %d Hz: depth %.4f, ceiling %.4f"
                                % (f, depth[f], args.max_depth_absent))
    else:
        if abs(peak - args.expect) > NEAR:
            problems.append("strongest line is %d Hz, expected %d Hz" % (peak, args.expect))
        elif not share >= args.min_share:
            problems.append("share %.3f at %d Hz below %.3f" % (share, args.expect,
                                                                args.min_share))
        if not depth[args.expect] >= args.min_depth:
            problems.append("depth %.4f at %d Hz below min depth %.4f"
                            % (depth[args.expect], args.expect, args.min_depth))
    return problems


def check(args):
    values, rate, rounded = load(args.csv, args.channel, args.rate)
    print("capture %s channel %s rate %.0f Hz, %d samples"
          % (os.path.basename(args.csv), args.channel, rate, len(values)))
    if rounded != len(values):
        raise InputError("%d 'CHn:' lines but %d plain samples: incomplete file"
                         % (rounded, len(values)))
    block = max(1, int(round(rate / TARGET_RATE)))
    decimated = rate / block
    if decimated != int(decimated) or decimated < 2 * BAND[1]:
        raise InputError("unsupported sample rate %.0f" % rate)
    size = int(rate * SEGMENT_SECONDS)
    count = max(0, len(values) - SKIP) // size
    if count != args.segments:
        raise InputError("capture holds %d complete segment(s), expected %d: %d samples"
                         % (count, args.segments, len(values)))
    print("skipped %d; %d segment(s) of %.1f s; %d samples ignored at the end; "
          "averaged by %d to %.0f Hz" % (SKIP, count, SEGMENT_SECONDS,
                                        len(values) - SKIP - count * size, block, decimated))
    print("mode: %s" % ("absent" if args.expect_absent else "tone expected"))
    print("carrier alias lines in the band: %s" % ", ".join(
        "%d Hz (harmonic %d)" % item for item in sorted(alias_lines().items())))
    print("amplitudes corrected for the %d-sample average: x %.4f at %d Hz" % (
        block, block * math.sin(math.pi * args.expect / rate)
        / math.sin(math.pi * args.expect * block / rate), args.expect))
    problems = []
    for i in range(count):
        print("segment %d" % (i + 1))
        start = SKIP + i * size
        problems += ["segment %d: %s" % (i + 1, p)
                     for p in judge_segment(values[start:start + size], rate, block, args)]
    for problem in problems:
        print(problem)
    print("%s: %s" % ("tone absent" if args.expect_absent else "tone on the pin",
                      "FAIL" if problems else "PASS"))
    return 1 if problems else 0


def band_frequency(text):
    value = int(text)
    if not BAND[0] <= value <= BAND[1]:
        raise argparse.ArgumentTypeError("%d Hz is outside the analysed band %d..%d Hz"
                                         % ((value,) + BAND))
    for line in alias_lines():
        if abs(value - line) < ALIAS_GUARD:
            raise argparse.ArgumentTypeError("%d Hz is within %d Hz of the carrier alias line "
                                             "at %d Hz" % (value, ALIAS_GUARD, line))
    return value


def positive(text):
    value = float(text)
    if not (math.isfinite(value) and value > 0):
        raise argparse.ArgumentTypeError("%s is not a finite positive number" % text)
    return value


def segment_count(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("at least one segment")
    return value


# Synthetic captures for the self-test.
FS = 1000000
CARRIER = CARRIER_MEASURED
SINE_DEPTH = 0.22  # depth measured for a sine at half of full scale


def mqs(count, tone=0.0, depth=0.0, carrier=CARRIER, until=None):
    """Two-level carrier whose duty cycle follows the tone."""
    out = []
    for n in range(count):
        t = n / FS
        duty = 0.5
        if until is None or n < until:
            duty += depth * math.sin(2 * math.pi * tone * t)
        out.append(0.48 if (carrier * t) % 1.0 < duty else 0.11)
    return out


def write_capture(path, *columns):
    names = ["CH%d" % (i + 1) for i in range(len(columns))]
    with open(path, "w", encoding="utf-8") as out:
        out.write("; CSV generated by self-test\n; Channels (%d/2): %s\n; Samplerate: 1 MHz\n"
                  % (len(columns), ", ".join(names)))
        out.write("".join("CH1: %.2f V\n" % v for v in columns[0]))
        out.write(",".join("V" for _ in columns) + "\n")
        out.write("".join(",".join("%g" % v for v in row) + "\n" for row in zip(*columns)))
    return path


def self_test():
    failures = []
    one = SKIP + FS // 2  # samples for one segment

    def case(name, argv, code, *reasons):
        captured = io.StringIO()
        if "--segments" not in argv:  # most synthetic captures hold one
            argv = argv + ["--segments", "1"]
        with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
            try:
                got = run(argv)
            except SystemExit as stop:  # argparse
                got = stop.code
        text = captured.getvalue()
        missing = [r for r in reasons if r not in text]
        ok = got == code and not missing
        shown = next((ln for ln in text.splitlines() if reasons and reasons[0] in ln), "")
        print("self-test %-36s %s status %s%s" % (
            name, "ok" if ok else "WRONG", got, ": " + shown.strip()[:90] if shown else ""))
        if not ok:
            failures.append(name)
            print(text)

    def near_depth(path, f):
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured):
            run([path, "--expect", str(f), "--segments", "1"])
        return float(re.search(r"at %d Hz: amplitude [\d.]+ depth ([\d.]+)" % f,
                               captured.getvalue()).group(1))

    with tempfile.TemporaryDirectory() as folder:
        def capture(name, *columns):
            return write_capture(os.path.join(folder, name), *columns)

        expect = ["--expect", "1000"]
        absent = expect + ["--expect-absent"]
        tone = capture("tone.csv", mqs(one, 1000, SINE_DEPTH))
        mute = capture("mute.csv", mqs(one))
        other = capture("other.csv", mqs(one, 1500, SINE_DEPTH))
        shifted = capture("shifted.csv", mqs(one, carrier=352800 * (1 + 233e-6)))
        flat = capture("flat.csv", [0.3] * one)
        rnd = random.Random(1)
        noise = capture("noise.csv", [0.3 + rnd.gauss(0, 0.01) for _ in range(one)])
        weak = capture("weak.csv", mqs(one, 1000, 2 * SINE_DEPTH * 0.06))
        nan = capture("nan.csv", [float("nan")] * one)
        both = capture("both.csv", mqs(one, 1000, SINE_DEPTH), mqs(one, 1500, SINE_DEPTH))
        def hz(f, n):
            return math.sin(2 * math.pi * f * n / FS)

        hum = capture("hum.csv", [0.3 + 0.2 * hz(50, n) for n in range(one)])
        loud = capture("loud.csv", [0.3 + rnd.gauss(0, 0.1) for _ in range(one)])
        sine = capture("sine.csv", [0.3 + 0.2 * hz(1000, n) for n in range(one)])
        cut = os.path.join(folder, "cut.csv")
        with open(tone, encoding="utf-8") as whole, open(cut, "w", encoding="utf-8") as out:
            out.writelines(whole.readlines()[:-7])
        half = capture("half.csv", mqs(SKIP + FS, 1000, SINE_DEPTH, until=SKIP + FS // 2))

        case("tone 1000", [tone] + expect, 0, "tone on the pin: PASS")
        case("mute", [mute] + expect, 1, "strongest line is 3144 Hz")
        case("mute, absent", [mute] + absent, 0, "tone absent: PASS")
        case("1500 only, 1000 expected", [other] + expect, 1, "strongest line is 1500 Hz")
        case("mute, carrier +233 ppm", [shifted] + expect, 1, "below min depth",
             "strongest line 1003 Hz")
        case("constant", [flat] + expect, 1, "pin not switching")
        case("constant, absent", [flat] + absent, 1, "pin not switching")
        case("noise only, absent", [noise] + absent, 1, "pin not switching")
        case("hum only, absent", [hum] + absent, 1, "no carrier")
        case("noise only 0.1 V, absent", [loud] + absent, 1, "no carrier")
        case("pure 1000 Hz sine", [sine] + expect, 1, "no carrier")
        case("halves of unequal length", [cut] + expect, 2, "incomplete file")
        case("nan", [nan] + expect, 2, "non-finite value")
        case("nan, absent", [nan] + absent, 2, "non-finite value")
        case("6 % of full scale", [weak] + expect, 1, "below min depth")
        case("6 % of full scale, absent", [weak] + absent, 1, "tone present at 1000 Hz")
        case("absent, tone at an --also", [other] + absent + ["--also", "1500"], 1,
             "tone present at 1500 Hz")
        case("two channels, CH2", [both, "--channel", "CH2", "--expect", "1500"], 0,
             "tone on the pin: PASS")
        case("CH2 of a one-channel file", [tone, "--channel", "CH2"] + expect, 2,
             "channel CH2 not in the capture")
        case("tone in first segment only", [half, "--segments", "2"] + expect, 1, "segment 2: ")
        case("one segment where two expected", [tone, "--segments", "2"] + expect, 2,
             "holds 1 complete segment(s), expected 2")
        case("contradicting --rate", [tone, "--rate", "500000"] + expect, 2, "contradicts")
        case("--expect out of band", [tone, "--expect", "17000"], 2, "outside the analysed band")
        case("--expect on an alias line", [tone, "--expect", "3150"], 2, "carrier alias line")
        case("--also on an alias line", [tone, "--also", "6300"] + expect, 2,
             "carrier alias line")
        for line in (9431, 12576, 15720):
            case("alias line %d Hz" % line, [tone, "--also", str(line)] + expect, 2,
                 "carrier alias line")
        sweep = (100, 150, 300, 450, 1000, 1500, 3000, 4500, 6000, 9000, 10000, 15000)
        margin = min(abs(f - line) for f in sweep for line in alias_lines())
        print("self-test %-36s %s closest %d Hz" % (
            "sweep clear of alias lines", "ok" if margin > ALIAS_GUARD else "WRONG", margin))
        if not margin > ALIAS_GUARD:
            failures.append("sweep clear of alias lines")
        for f in (100, 10000, 15000):
            high = capture("t%d.csv" % f, mqs(one, f, SINE_DEPTH))
            case("tone %d Hz" % f, [high, "--expect", str(f)], 0, "tone on the pin: PASS")
            depth = near_depth(high, f)
            ok = abs(depth - SINE_DEPTH) < 0.002
            print("self-test %-36s %s depth %.4f, synthesised %.4f" % (
                "depth at %d Hz" % f, "ok" if ok else "WRONG", depth, SINE_DEPTH))
            if not ok:
                failures.append("depth at %d Hz" % f)
        case("--also out of band", [tone, "--also", "50"] + expect, 2,
             "outside the analysed band")
        case("--min-depth nan", [tone, "--min-depth", "nan"] + expect, 2,
             "not a finite positive number")
        case("missing file", [os.path.join(folder, "none.csv")] + expect, 2,
             "FileNotFoundError")

    print("self-test: %s" % ("FAIL %s" % failures if failures else "PASS"))
    return 1 if failures else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("csv", nargs="?")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--rate", type=positive, help="sample rate, Hz (default: from the header)")
    ap.add_argument("--channel", choices=["CH1", "CH2"], default="CH1")
    ap.add_argument("--expect", type=band_frequency, help="tone expected on this pin, Hz")
    ap.add_argument("--also", type=band_frequency, action="append", default=[],
                    help="report this frequency too (judged with --expect-absent)")
    ap.add_argument("--min-share", type=positive, default=0.5)
    ap.add_argument("--min-depth", type=positive, default=0.1)
    ap.add_argument("--max-depth-absent", type=positive, default=0.02)
    ap.add_argument("--expect-absent", action="store_true")
    ap.add_argument("--segments", type=segment_count, default=2,
                    help="number of 0.5 s segments the capture must hold")
    args = ap.parse_args(argv)
    if args.self_test:
        return self_test()
    if args.csv is None or args.expect is None:
        ap.error("a capture and --expect, or --self-test, are required")
    return check(args)


def run(argv=None):
    """main(), with any error reported and turned into status 2."""
    try:
        return main(argv)
    except InputError as error:
        print("cannot judge: %s" % error)
        return 2
    except Exception:
        traceback.print_exc()
        return 2


if __name__ == "__main__":
    sys.exit(run())
