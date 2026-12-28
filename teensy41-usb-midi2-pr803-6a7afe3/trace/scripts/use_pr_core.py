# Make the PlatformIO Teensy builder compile core-traced/: the PR core of
# ../cores-pr with usb-trace.diff applied to usb.c, and nothing else changed.
# Nothing under ~/.platformio is modified: only get_package_dir() is
# overridden, in memory, for framework-arduinoteensy.
import difflib
import importlib.util
import os
import subprocess

from platformio.platform._packages import PlatformPackagesMixin

Import("env")  # noqa: F821 (provided by SCons)

overlay = os.path.join(env.subst("$PROJECT_DIR"), ".fw-overlay")
core = os.path.realpath(os.path.join(overlay, "cores", "teensy4"))
if not os.path.isfile(os.path.join(core, "usb_midi2.c")):
    raise RuntimeError("traced core not found behind %s" % overlay)
project = env.subst("$PROJECT_DIR")
pristine = os.path.realpath(os.path.join(project, "..", "cores-pr", "teensy4"))

spec = importlib.util.spec_from_file_location(
    "upload_guard", os.path.join(env.subst("$PROJECT_DIR"), "scripts", "upload_guard.py"))
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


def git(*args):
    return subprocess.run(["git", "-C", pristine] + list(args), capture_output=True,
                          text=True, check=True).stdout


head = git("rev-parse", "HEAD").strip()
problem = guard.core_problem(head, git("status", "--porcelain"))
if problem:
    raise RuntimeError(problem)


def tree(root):
    return {os.path.relpath(os.path.join(d, f), root)
            for d, _, files in os.walk(root) for f in files if f != ".DS_Store"}


def read(path):
    with open(path, "rb") as f:
        return f.read()


if tree(core) != tree(pristine):
    raise RuntimeError("core-traced and cores-pr/teensy4 do not hold the same files")
changed = sorted(n for n in tree(core)
                 if read(os.path.join(core, n)) != read(os.path.join(pristine, n)))
if changed != ["usb.c"]:
    raise RuntimeError("core-traced must differ in usb.c only, differs in %s" % changed)
before, after = (read(os.path.join(d, "usb.c")).decode("latin-1").splitlines(True)
                 for d in (pristine, core))
patch = "".join(difflib.unified_diff(before, after, "a/usb.c", "b/usb.c"))
if patch.encode("latin-1") != read(os.path.join(project, "usb-trace.diff")):
    raise RuntimeError("core-traced/usb.c is not cores-pr plus usb-trace.diff")

env.Append(
    CPPDEFINES=[("BENCH_ENV", env.StringifyMacro(env["PIOENV"])),
                ("BENCH_CORE_SHA", env.StringifyMacro(head[:8]))],
    # The sketch observes these two without any change to the core.
    LINKFLAGS=["-Wl,--wrap=usb_midi_read_message", "-Wl,--wrap=usb_midi_configure",
               "-Wl,--wrap=usb_midi2_configure"])

original = PlatformPackagesMixin.get_package_dir


def get_package_dir(self, name):
    if name == "framework-arduinoteensy":
        return overlay
    return original(self, name)


PlatformPackagesMixin.get_package_dir = get_package_dir
if env.PioPlatform().get_package_dir("framework-arduinoteensy") != overlay:
    raise RuntimeError("core override did not take effect")
print("traced PR core: .fw-overlay/cores/teensy4 -> %s" % os.path.relpath(core, project))
