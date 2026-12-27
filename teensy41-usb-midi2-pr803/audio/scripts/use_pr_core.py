# Make the PlatformIO Teensy builder compile the core from the PR clone.
# Nothing under ~/.platformio is modified: only get_package_dir() is
# overridden, in memory, for framework-arduinoteensy. The libraries (Audio
# and what it depends on) stay those of the installed package.
import importlib.util
import os
import subprocess

from platformio.platform._packages import PlatformPackagesMixin

Import("env")  # noqa: F821 (provided by SCons)

overlay = os.path.join(env.subst("$PROJECT_DIR"), ".fw-overlay")
core = os.path.realpath(os.path.join(overlay, "cores", "teensy4"))
if not os.path.isfile(os.path.join(core, "usb_midi2.c")):
    raise RuntimeError("PR core not found behind %s" % overlay)

spec = importlib.util.spec_from_file_location(
    "upload_guard", os.path.join(env.subst("$PROJECT_DIR"), "scripts", "upload_guard.py"))
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


def git(*args):
    return subprocess.run(["git", "-C", core] + list(args), capture_output=True,
                          text=True, check=True).stdout


head = git("rev-parse", "HEAD").strip()
problem = guard.core_problem(head, git("status", "--porcelain"))
if problem:
    raise RuntimeError(problem)

libraries = os.path.join(
    env.PioPlatform().get_package_dir("framework-arduinoteensy"), "libraries")
if not os.path.isfile(os.path.join(libraries, "Audio", "Audio.h")):
    raise RuntimeError("Audio library not found in the installed Teensy package")

env.Append(
    CPPDEFINES=[("BENCH_ENV", env.StringifyMacro(env["PIOENV"])),
                ("BENCH_CORE_SHA", env.StringifyMacro(head[:8]))],
    LIBSOURCE_DIRS=[libraries])

original = PlatformPackagesMixin.get_package_dir


def get_package_dir(self, name):
    if name == "framework-arduinoteensy":
        return overlay
    return original(self, name)


PlatformPackagesMixin.get_package_dir = get_package_dir
if env.PioPlatform().get_package_dir("framework-arduinoteensy") != overlay:
    raise RuntimeError("core override did not take effect")
project = env.subst("$PROJECT_DIR")
print("PR core: .fw-overlay/cores/teensy4 -> %s" % os.path.relpath(core, project))
