#!/usr/bin/env python3
"""Runs a series of scope captures of the two MQS pins and judges them.

  run_scope.py --port PORT --env ENV --audio-index N --outdir DIR
               --plan four|sweep [--repeat R] [--dry-run]
  run_scope.py --rejudge DIR
  run_scope.py --self-test

For each condition: start the playback (ffmpeg, to the output device N), wait
3 s, read the serial port in the background (audio_check.py), wait 4 s, capture
both pins (sigrok-cli), wait for the serial reading to end, stop the playback,
wait 2 s. Then every capture is judged by scope_check.py and RESULTS.tsv is
written. CH1 is wired to pin 12 (left), CH2 to pin 10 (right).

The exit status of "audio_check.py serial" is recorded and not used: it judges
a 1000/1500 Hz tone and fails by construction on anything else. What counts is
its log: every AUDID line (env and core), and every AUD line, at least 4.

If the series stops, what was captured is still judged and the status is 2; after
an interrupt (Ctrl-C, SIGTERM) nothing is judged: use --rejudge. It judges an
existing directory without capturing, into rejudge-*.out and
RESULTS-rejudge.tsv, and overwrites nothing.

Exit status: 0 every judgment passed; 1 a judgment failed (the series is still
completed); 2 the series or a judgment could not be run. The series stops at the
first ffmpeg or sigrok-cli failure. Nothing is deleted.
Standard library only, run with python3 -I. It never flashes the board.
"""
import argparse
import contextlib
import datetime
import importlib.util
import io
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback

sys.dont_write_bytecode = True

HOST = os.path.dirname(os.path.abspath(__file__))
ENVIRONMENTS = ("midi2_audio_serial_audio", "midi_audio_serial_stock")
PLANS = {
    "four": ["noplay", "zeros", (1000, 1500), (1100, 1650)],
    "sweep": ["noplay", (100, 150), (300, 450), (1000, 1500), (3000, 4500),
              (6000, 9000), (10000, 15000), "zeros"],
}
TONE_SECONDS = 30
SERIAL_SECONDS = 7
SAMPLES = 1000000
SEGMENTS = 2            # 0.5 s segments such a capture must hold
MIN_LINES = 4           # AUD lines read during a condition
BEFORE_SERIAL, BEFORE_CAPTURE, AFTER_STOP = 3.0, 4.0, 2.0
TIMEOUT = 120           # s, for any single tool
TONE_RMS = 0.3536       # a sine of peak 0.5, whatever its frequency
RMS_TOLERANCE = 0.002
MIN_BLOCKS = 300        # per second while a stream is running


class RunError(Exception):
    """The series cannot go on."""


def default_tools():
    return {"audio_check": [sys.executable, "-I", os.path.join(HOST, "audio_check.py")],
            "scope_check": [sys.executable, "-I", os.path.join(HOST, "scope_check.py")],
            "ffmpeg": ["ffmpeg"], "sigrok": ["sigrok-cli"]}


def host_module(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HOST, name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_plan(plan):
    """Refuse a test frequency outside the analysed band or on an alias line."""
    scope = host_module("scope_check")
    for entry in plan:
        if isinstance(entry, tuple):
            for f in entry:
                try:
                    scope.band_frequency(str(f))
                except argparse.ArgumentTypeError as error:
                    raise RunError("plan refused: %s" % error)


def conditions(plan, repeat):
    """[(name, None | "zeros" | (left, right))] in the order of the series."""
    out = []
    for turn in range(1, repeat + 1):
        for entry in plan:
            prefix = "r%d-" % turn if repeat > 1 else ""
            if isinstance(entry, tuple):
                out.append((prefix + "tone%d" % entry[0], entry))
            else:
                out.append((prefix + entry, None if entry == "noplay" else entry))
    return out


def wav_name(signal):
    if signal is None:
        return None
    return "zeros.wav" if signal == "zeros" else "tone-%d-%d.wav" % signal


class Commands:
    def __init__(self, tools, args):
        self.tools, self.args = tools, args

    def path(self, name):
        return os.path.join(self.args.outdir, name)

    def gen(self, signal):
        extra = (["--level", "0"] if signal == "zeros" else
                 ["--freq-left", str(signal[0]), "--freq-right", str(signal[1])])
        return self.tools["audio_check"] + ["gen", self.path(wav_name(signal)),
                                            "--seconds", str(TONE_SECONDS)] + extra

    def play(self, signal):
        return self.tools["ffmpeg"] + [
            "-nostdin", "-hide_banner", "-loglevel", "error", "-re",
            "-i", self.path(wav_name(signal)), "-f", "audiotoolbox",
            "-audio_device_index", str(self.args.audio_index), "-"]

    def serial(self, name):
        return self.tools["audio_check"] + [
            "serial", self.args.port, "--env", self.args.env,
            "--seconds", str(SERIAL_SECONDS), "--log", self.path("serial-%s.log" % name)]

    def capture(self, name):
        return self.tools["sigrok"] + [
            "-d", "hantek-6xxx", "-c", "samplerate=1m", "--samples", str(SAMPLES),
            "-C", "CH1,CH2", "-O", "csv", "-o", self.path("scope-%s.csv" % name)]

    def judgments(self, name, signal, plan, prefix="judge"):
        """[(channel, expected, output file, command)] for one capture."""
        base = self.tools["scope_check"] + [self.path("scope-%s.csv" % name),
                                            "--segments", str(SEGMENTS)]
        out = []
        for index, channel in enumerate(("CH1", "CH2")):
            if isinstance(signal, tuple):
                own, other = signal[index], signal[1 - index]
                kinds = [("present", "present %d" % own,
                          ["--expect", str(own), "--also", str(other)]),
                         ("absent", "absent %d" % other,
                          ["--expect", str(other), "--expect-absent"])]
            else:
                every = sorted({f for e in plan if isinstance(e, tuple) for f in e})
                options = ["--expect", str(every[0])]
                for f in every[1:]:
                    options += ["--also", str(f)]
                kinds = [("absent", "absent " + ",".join(map(str, every)),
                          options + ["--expect-absent"])]
            for kind, expected, options in kinds:
                out.append((channel, expected,
                            self.path("%s-%s-%s-%s.out" % (prefix, name, channel, kind)),
                            base + ["--channel", channel] + options))
        return out


def dry_run(commands, series, plan):
    def show(command, note=""):
        print(shlex.join(command) + note)

    for signal in {wav_name(s): s for _, s in series if s is not None}.values():
        show(commands.gen(signal))
    show(commands.serial("preflight"))
    for name, signal in series:
        print("# %s" % name)
        if signal is not None:
            show(commands.play(signal), "  &   # log: play-%s.log" % name)
        print("sleep %g" % BEFORE_SERIAL)
        show(commands.serial(name), "  > serial-%s.out &" % name)
        print("sleep %g" % BEFORE_CAPTURE)
        show(commands.capture(name))
        print("wait   # serial reading%s" % ("" if signal is None else ", then stop ffmpeg by pid"))
        print("sleep %g" % AFTER_STOP)
    print("# judgments")
    for name, signal in series:
        for _, _, out, command in commands.judgments(name, signal, plan):
            show(command, "  > %s" % os.path.basename(out))


def tool(command, label, **streams):
    done = subprocess.run(command, stdin=subprocess.DEVNULL, timeout=TIMEOUT, **streams)
    if done.returncode != 0:
        raise RunError("%s exit status %d" % (label, done.returncode))


def read_log(path, env):
    """Fields of every AUD line of a serial log, after checking AUDID."""
    if not os.path.isfile(path):
        raise RunError("no serial log %s: the port was not read" % os.path.basename(path))
    with open(path, encoding="utf-8", errors="replace") as source:
        lines = source.read().splitlines()
    core = host_module("audio_check").CORE_SHA
    found = [re.match(r"AUDID env=(\S+) core=(\S+)", line)
             for line in lines if line.startswith("AUDID ")]
    if not found or not all(found):
        raise RunError("no readable AUDID line in %s" % os.path.basename(path))
    for match in found:
        if match.group(1) != env:
            raise RunError("the board runs env=%s, asked env=%s" % (match.group(1), env))
        if match.group(2) != core:
            raise RunError("the board runs core=%s, expected core=%s" % (match.group(2), core))
    records = [dict(re.findall(r"(\w+)=(\S+)", line)) for line in lines if line.startswith("AUD ")]
    if not records:
        raise RunError("no AUD line in %s" % os.path.basename(path))
    return records


def stop(process):
    """Stop a process started here; its exit status."""
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    return process.returncode


def capture_condition(commands, name, signal, note, delays, captured):
    """One condition; its name is added to `captured` once the capture exists."""
    before_serial, before_capture, after_stop = delays
    player = serial = None
    note("start %s (%s)" % (name, wav_name(signal) or "none"))
    with open(commands.path("play-%s.log" % name), "w") as play_log, \
            open(commands.path("serial-%s.out" % name), "w") as serial_out, \
            open(commands.path("scope-%s.err" % name), "w") as scope_err:
        def playing():
            if player is not None and player.poll() is not None:
                raise RunError("ffmpeg ended during %s with exit status %d (see play-%s.log)"
                               % (name, player.returncode, name))
        try:
            if signal is not None:
                player = subprocess.Popen(commands.play(signal), stdin=subprocess.DEVNULL,
                                          stdout=play_log, stderr=subprocess.STDOUT)
            time.sleep(before_serial)
            playing()
            serial = subprocess.Popen(commands.serial(name), stdin=subprocess.DEVNULL,
                                      stdout=serial_out, stderr=subprocess.STDOUT)
            time.sleep(before_capture)
            playing()
            tool(commands.capture(name), "sigrok-cli", stdout=scope_err, stderr=scope_err)
            capture = commands.path("scope-%s.csv" % name)
            if not os.path.isfile(capture) or not os.path.getsize(capture):
                raise RunError("capture missing after sigrok-cli: %s" % os.path.basename(capture))
            captured.add(name)
            note("captured %s" % name)
            status = serial.wait(TIMEOUT)
            note("serial %s exit status %d" % (name, status))
            playing()
            if player is not None:
                note("stopped ffmpeg for %s, exit status %d" % (name, stop(player)))
        finally:
            for process in (player, serial):
                if process is not None:
                    stop(process)
    time.sleep(after_stop)


def link_row(name, signal, records):
    """RESULTS row on what the sketch says it received, over all its lines."""
    keys = ("usb_in_updates", "rxR_blocks", "rxL_rms", "rxR_rms", "rxL_hz", "rxR_hz",
            "underruns", "overruns")
    try:
        lines = [{k: float(record[k]) for k in keys} for record in records]
    except (KeyError, ValueError) as error:
        raise RunError("AUD line of %s not understood: %s" % (name, error))

    def good(line):
        rms = (line["rxL_rms"], line["rxR_rms"])
        blocks = min(line["usb_in_updates"], line["rxR_blocks"])
        if signal is None:
            return max(line["usb_in_updates"], line["rxR_blocks"]) == 0
        if signal == "zeros":
            return blocks >= MIN_BLOCKS and max(rms) < 0.001
        return blocks >= MIN_BLOCKS and all(abs(r - TONE_RMS) <= RMS_TOLERANCE for r in rms)

    expected = ("no stream" if signal is None else "stream, rms 0" if signal == "zeros"
                else "stream, rms %.4f" % TONE_RMS)
    bad = sum(not good(line) for line in lines)

    def span(key, form):
        values = [line[key] for line in lines]
        return (form + ".." + form) % (min(values), max(values))

    seen = "lines=%d bad=%d rxL_rms=%s rxR_rms=%s rxL_hz=%s rxR_hz=%s underruns=%.0f overruns=%.0f" % (
        len(lines), bad, span("rxL_rms", "%.4f"), span("rxR_rms", "%.4f"),
        span("rxL_hz", "%.1f"), span("rxR_hz", "%.1f"),
        sum(line["underruns"] for line in lines), sum(line["overruns"] for line in lines))
    return [name, "serial", expected, seen, "-", 0 if len(lines) >= MIN_LINES and not bad else 1]


def judge(channel, expected, name, out, command):
    """RESULTS row of one scope_check.py run; its full output is kept."""
    done = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          timeout=TIMEOUT)
    text = done.stdout + done.stderr
    with open(out, "w") as keep:
        keep.write(text + "status %d\n" % done.returncode)
    depths = {}
    for f, value in re.findall(r"at (\d+) Hz: amplitude [\d.]+ depth ([\d.]+)", text):
        depths.setdefault(f, []).append(value)
    carriers = re.findall(r"carrier (\d+) Hz amplitude ([\d.]+)", text)
    code = done.returncode if done.returncode in (0, 1) else 2
    if code != 2 and not (depths and len(carriers) == SEGMENTS
                          and all(len(v) == SEGMENTS for v in depths.values())):
        code = 2
    return [name, channel, expected,
            " ".join("%s:%s" % (f, "/".join(v)) for f, v in depths.items()) or "-",
            " ".join("%s:%s" % c for c in carriers) or "-", code]


def evaluate(commands, series, plan, captured, prefix, table):
    """Judge the captured conditions and write the table; the exit status."""
    rows = []
    for name, signal in series:
        if name not in captured:
            rows.append([name, "-", "not captured", "-", "-", 2])
            continue
        try:
            log = read_log(commands.path("serial-%s.log" % name), commands.args.env)
            rows.append(link_row(name, signal, log))
        except RunError as error:
            rows.append([name, "serial", str(error), "-", "-", 2])
        for channel, expected, out, command in commands.judgments(name, signal, plan, prefix):
            rows.append(judge(channel, expected, name, out, command))
            print("judged %s %s %s: %d" % (name, channel, expected, rows[-1][-1]), flush=True)
    with open(commands.path(table), "x") as results:
        results.write("condition\tchannel\texpected\tdepth_per_segment\tcarrier_hz:volt\tcode\n")
        for row in rows:
            results.write("\t".join(map(str, row)) + "\n")
    codes = [row[-1] for row in rows]
    print("%d judgments: %d passed, %d failed, %d not run" % (
        len(codes), codes.count(0), codes.count(1), codes.count(2)))
    return 2 if 2 in codes else 1 if 1 in codes else 0


def rejudge(directory, tools, plans):
    try:
        with open(os.path.join(directory, "SEQUENCE.txt")) as source:
            text = source.read()
    except OSError as error:
        raise RunError("no SEQUENCE.txt to rejudge: %s" % error)
    found = re.search(r" series plan=(\S+) repeat=(\d+) env=(\S+)", text)
    if not found or found.group(1) not in plans or found.group(3) not in ENVIRONMENTS:
        raise RunError("SEQUENCE.txt does not say which series this is")
    kept = [n for n in os.listdir(directory)
            if n.startswith("rejudge-") or n == "RESULTS-rejudge.tsv"]
    if kept:
        raise RunError("already rejudged, nothing is overwritten: %s" % sorted(kept)[0])
    plan = plans[found.group(1)]
    check_plan(plan)
    args = argparse.Namespace(outdir=directory, env=found.group(3))
    series = conditions(plan, int(found.group(2)))
    captured = {name for name, _ in series
                if os.path.isfile(os.path.join(directory, "scope-%s.csv" % name))
                and os.path.getsize(os.path.join(directory, "scope-%s.csv" % name))}
    return evaluate(Commands(tools, args), series, plan, captured, "rejudge",
                    "RESULTS-rejudge.tsv")


def series_run(args, tools, delays, plan):
    commands = Commands(tools, args)
    series = conditions(plan, args.repeat)
    check_plan(plan)
    if args.dry_run:
        dry_run(commands, series, plan)
        return 0
    if os.path.exists(args.outdir) and (not os.path.isdir(args.outdir) or os.listdir(args.outdir)):
        raise RunError("output directory exists and is not empty: %s" % args.outdir)
    for name in ("ffmpeg", "sigrok"):
        if not shutil.which(tools[name][0]):
            raise RunError("%s not found" % tools[name][0])
    os.makedirs(args.outdir, exist_ok=True)

    captured = set()
    stopped = False
    with open(commands.path("SEQUENCE.txt"), "w") as sequence:
        def note(text):
            stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            sequence.write("%s %s\n" % (stamp, text))
            sequence.flush()
            print("%s %s" % (stamp, text), flush=True)

        try:
            note("series plan=%s repeat=%d env=%s" % (args.plan, args.repeat, args.env))
            for signal_ in {wav_name(s): s for _, s in series if s is not None}.values():
                tool(commands.gen(signal_), "audio_check.py gen", stdout=subprocess.DEVNULL)
            with open(commands.path("serial-preflight.out"), "w") as out:
                status = subprocess.run(commands.serial("preflight"), stdin=subprocess.DEVNULL,
                                        stdout=out, stderr=subprocess.STDOUT,
                                        timeout=TIMEOUT).returncode
            note("preflight serial exit status %d" % status)
            read_log(commands.path("serial-preflight.log"), args.env)
            for name, signal_ in series:
                capture_condition(commands, name, signal_, note, delays, captured)
                read_log(commands.path("serial-%s.log" % name), args.env)
        except KeyboardInterrupt as error:
            note("STOPPED: %s" % (str(error) or type(error).__name__))
            print("nothing judged; to judge what was captured: run_scope.py --rejudge %s"
                  % args.outdir)
            raise
        except (RunError, OSError, subprocess.TimeoutExpired) as error:
            note("STOPPED: %s" % (str(error) or type(error).__name__))
            stopped = True
    if stopped and not captured:
        return 2
    code = evaluate(commands, series, plan, captured, "judge", "RESULTS.tsv")
    return 2 if stopped else code


def main(argv=None, tools=None, delays=(BEFORE_SERIAL, BEFORE_CAPTURE, AFTER_STOP), plans=PLANS):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--port")
    ap.add_argument("--env", choices=ENVIRONMENTS)
    ap.add_argument("--audio-index", type=int)
    ap.add_argument("--outdir")
    ap.add_argument("--plan", choices=sorted(plans))
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--rejudge", metavar="DIR", help="judge an existing series again")
    args = ap.parse_args(argv)
    if args.self_test:
        return self_test()
    if args.rejudge:
        return rejudge(args.rejudge, tools or default_tools(), plans)
    missing = [n for n in ("port", "env", "audio_index", "outdir", "plan")
               if getattr(args, n) is None]
    if missing:
        ap.error("missing: " + ", ".join("--" + n.replace("_", "-") for n in missing))
    if args.repeat < 1 or args.audio_index < 0:
        ap.error("--repeat must be at least 1 and --audio-index not negative")
    return series_run(args, tools or default_tools(), delays, plans[args.plan])


def interrupted(number, frame):
    raise KeyboardInterrupt("signal %d" % number)


def run(argv=None, **options):
    signal.signal(signal.SIGTERM, interrupted)  # so that children are stopped
    try:
        return main(argv, **options)
    except RunError as error:
        print("cannot run: %s" % error)
        return 2
    except KeyboardInterrupt:
        print("interrupted")
        return 2
    except Exception:
        traceback.print_exc()
        return 2


# Stand-ins for the tools, used by the self-test. FAKE_MODE selects a fault.
FAKE_FFMPEG = """
import os, sys, time
if os.environ.get("FAKE_MODE") == "ffmpeg-fails":
    sys.exit(1)
open(os.path.join(os.environ["FAKE_PIDS"], str(os.getpid())), "w").close()
time.sleep(60)
"""
FAKE_SIGROK = """
import os, re, shutil, sys, time
mode = os.environ.get("FAKE_MODE")
target = sys.argv[sys.argv.index("-o") + 1]
name = re.sub(r"^r[0-9]+-", "", os.path.basename(target)[len("scope-"):-len(".csv")])
if mode == "sigrok-fails" or (mode == "fails-later" and name == "tone1000"):
    sys.exit(3)
if mode == "no-capture":
    sys.exit(0)
if mode == "hang" and name == "zeros":
    open(os.path.join(os.environ["FAKE_PIDS"], str(os.getpid())), "w").close()
    time.sleep(60)
if os.environ.get("FAKE_DUMMY"):
    open(target, "w").write("not a capture")
    sys.exit(0)
if mode == "wrong-tone" and name == "tone1100":
    name = "tone1000"
if mode == "short":
    name = "short"
shutil.copy(os.path.join(os.environ["FAKE_FIXTURES"], name + ".csv"), target)
"""
FAKE_AUDIO_CHECK = """
import os, re, sys
if sys.argv[1] == "gen":
    open(sys.argv[2], "w").write("fake")
    sys.exit(0)
mode = os.environ.get("FAKE_MODE")
log = sys.argv[sys.argv.index("--log") + 1]
name = re.sub(r"^r[0-9]+-", "", os.path.basename(log)[len("serial-"):-len(".log")])
env = sys.argv[sys.argv.index("--env") + 1]
if mode == "other-env":
    env = "midi_audio_serial_stock"
core = "deadbeef" if mode == "other-core" else "de46013b"
streams = [name not in ("noplay", "preflight") and mode != "no-stream"] * 7
if mode == "late-stream" and name == "tone1000":
    streams = [False] * 5 + [True]
lines = ['AUDID env=%s core=%s built="x" fs=44100' % (env, core)]
for number, stream in enumerate(streams):
    blocks = 344 if stream else 0
    rms = 0.3536 if name.startswith("tone") and stream else 0.0
    lines.append("AUD t=%d usb_in_updates=%d rxR_blocks=%d rxL_rms=%.4f rxL_hz=0.0 "
                 "rxR_rms=%.4f rxR_hz=0.0 underruns=0 overruns=0"
                 % (1000 * number, blocks, blocks, rms, rms))
open(log, "w").write("".join(line + "\\n" for line in lines))
sys.exit(1)
"""
FAKE_SCOPE_CHECK = """
import sys
judged = [sys.argv[i + 1] for i, a in enumerate(sys.argv) if a in ("--expect", "--also")]
for segment in (1, 2):
    print("segment %d" % segment)
    print("  carrier 352756 Hz amplitude 0.20000 (0.60 of swing)")
    for f in judged:
        print("  at %s Hz: amplitude 0.08000 depth 0.2200" % f)
"""


def self_test():
    failures = []
    scope = host_module("scope_check")

    def report(name, ok, detail):
        print("self-test %-30s %s %s" % (name, "ok" if ok else "WRONG", detail), flush=True)
        if not ok:
            failures.append(name)

    with tempfile.TemporaryDirectory() as folder:
        def path(name):
            return os.path.join(folder, name)

        tools = {}
        for key, source in (("ffmpeg", FAKE_FFMPEG), ("sigrok", FAKE_SIGROK),
                            ("audio_check", FAKE_AUDIO_CHECK), ("scope_check", FAKE_SCOPE_CHECK)):
            with open(path(key + ".py"), "w") as out:
                out.write(source)
            tools[key] = [sys.executable, "-I", path(key + ".py")]
        real = dict(tools, scope_check=default_tools()["scope_check"])
        os.mkdir(path("fixtures"))
        os.mkdir(path("pids"))
        count = scope.SKIP + scope.FS          # two segments
        mute = scope.mqs(count)
        sines = {f: scope.mqs(count, f, scope.SINE_DEPTH) for f in (1000, 1100, 1500, 1650)}
        for name, left, right in (("noplay", mute, mute), ("zeros", mute, mute),
                                  ("tone1000", sines[1000], sines[1500]),
                                  ("tone1100", sines[1100], sines[1650])):
            scope.write_capture(path("fixtures/%s.csv" % name), left, right)
        half = scope.SKIP + scope.FS // 2
        scope.write_capture(path("fixtures/short.csv"), mute[:half], mute[:half])
        os.environ["FAKE_FIXTURES"] = path("fixtures")
        os.environ["FAKE_PIDS"] = path("pids")

        def attempt(argv, mode="", used=None, plans=PLANS):
            used = used or tools
            os.environ["FAKE_MODE"] = mode
            os.environ["FAKE_DUMMY"] = "" if used["scope_check"] == real["scope_check"] else "1"
            captured = io.StringIO()
            with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
                got = run(argv, tools=used, delays=(0.5, 0.1, 0.0), plans=plans)
            return got, captured.getvalue()

        def verdict(label, code, reason, got, text):
            ok = got == code and reason in text
            report(label, ok, "status %d: %s" % (got, next(
                (ln for ln in text.splitlines() if reason in ln), "")[:110]))
            if not ok:
                print(text[-4000:])

        def case(label, code, reason, mode="", env=ENVIRONMENTS[0], outdir=None,
                 extra=(), plan="four", used=None, plans=PLANS):
            target = outdir or path(label.replace(" ", "-"))
            argv = ["--port", "fake-port", "--env", env, "--audio-index", "1",
                    "--outdir", target, "--plan", plan] + list(extra)
            got, text = attempt(argv, mode, used, plans)
            verdict(label, code, reason, got, text)
            return target, text

        def lines(target, name):
            with open(os.path.join(target, name)) as source:
                return source.read().splitlines()

        def table(target, name="RESULTS.tsv"):
            return [row.split("\t") for row in lines(target, name)[1:]]

        def captures(target):
            return sum(" captured " in ln for ln in lines(target, "SEQUENCE.txt"))

        # The control type, to show that nothing assumes the type under test.
        target, _ = case("good series, stock env", 0, "16 judgments: 16 passed",
                         env=ENVIRONMENTS[1], used=real)
        report("good series, files", len(table(target)) == 16 and captures(target) == 4,
               "%d rows" % len(table(target)))
        case("non-empty output directory", 2, "not empty", outdir=target)
        case("capture missing", 2, "capture missing", mode="no-capture")
        case("sigrok fails", 2, "sigrok-cli exit status 3", mode="sigrok-fails")
        case("ffmpeg fails", 2, "ffmpeg ended during zeros with exit status 1",
             mode="ffmpeg-fails")
        case("AUDID of another env", 2, "the board runs env=midi_audio_serial_stock",
             mode="other-env")
        case("AUDID of another core", 2, "the board runs core=deadbeef", mode="other-core")
        case("one-segment captures", 2, "0 failed, 12 not run", mode="short", used=real)
        target, _ = case("wrong tone on the pins", 1, "judged tone1100 CH1 present 1100: 1",
                         mode="wrong-tone", used=real)
        report("wrong tone, series completed", captures(target) == 4, "4 captures")
        for label, mode, bad in (("playback not received", "no-stream",
                                  ["tone1000", "tone1100", "zeros"]),
                                 ("stream only on the last line", "late-stream", ["tone1000"])):
            target, _ = case(label, 1, "failed", mode=mode)
            failed = sorted(r[0] for r in table(target) if r[1] == "serial" and r[-1] == "1")
            report(label + ", rows", failed == bad, "serial rows failed: %s" % ",".join(failed))
        target, _ = case("stops at the third capture", 2, "STOPPED: sigrok-cli exit status 3",
                         mode="fails-later")
        rows = table(target)
        report("stopped series is judged",
               [r[0] for r in rows if r[2] == "not captured"] == ["tone1000", "tone1100"]
               and any(r[0] == "zeros" and r[-1] == "0" for r in rows), "%d rows" % len(rows))
        got, text = attempt(["--rejudge", target])
        verdict("rejudge a stopped series", 2, "2 not run", got, text)
        got, text = attempt(["--rejudge", target])
        verdict("rejudge twice", 2, "nothing is overwritten", got, text)

        target, _ = case("sweep plan", 0, "0 failed, 0 not run", plan="sweep")
        report("sweep plan, captures", captures(target) == 8, "%d" % captures(target))
        got, text = attempt(["--rejudge", target])
        verdict("rejudge a sweep", 0, "0 failed, 0 not run", got, text)
        report("rejudge keeps the first table", len(table(target)) ==
               len(table(target, "RESULTS-rejudge.tsv")), "%d rows" % len(table(target)))
        target, _ = case("repeat 2", 0, "32 judgments: 32 passed", extra=["--repeat", "2"])
        report("repeat 2, captures", captures(target) == 8
               and any(r[0] == "r2-tone1100" for r in table(target)), "%d" % captures(target))

        for name in os.listdir(path("pids")):
            os.remove(path("pids/" + name))
        killer = threading.Timer(4.0, os.kill, (os.getpid(), signal.SIGTERM))
        killer.start()
        target, _ = case("SIGTERM during a capture", 2, "STOPPED: signal 15", mode="hang")
        killer.join()

        def alive(pid):
            try:
                os.kill(pid, 0)
                return True
            except ProcessLookupError:
                return False

        pids = [int(n) for n in os.listdir(path("pids"))]
        report("SIGTERM leaves no child", len(pids) >= 2 and not any(map(alive, pids)),
               "%d children started, %d alive" % (len(pids), sum(map(alive, pids))))

        case("plan on an alias line", 2, "carrier alias line",
             plans={"four": ["noplay", (3150, 1500)]})
        target, text = case("dry run, four x 3", 0, "sigrok.py -d hantek-6xxx",
                            extra=["--repeat", "3", "--dry-run"])
        made = [ln for ln in text.splitlines() if "sigrok.py -d hantek-6xxx" in ln]
        report("dry run runs nothing", len(made) == 12 and not os.path.exists(target),
               "%d captures listed, no directory" % len(made))

    print("self-test: %s" % ("FAIL %s" % failures if failures else "PASS"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(run())
