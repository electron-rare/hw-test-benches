#!/usr/bin/env python3
"""Build the traced sketch with the arduino-cli installation of ../arduino-ref.

That installation is only read: the hardware files and core-traced are copied
to arduino/data here, its tools are linked. arduino-cli runs with network
access denied. Nothing is uploaded: the two platform hooks that can talk to
the Teensy Loader or are not needed for the .hex are removed from the copy.
Output: arduino/build/<type>/bench_midi2.ino.hex. Standard library only.
"""
import hashlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
BENCH = HERE.parent
REF = BENCH.parent / "arduino-ref"
PLATFORM = Path("packages/teensy/hardware/avr/1.62.0")
TYPES = {"midi2_x16": "midi2x16", "midi2_serial": "midi2serial"}
PR_HEAD = "de46013b0b496862e8cb80ed66bea15badf46f33"
# teensy_post_compile hands the .hex to the Teensy Loader application.
REMOVED = ("recipe.hooks.postbuild.1.pattern=", "recipe.hooks.objcopy.postobjcopy.1.pattern=")
NO_NETWORK = ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)(deny network*)"]


def check_core():
    """core-traced must be the PR core plus usb-trace.diff, as for PlatformIO."""
    import difflib
    pristine, core = BENCH.parent / "cores-pr/teensy4", BENCH / "core-traced"
    git = ["git", "-C", str(pristine)]
    head = subprocess.run(git + ["rev-parse", "HEAD"], capture_output=True, text=True,
                          check=True).stdout.strip()
    dirty = subprocess.run(git + ["status", "--porcelain"], capture_output=True, text=True,
                           check=True).stdout.strip()
    if head != PR_HEAD or dirty:
        raise SystemExit("cores-pr is not the clean PR head")

    def tree(root):
        return {str(p.relative_to(root)) for p in root.rglob("*")
                if p.is_file() and p.name != ".DS_Store"}

    if tree(core) != tree(pristine):
        raise SystemExit("core-traced and cores-pr/teensy4 do not hold the same files")
    changed = sorted(n for n in tree(core) if (core / n).read_bytes() != (pristine / n).read_bytes())
    before, after = ((d / "usb.c").read_bytes().decode("latin-1").splitlines(True)
                     for d in (pristine, core))
    patch = "".join(difflib.unified_diff(before, after, "a/usb.c", "b/usb.c"))
    if changed != ["usb.c"] or patch.encode("latin-1") != (BENCH / "usb-trace.diff").read_bytes():
        raise SystemExit("core-traced is not cores-pr plus usb-trace.diff")


def prepare():
    data, sketch = HERE / "data", HERE / "sketch/bench_midi2"
    for path in (data, sketch, HERE / "user", HERE / "downloads"):
        if path.exists():
            shutil.rmtree(path)
    platform = data / PLATFORM
    platform.mkdir(parents=True)
    for name in ("boards.txt", "boards.local.txt", "platform.txt", "installed.json"):
        shutil.copyfile(REF / "data" / PLATFORM / name, platform / name)
    text = (platform / "platform.txt").read_text()
    lines = text.splitlines(True)
    kept = [x for x in lines if not x.startswith(REMOVED)]
    if len(lines) - len(kept) != len(REMOVED):
        raise SystemExit("platform.txt: expected %d hooks to remove" % len(REMOVED))
    (platform / "platform.txt").write_text("".join(kept))
    shutil.copytree(BENCH / "core-traced", platform / "cores/teensy4")
    for name in ("packages/teensy/tools", "packages/builtin"):
        (data / name).symlink_to(REF / "data" / name, target_is_directory=True)
    for path in (REF / "data").iterdir():
        if path.is_file():
            shutil.copyfile(path, data / path.name)
    sketch.mkdir(parents=True)
    shutil.copyfile(BENCH / "src/main.cpp", sketch / "bench_midi2.ino")
    for name in ("trace.c", "trace.h"):
        shutil.copyfile(BENCH / "src" / name, sketch / name)
    (HERE / "user").mkdir()
    (HERE / "arduino-cli.yaml").write_text(
        "directories:\n  data: %s\n  downloads: %s\n  user: %s\n"
        "updater:\n  enable_notification: false\n" % (data, HERE / "downloads", HERE / "user"))


def build(name, menu):
    out = HERE / "build" / name
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    defs = ('build.flags.defs=-D__IMXRT1062__ -DTEENSYDUINO=160 -DBENCH_ENV="%s" '
            '-DBENCH_CORE_SHA="%s" -DARDUINO_CLI_BUILD' % (name, PR_HEAD[:8]))
    ld = ('build.flags.ld=-Wl,--gc-sections,--relax,--no-warn-rwx-segments '
          '"-T{build.core.path}/imxrt1062_t41.ld" -Wl,--wrap=usb_midi_read_message '
          '-Wl,--wrap=usb_midi_configure')
    cmd = NO_NETWORK + [str(REF / "bin/arduino-cli"), "compile", "--verbose", "--clean",
                        "--config-file", str(HERE / "arduino-cli.yaml"),
                        "--fqbn", "teensy:avr:teensy41:usb=%s" % menu,
                        "--build-path", str(out), "--build-property", defs,
                        "--build-property", ld, str(HERE / "sketch/bench_midi2")]
    done = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                          timeout=900)
    (out / "compile.log").write_text(done.stdout)
    if done.returncode:
        sys.exit("arduino-cli exit %d, see %s\n%s" % (done.returncode, out / "compile.log",
                                                     done.stdout[-3000:]))
    image = out / "bench_midi2.ino.hex"
    used = str(HERE / "data" / PLATFORM / "cores/teensy4")
    warnings = len(re.findall(r"\bwarning:", done.stdout))
    if used not in done.stdout or str(REF / "data" / PLATFORM / "cores") in done.stdout:
        sys.exit("the build did not take its core from %s" % used)
    print("%s: %s sha256 %s, %d compiler warning(s)" % (
        name, image.relative_to(BENCH), hashlib.sha256(image.read_bytes()).hexdigest(), warnings))


def main():
    check_core()
    prepare()
    for name, menu in TYPES.items():
        build(name, menu)


if __name__ == "__main__":
    main()
