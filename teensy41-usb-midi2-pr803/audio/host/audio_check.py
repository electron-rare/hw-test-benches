#!/usr/bin/env python3
"""Host side of the USB audio bench. Standard library only, run with -I.

  audio_check.py gen OUT.wav                       make the tone the Mac will play
  audio_check.py serial PORT --env ENV             judge host -> board from AUD lines
  audio_check.py wav RECORDING.wav --seconds N     judge board -> host from a recording
  audio_check.py --self-test

Exit status: 0 checks passed; 1 a check failed; 2 the check could not be run
(missing port, unreadable line or file, bad arguments); 3 (wav only) transport
passed but continuity is flagged.
It never flashes the board and never plays or records audio.
"""
import argparse
import cmath
import math
import os
import re
import select
import statistics
import struct
import sys
import tempfile
import termios
import threading
import time
import traceback
import wave

CORE_SHA = "de46013b"
ENVIRONMENTS = ("midi2_audio_serial_audio", "midi_audio_serial_stock")

# Thresholds.
FREQ_TOLERANCE = 0.01   # relative error on the dominant frequency
MIN_RMS = 0.05          # of full scale; the tones are sent at 0.354 RMS
MIN_PURITY = 0.999      # below it a window is flagged (continuity)
MIN_BLOCKS = 300        # per second for an active line (44100/128 = 344.5)
MAX_XRUNS = 5           # underruns + overruns in one second; arbitrary
SPARE_LINES = 3         # at least (seconds - SPARE_LINES) AUD lines
MIN_TX_LINES = 5        # lines with tx_alt=1 wanted by --expect-tx-alt
LINE_MS = 1000          # expected step of t from one AUD line to the next
LINE_MS_TOLERANCE = 50
CREST = math.sqrt(2)    # peak / RMS of a sine
CREST_TOLERANCE = 0.05
DRAIN_SECONDS = 2.0     # discarded after opening the port
WINDOW = 8192           # samples, a power of two
HOP = WINDOW // 2       # windows overlap, so that no sample is only at an edge

AUD_KEYS = ("t", "rx_alt", "tx_alt", "graph_updates", "usb_in_updates", "rxR_blocks",
            "rxL_peak", "rxL_rms", "rxL_hz", "rxR_peak", "rxR_rms", "rxR_hz",
            "underruns", "overruns", "usb_vol", "mem_max")
AUD_LINE = re.compile("AUD " + " ".join(k + r"=(\d+(?:\.\d+)?)" for k in AUD_KEYS))
AUDID_LINE = re.compile(r'AUDID env=(\w+) core=([0-9a-f]+) built="[^"]*" fs=\d+ '
                        r"txL_hz=\d+ txR_hz=\d+ tx_amp=\d+\.\d+")


class InputError(Exception):
    """The data cannot be read, so nothing can be judged."""


def write_wav(path, freq_left, freq_right, seconds, level, rate=44100):
    if not 0.0 <= level <= 1.0:
        raise ValueError("level must be between 0 and 1")
    if seconds <= 0 or rate <= 0:
        raise ValueError("seconds and rate must be positive")
    frames = bytearray()
    for n in range(int(seconds * rate)):
        for freq in (freq_left, freq_right):
            value = level * math.sin(2.0 * math.pi * freq * n / rate)
            frames += struct.pack("<h", int(round(value * 32767)))
    with wave.open(path, "wb") as out:
        out.setnchannels(2)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(bytes(frames))


def read_wav(path):
    """(rate, [channel samples as floats in -1..1])."""
    with wave.open(path, "rb") as source:
        channels = source.getnchannels()
        width = source.getsampwidth()
        rate = source.getframerate()
        data = source.readframes(source.getnframes())
    if width not in (2, 3, 4):
        raise ValueError("unsupported sample width: %d bytes" % width)
    scale = float(1 << (8 * width - 1))
    values = [int.from_bytes(data[i:i + width], "little", signed=True) / scale
              for i in range(0, len(data) - width + 1, width)]
    return rate, [values[c::channels] for c in range(channels)]


def fft(values):
    """Radix-2 discrete Fourier transform; len(values) is a power of two."""
    n = len(values)
    if n & (n - 1):
        raise ValueError("length is not a power of two")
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
        for start in range(0, n, size):
            for k in range(half):
                a = out[start + k]
                b = out[start + k + half] * twiddles[k]
                out[start + k] = a + b
                out[start + k + half] = a - b
        size *= 2
    return out


def analyse_window(samples, rate):
    """(rms, dominant frequency in Hz, purity) of one window."""
    n = len(samples)
    mean = sum(samples) / n
    centred = [s - mean for s in samples]
    rms = math.sqrt(sum(s * s for s in centred) / n)
    if rms == 0.0:
        return 0.0, 0.0, 0.0
    spectrum = fft([s * (0.5 - 0.5 * math.cos(2.0 * math.pi * i / n))
                    for i, s in enumerate(centred)])
    power = [abs(x) ** 2 for x in spectrum[:n // 2]]
    peak = max(range(1, n // 2 - 1), key=power.__getitem__)
    offset = 0.0
    if power[peak - 1] > 0 and power[peak + 1] > 0:
        a, b, c = (math.log(power[peak + d]) for d in (-1, 0, 1))
        if a - 2 * b + c != 0:
            offset = 0.5 * (a - c) / (a - 2 * b + c)
    purity = sum(power[max(0, peak - 3):peak + 4]) / sum(power)
    return rms, (peak + offset) * rate / n, purity


def off_frequency(measured, expected):
    return abs(measured - expected) > FREQ_TOLERANCE * expected


def check_recording(path, expected, seconds, skip, newer_than=None):
    """(transport problems, flagged windows, windows judged) for a recording.

    Transport: channel count, duration, level and frequency. A channel's
    frequency is wrong if the median over its windows is off, or if a clean
    window (purity of at least MIN_PURITY) is off. Continuity: the windows whose
    purity is below MIN_PURITY, as (channel, start s, purity, Hz); a brief cut
    can move the frequency of such a window without the tone being wrong.
    """
    mtime = os.stat(path).st_mtime
    rate, channels = read_wav(path)
    duration = len(channels[0]) / rate if channels else 0.0
    print("file duration=%.3f s channels=%d rate=%d mtime=%.0f (%s)%s" % (
        duration, len(channels), rate, mtime,
        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime)),
        "" if newer_than is not None else " freshness NOT checked"))
    if newer_than is not None and mtime < newer_than:
        return ["stale recording: modified at %.0f, before %.0f" % (mtime, newer_than)], [], 0
    if len(channels) != 2:
        return ["expected 2 channels, got %d" % len(channels)], [], 0
    first = int(skip * rate)
    last = first + int(seconds * rate)
    if last - first < WINDOW or first < 0:
        raise InputError("--seconds must cover one window and --skip be positive")
    if len(channels[0]) < last:
        return ["recording too short: %.3f s, need %.3f s" % (duration, last / rate)], [], 0
    starts = list(range(first, last - WINDOW + 1, HOP))
    if starts[-1] != last - WINDOW:
        starts.append(last - WINDOW)
    problems, flagged = [], []
    for name, samples, freq in zip(("left", "right"), channels, expected):
        results = [analyse_window(samples[s:s + WINDOW], rate) for s in starts]
        print("tx %-5s windows=%d rms=%.4f..%.4f hz=%.1f..%.1f purity_min=%.5f" % (
            name, len(results), min(r[0] for r in results), max(r[0] for r in results),
            min(r[1] for r in results), max(r[1] for r in results),
            min(r[2] for r in results)))
        quiet = [(s, r) for s, r in zip(starts, results) if r[0] < MIN_RMS]
        broken = sum(not all(map(math.isfinite, r)) for r in results)
        if broken:
            problems.append("%s: non-finite result in %d windows of %d"
                            % (name, broken, len(results)))
        audible = [r[1] for r in results if r[0] >= MIN_RMS]
        median = statistics.median(audible) if audible else None
        wrong = [(s, r) for s, r in zip(starts, results)
                 if r[0] >= MIN_RMS and r[2] >= MIN_PURITY and off_frequency(r[1], freq)]
        if quiet:
            problems.append("%s: rms below %.2f in %d windows of %d, first at %.2f s"
                            % (name, MIN_RMS, len(quiet), len(results), quiet[0][0] / rate))
        if median is not None and off_frequency(median, freq):
            problems.append("%s: median frequency %.1f Hz, expected %.1f Hz"
                            % (name, median, freq))
        if wrong:
            problems.append("%s: wrong frequency in %d clean windows of %d, first at %.2f s: "
                            "%.1f Hz, expected %.1f Hz" % (
                                name, len(wrong), len(results), wrong[0][0] / rate,
                                wrong[0][1][1], freq))
        flagged += [(name, s / rate, r[2], r[1]) for s, r in zip(starts, results)
                    if r[2] < MIN_PURITY]
    return problems, flagged, len(starts)


def wav_verdict(problems, flagged, windows):
    """Print both verdicts and return the exit status."""
    code = verdict("board -> host transport", problems)
    if not windows:
        print("board -> host continuity: NOT ASSESSED")
        return code
    if flagged:
        print("board -> host continuity: FLAGGED %d window results of %d below %.3f"
              % (len(flagged), 2 * windows, MIN_PURITY))
        for name, at, purity, hz in flagged:
            print("  %s at %.2f s purity=%.5f hz=%.1f" % (name, at, purity, hz))
    else:
        print("board -> host continuity: OK, no window below %.3f" % MIN_PURITY)
    return code or (3 if flagged else 0)


def parse_line(line):
    """("AUD", fields) or ("AUDID", (env, core)); InputError otherwise."""
    if line.count("AUD") != 1:
        raise InputError("glued or foreign line: %r" % line)
    # nan compares false with every threshold and would pass as valid.
    found = re.search(r"(\w+)=[+-]?(?:nan|inf)", line, re.IGNORECASE)
    if found:
        raise InputError("non-finite value of %s in line: %r" % (found.group(1), line))
    match = AUD_LINE.fullmatch(line)
    if match:
        fields = dict(zip(AUD_KEYS, map(float, match.groups())))
        # A very long run of digits also reads as inf.
        for key, value in fields.items():
            if not math.isfinite(value):
                raise InputError("non-finite value of %s in line: %r" % (key, line))
        return "AUD", fields
    match = AUDID_LINE.fullmatch(line)
    if match:
        return "AUDID", match.groups()
    raise InputError("truncated or malformed line: %r" % line)


def read_serial(port, seconds, drain=DRAIN_SECONDS):
    """Complete lines received during `seconds`, after `drain` seconds."""
    fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        attrs = termios.tcgetattr(fd)
        attrs[0] = 0                                                 # iflag
        attrs[1] = 0                                                 # oflag
        attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL      # cflag
        attrs[3] = 0                                                 # lflag
        attrs[4] = attrs[5] = termios.B115200
        attrs[6][termios.VMIN] = 0
        attrs[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        termios.tcflush(fd, termios.TCIFLUSH)

        def receive(duration):
            received = bytearray()
            deadline = time.monotonic() + duration
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    return received
                if select.select([fd], [], [], left)[0]:
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        raise OSError("serial port closed while reading")
                    received += chunk

        drained = receive(drain)
        received = receive(seconds)
    finally:
        os.close(fd)
    lines = received.decode("ascii", "replace").split("\n")
    # The end of a line begun during the drain.
    if drained and not drained.endswith(b"\n"):
        lines = lines[1:]
    # What follows the last newline is incomplete.
    return lines[:-1]


def check_lines(lines, expected, env, seconds, expect_tx_alt=None):
    """Problems found in the serial lines; [] means passed."""
    records, identities = [], []
    for line in (line.strip() for line in lines):
        if not line:
            continue
        kind, value = parse_line(line)
        (records if kind == "AUD" else identities).append(value)
    if not records:
        return ["no AUD line read"]
    problems = []
    if not identities:
        problems.append("no AUDID line read")
    for found_env, core in identities:
        if (found_env, core) != (env, CORE_SHA):
            problems.append("unexpected firmware: env=%s core=%s, expected env=%s core=%s"
                            % (found_env, core, env, CORE_SHA))
            break
    needed = seconds - SPARE_LINES
    print("rx lines=%d needed=%.0f" % (len(records), needed))
    if len(records) < needed:
        problems.append("only %d AUD lines, need %.0f" % (len(records), needed))

    for before, after in zip(records, records[1:]):
        step = after["t"] - before["t"]
        if step < 0:
            problems.append("t went back from %.0f to %.0f: the board restarted"
                            % (before["t"], after["t"]))
        elif abs(step - LINE_MS) > LINE_MS_TOLERANCE:
            problems.append("t step of %.0f ms at t=%.0f, expected %d +/- %d"
                            % (step, after["t"], LINE_MS, LINE_MS_TOLERANCE))

    def every(label, bad):
        found = [r for r in records if bad(r)]
        if found:
            problems.append("%s on %d lines of %d, first at t=%.0f"
                            % (label, len(found), len(records), found[0]["t"]))

    every("no stream (blocks below %d)" % MIN_BLOCKS,
          lambda r: min(r["usb_in_updates"], r["rxR_blocks"]) < MIN_BLOCKS)
    every("rx_alt is not 1", lambda r: r["rx_alt"] != 1)
    for channel, freq in zip(("L", "R"), expected):
        key = "rx%s_" % channel
        rms = [r[key + "rms"] for r in records]
        hz = [r[key + "hz"] for r in records]
        print("rx %s rms=%.4f..%.4f hz=%.1f..%.1f" % (
            channel, min(rms), max(rms), min(hz), max(hz)))
        every("%s: rms below %.2f" % (channel, MIN_RMS),
              lambda r: r[key + "rms"] < MIN_RMS)
        every("%s: wrong frequency (expected %.1f Hz)" % (channel, freq),
              lambda r: r[key + "rms"] >= MIN_RMS and off_frequency(r[key + "hz"], freq))
        every("%s: peak/rms not %.3f +/- %.2f" % (channel, CREST, CREST_TOLERANCE),
              lambda r: r[key + "rms"] >= MIN_RMS
              and abs(r[key + "peak"] / r[key + "rms"] - CREST) > CREST_TOLERANCE)
    xruns = [r["underruns"] + r["overruns"] for r in records]
    print("rx underruns total=%.0f overruns total=%.0f worst second=%.0f "
          "(limit %d per second, arbitrary) usb_vol=%.3f" % (
              sum(r["underruns"] for r in records), sum(r["overruns"] for r in records),
              max(xruns), MAX_XRUNS, records[-1]["usb_vol"]))
    every("more than %d underruns/overruns in one second" % MAX_XRUNS,
          lambda r: r["underruns"] + r["overruns"] > MAX_XRUNS)
    streaming = sum(r["tx_alt"] == 1 for r in records)
    print("tx_alt=1 on %d lines of %d" % (streaming, len(records)))
    if expect_tx_alt is not None:
        seen = sum(r["tx_alt"] == expect_tx_alt for r in records)
        if seen < MIN_TX_LINES:
            problems.append("tx_alt=%d on only %d lines, need %d"
                            % (expect_tx_alt, seen, MIN_TX_LINES))
    return problems


def verdict(direction, problems):
    for problem in problems:
        print("  " + problem)
    print("%s: %s" % (direction, "FAIL" if problems else "PASS"))
    return 1 if problems else 0


def aud_line(second, blocks=344, rms=(0.3536, 0.3536), hz=(1000.0, 1500.0), crest=1.414,
             under=0, rx_alt=1, tx_alt=0, t=None):
    return ("AUD t=%d rx_alt=%d tx_alt=%d graph_updates=344 usb_in_updates=%d rxR_blocks=%d "
            "rxL_peak=%.4f rxL_rms=%.4f rxL_hz=%.1f rxR_peak=%.4f rxR_rms=%.4f rxR_hz=%.1f "
            "underruns=%d overruns=0 usb_vol=1.000 mem_max=60"
            % (1000 * (second + 1) if t is None else t, rx_alt, tx_alt, blocks, blocks,
               rms[0] * crest, rms[0], hz[0], rms[1] * crest, rms[1], hz[1], under))


def identity_line(env):
    return ('AUDID env=%s core=%s built="Jan  1 2000 00:00:00" fs=44100 '
            "txL_hz=440 txR_hz=880 tx_amp=0.50" % (env, CORE_SHA))


def patch_wav(source, target, at, count):
    """Copy a 16-bit stereo WAV with `count` frames zeroed from frame `at`."""
    with wave.open(source, "rb") as reader:
        params = reader.getparams()
        data = bytearray(reader.readframes(reader.getnframes()))
    for start in at:
        data[4 * start:4 * (start + count)] = bytes(4 * count)
    with wave.open(target, "wb") as writer:
        writer.setparams(params)
        writer.writeframes(bytes(data))


def jump_wav(source, target, at, count):
    """Copy a 16-bit stereo WAV whose left channel skips `count` frames at `at`."""
    with wave.open(source, "rb") as reader:
        params = reader.getparams()
        original = reader.readframes(reader.getnframes())
    data = bytearray(original)
    for frame in range(at, len(data) // 4 - count):
        data[4 * frame:4 * frame + 2] = original[4 * (frame + count):4 * (frame + count) + 2]
    with wave.open(target, "wb") as writer:
        writer.setparams(params)
        writer.writeframes(bytes(data))


def splice_wav(source, other, target, at, count):
    """Copy `source` with `count` frames from frame `at` taken from `other`."""
    with wave.open(source, "rb") as reader:
        params = reader.getparams()
        data = bytearray(reader.readframes(reader.getnframes()))
    with wave.open(other, "rb") as reader:
        data[4 * at:4 * (at + count)] = reader.readframes(reader.getnframes())[4 * at:4 * (at + count)]
    with wave.open(target, "wb") as writer:
        writer.setparams(params)
        writer.writeframes(bytes(data))


def write_all(fd, data):
    while data:
        data = data[os.write(fd, data):]


def self_test():
    failures = []

    def report(name, ok, detail):
        print("self-test %-34s %s (%s)" % (name, "ok" if ok else "WRONG", detail))
        if not ok:
            failures.append(name)

    def expect(name, problems, reason=None):
        """reason None: must be accepted; else rejected with that message."""
        if reason is None:
            report(name, not problems, problems[0] if problems else "accepted")
        else:
            found = [p for p in problems if reason in p]
            report(name, bool(found), "rejected: " + found[0] if found else
                   "expected %r, got %s" % (reason, problems or "acceptance"))

    def unreadable(name, action, reason):
        try:
            action()
        except InputError as error:
            report(name, reason in str(error), "unreadable: %s" % str(error)[:60])
        else:
            report(name, False, "was read")

    env, other = ENVIRONMENTS
    tones = (1000.0, 1500.0)
    identity = identity_line(env)

    def lines(count=14, change=(), **fields):
        """Good capture; `fields` apply to the seconds in `change`, or all."""
        return [identity] + [aud_line(i, **(fields if not change or i in change else {}))
                             for i in range(count)]

    def judge(captured, **options):
        return check_lines(captured, tones, env, 14, **options)

    silent = dict(rms=(0.0, 0.0), hz=(0.0, 0.0))
    expect("aud: right tones", judge(lines()))
    expect("aud: silent stream", judge(lines(**silent)), "L: rms below")
    expect("aud: no stream", judge(lines(blocks=0, **silent)), "no stream")
    expect("aud: wrong frequency", judge(lines(hz=(440.0, 1500.0))), "L: wrong frequency")
    expect("aud: right channel wrong", judge(lines(hz=(1000.0, 880.0))), "R: wrong frequency")
    expect("aud: right channel mute",
           judge(lines(rms=(0.3536, 0.0), hz=(1000.0, 0.0))), "R: rms below")
    expect("aud: channels swapped", judge(lines(hz=(1500.0, 1000.0))), "L: wrong frequency")
    expect("aud: wrong environment",
           judge([identity_line(other)] + lines()[1:]), "unexpected firmware")
    expect("aud: no AUDID", judge(lines()[1:]), "no AUDID")
    expect("aud: too many underruns",
           judge(lines(change=(6,), under=6)), "underruns/overruns")
    expect("aud: stream dies after 5 s",
           judge(lines(change=range(5, 14), blocks=0, **silent)), "no stream")
    expect("aud: 2 s gap after 1st second",
           judge(lines(change=(1, 2), blocks=0, **silent)), "on 2 lines of 14")
    expect("aud: t goes back",
           judge(lines(change=(7,), t=500)), "t went back")
    expect("aud: lines lost", judge(lines()[:5] + lines()[7:]), "t step")
    expect("aud: too few lines", judge(lines(count=8)), "only 8 AUD lines")
    expect("aud: rx_alt 0", judge(lines(change=(3,), rx_alt=0)), "rx_alt is not 1")
    expect("aud: not a sine", judge(lines(crest=1.2)), "peak/rms")
    expect("aud: tx_alt wanted, never seen", judge(lines(), expect_tx_alt=1), "only 0 lines")
    expect("aud: tx_alt on 4 lines",
           judge(lines(change=range(4, 8), tx_alt=1), expect_tx_alt=1), "only 4 lines, need 5")
    expect("aud: tx_alt on 5 lines",
           judge(lines(change=range(4, 9), tx_alt=1), expect_tx_alt=1))
    expect("aud: no line", judge([identity]), "no AUD line")
    for key, text in (("rxL_hz", "nan"), ("rxR_rms", "inf"), ("rxL_rms", "9" * 400)):
        broken = lines()
        broken[3] = re.sub(key + r"=\S+", key + "=" + text, broken[3])
        unreadable("aud: %s=%s" % (key, text[:8]), lambda: judge(broken),
                   "non-finite value of " + key)
    glued = lines()
    glued[3] += glued[4]
    unreadable("aud: two lines glued", lambda: judge(glued), "glued")
    unreadable("aud: truncated line",
               lambda: judge(lines()[:3] + [lines()[3][:90]] + lines()[4:]), "truncated")

    with tempfile.TemporaryDirectory() as folder:
        def path(name):
            return os.path.join(folder, name)

        def tone(name, left, right, seconds=3.5, level=0.5):
            write_wav(path(name), left, right, seconds, level)
            return path(name)

        def record(name, source, reason=None, flagged=False, **options):
            problems, windows_flagged, windows = check_recording(
                source, (440.0, 880.0), 3.0, 0.2, **options)
            expect(name, problems, reason)
            if reason is None:
                report(name + " / continuity", bool(windows_flagged) == flagged,
                       "%d flagged of %d" % (len(windows_flagged), 2 * windows))
            return path

        good = tone("good.wav", 440, 880)
        record("wav: right tones", good)
        record("wav: silence", tone("a.wav", 440, 880, level=0.0), "rms below")
        record("wav: wrong frequency", tone("b.wav", 523, 880), "left: wrong frequency")
        record("wav: right channel wrong", tone("c.wav", 440, 660), "right: wrong frequency")
        record("wav: channels swapped", tone("d.wav", 880, 440), "left: wrong frequency")
        record("wav: too short", tone("e.wav", 440, 880, seconds=2.0), "too short")
        record("wav: stale file", good, "stale", newer_than=time.time() + 60)
        with wave.open(path("mono.wav"), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(44100)
            out.writeframes(bytes(2 * 44100 * 4))
        record("wav: mono", path("mono.wav"), "expected 2 channels")
        first = int(0.2 * 44100)
        inside = [first + n * WINDOW + WINDOW // 2 for n in range(16)]
        patch_wav(good, path("gaps.wav"), inside, 128)
        record("wav: 128 zeros per window", path("gaps.wav"), flagged=True)
        patch_wav(good, path("edge.wav"), [first + 4 * WINDOW - 64], 128)
        record("wav: 128 zeros on a window edge", path("edge.wav"), flagged=True)

        jump_wav(good, path("jump.wav"), first + 4 * WINDOW + WINDOW // 2, 45)
        problems, windows_flagged, _ = check_recording(
            path("jump.wav"), (440.0, 880.0), 3.0, 0.2)
        expect("wav: one 45-sample jump, transport", problems)
        moved = [w for w in windows_flagged if off_frequency(w[3], 440.0)]
        report("wav: one 45-sample jump, flagged", bool(moved),
               "%d flagged, %d of them off 440 Hz" % (len(windows_flagged), len(moved)))
        splice_wav(good, path("b.wav"), path("splice.wav"), first + 4 * WINDOW, WINDOW)
        record("wav: one clean wrong stretch", path("splice.wav"), "clean windows")
        patch_wav(path("b.wav"), path("impure.wav"),
                  [first + n * HOP + HOP // 2 for n in range(32)], 128)
        record("wav: wrong and impure everywhere", path("impure.wav"), "left: median frequency")

        global analyse_window
        real = analyse_window
        try:
            for index, what in enumerate(("rms", "frequency", "purity")):
                analyse_window = lambda samples, rate: tuple(
                    float("nan") if i == index else v
                    for i, v in enumerate(real(samples, rate)))
                record("wav: non-finite " + what, good, "non-finite result")
        finally:
            analyse_window = real

        with open(path("junk.wav"), "wb") as out:
            out.write(b"not a wav file")
        for name, argv, code in (
                ("exit: good wav", ["wav", good, "--seconds", "3", "--skip", "0.2"], 0),
                ("exit: failed wav", ["wav", path("a.wav"), "--seconds", "3"], 1),
                ("exit: wrong frequency everywhere",
                 ["wav", path("b.wav"), "--seconds", "2.5"], 1),
                ("exit: one 45-sample jump",
                 ["wav", path("jump.wav"), "--seconds", "3", "--skip", "0.2"], 3),
                ("exit: newer-than nan",
                 ["wav", good, "--seconds", "2.5", "--newer-than", "nan"], 2),
                ("exit: unreadable wav", ["wav", path("junk.wav"), "--seconds", "3"], 2),
                ("exit: missing port",
                 ["serial", path("no-port"), "--env", env], 2),
                ("exit: flagged continuity",
                 ["wav", path("gaps.wav"), "--seconds", "3", "--skip", "0.2"], 3)):
            print("--- %s (its output follows)" % name)
            got = run(argv)
            report(name, got == code, "status %d, expected %d" % (got, code))

    # The serial reader, on a pseudo-terminal. The first write falls in the
    # drain and must be discarded, including the line it leaves unfinished.
    for name, sent, reason in (("pty: right tones", lines(), None),
                               ("pty: no AUD line", [identity], "no AUD line")):
        master, slave = os.openpty()
        try:
            stale = (identity_line(other) + "\nAUD t=1 rx_").encode("ascii")
            data = ("alt=0\n" + "".join(line + "\n" for line in sent)).encode("ascii")
            writers = [threading.Timer(0.2, write_all, (master, stale)),
                       threading.Timer(0.8, write_all, (master, data))]
            for writer in writers:
                writer.start()
            received = read_serial(os.ttyname(slave), 1.0, drain=0.5)
            for writer in writers:
                writer.join()
        finally:
            os.close(master)
            os.close(slave)
        expect(name, judge(received), reason)

    print("self-test: %s" % ("FAIL %s" % failures if failures else "PASS"))
    return 1 if failures else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--self-test", action="store_true")
    commands = parser.add_subparsers(dest="command")
    gen = commands.add_parser("gen")
    gen.add_argument("output")
    gen.add_argument("--seconds", type=float, default=20.0)
    gen.add_argument("--level", type=float, default=0.5, help="peak, 0..1")
    serial = commands.add_parser("serial")
    serial.add_argument("port")
    serial.add_argument("--env", required=True, choices=ENVIRONMENTS,
                        help="firmware that must be running")
    serial.add_argument("--seconds", type=float, default=14.0,
                        help="capture time after the %.0f s drain" % DRAIN_SECONDS)
    serial.add_argument("--expect-tx-alt", type=int, choices=[1],
                        help="fail unless tx_alt=1 is seen (host recording)")
    serial.add_argument("--log", help="write the received lines to this file")
    recording = commands.add_parser("wav")
    recording.add_argument("recording")
    recording.add_argument("--seconds", type=float, required=True,
                           help="duration to judge, after --skip")
    recording.add_argument("--skip", type=float, default=0.5,
                           help="seconds ignored at the start")
    recording.add_argument("--newer-than", type=float,
                           help="epoch time; refuse an older file")
    # Host -> board and board -> host use different tones on purpose.
    for sub, left, right in ((gen, 1000.0, 1500.0), (serial, 1000.0, 1500.0),
                             (recording, 440.0, 880.0)):
        sub.add_argument("--freq-left", type=float, default=left)
        sub.add_argument("--freq-right", type=float, default=right)
    args = parser.parse_args(argv)
    # nan compares false with everything, which would switch a check off.
    for name, value in vars(args).items():
        if isinstance(value, float) and not math.isfinite(value):
            raise InputError("--%s must be a finite number" % name.replace("_", "-"))

    if args.self_test:
        return self_test()
    if args.command is None:
        parser.error("a command or --self-test is required")
    tones = (args.freq_left, args.freq_right)
    if args.command == "gen":
        write_wav(args.output, tones[0], tones[1], args.seconds, args.level)
        print("wrote %s: %.0f/%.0f Hz, %.1f s, peak %.2f"
              % (os.path.basename(args.output), tones[0], tones[1], args.seconds, args.level))
        return 0
    if args.command == "serial":
        if args.seconds < SPARE_LINES + 3:
            parser.error("--seconds must be at least %d" % (SPARE_LINES + 3))
        lines = read_serial(args.port, args.seconds)
        if args.log:
            with open(args.log, "w") as out:
                out.write("".join(line.rstrip("\r") + "\n" for line in lines))
        problems = check_lines(lines, tones, args.env, args.seconds, args.expect_tx_alt)
        print("host -> board continuity is not judged; see underrun and overrun totals")
        return verdict("host -> board", problems)
    return wav_verdict(*check_recording(
        args.recording, tones, args.seconds, args.skip, args.newer_than))


def run(argv=None):
    """main(), with any error reported and turned into status 2."""
    try:
        return main(argv)
    except Exception:
        traceback.print_exc()
        return 2


if __name__ == "__main__":
    sys.exit(run())
