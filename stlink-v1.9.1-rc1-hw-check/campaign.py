#!/usr/bin/env python3
"""Evidence wrapper around stlink's hw_check.sh and dap_check.c (v1.9.1-rc1).

st-flash commands this file can run itself (SERIAL and OPTS come from the run):
  st-flash --version
  st-flash --serial SERIAL OPTS read FILE 0x08000000 0              whole flash
  st-flash --serial SERIAL OPTS read FILE OPTION_BASE OPTION_SIZE   option area
  st-flash --serial SERIAL OPTS --area=option read FILE             option word
  st-flash --serial SERIAL OPTS write FILE 0x08000000               `restore` only

The unmodified upstream hw_check.sh, run by `hwcheck`, additionally writes,
erases (mass erase) and reads the main flash. No command here or there writes
option bytes, OTP or protection settings, and none updates a probe firmware.

st-info connects in normal mode, which pulses NRST: `st-info --probe` is always
run with --hot-plug here. st-flash connects hot-plug by default; `read` never
resets, `erase` pulses NRST afterwards in every mode, `write` without --hot-plug
does a software reset before writing. On g031 the wrapper adds --hot-plug to all
its commands but the `write` of `restore`, unless --allow-reset is passed
(hw_check.sh only gets the options given with --st-flash-opt). See README.
Standard library only, run it with `python3 -I`.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORK = HERE.parent
CHIPS = WORK / "stlink-rc1" / "config" / "chips"
PREFIX = WORK / "prefix"
TEST_ENV = "CAMPAIGN_TEST_DIR"  # used by --self-test: fake tools instead of the real ones
TEST_DIR = Path(os.environ[TEST_ENV]).resolve() if os.environ.get(TEST_ENV) else None

FLASH_BASE = "0x08000000"
# chip id and option area (config/chips: G03x_G04x, F302_F303_F358, F07x)
BOARDS = {
    "g031": {"chipid": 0x466, "option_base": 0x1FFF7800, "option_size": 0x80},
    "f303": {"chipid": 0x422, "option_base": 0x1FFFF800, "option_size": 0x10},
    "f070": {"chipid": 0x448, "option_base": 0x1FFFF800, "option_size": 0x10},
}
ALLOWED_OPT = re.compile(r"--connect-under-reset|--hot-plug|--freq=[0-9]+[kKM]?")
GUARDED_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
QUESTION = "Can you program its firmware again in another way, and continue? [yes/no]"  # hw_check.sh


class Refused(Exception):
    """A command cannot go on; the message says why."""


def bin_dir() -> Path:
    return TEST_DIR / "bin" if TEST_DIR else WORK / "build-rc1" / "bin"


def attach_dir() -> Path:
    if TEST_DIR and (TEST_DIR / "attach").is_dir():
        return TEST_DIR / "attach"
    return WORK / "upstream-attachments"


def utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def say(text: str) -> None:
    try:
        print(text, flush=True)
    except OSError:  # terminal gone: a guarded operation must still finish
        pass


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verified_source(name: str) -> tuple[Path, str]:
    """An upstream attachment whose digest matches SHA256SUMS, and that digest."""
    source = attach_dir() / name
    for line in (attach_dir() / "SHA256SUMS").read_text().splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[1].lstrip("*") == name:
            if sha256(source) != fields[0]:
                raise Refused(f"SHA-256 of {name} differs from SHA256SUMS")
            return source, fields[0]
    raise Refused(f"{name} is not listed in SHA256SUMS")


def copy_verified(source: Path, expected: str, copy: Path) -> None:
    shutil.copyfile(source, copy)
    if sha256(copy) != expected:
        raise Refused(f"the copy of {copy.name} does not match SHA256SUMS")


@contextlib.contextmanager
def shielded():
    """Ignore the interrupting signals, saying so."""
    def refuse(signum, _frame):
        text = (f"\n{signal.Signals(signum).name} IGNORED: interrupting now could leave the board "
                "not restored. Do not unplug it; wait for the command to end.\n")
        try:
            os.write(2, text.encode())  # print() is not reentrant
        except OSError:
            pass

    previous = {s: signal.signal(s, refuse) for s in GUARDED_SIGNALS}
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


class Run:
    def __init__(self, path: Path, board: str, opts: list[str], dry: bool,
                 script_opts: list[str] | None = None) -> None:
        self.path = path
        self.board = board
        self.spec = BOARDS[board]
        self.opts = opts  # this wrapper's own commands
        self.script_opts = opts if script_opts is None else script_opts  # what hw_check.sh gets
        self.dry = dry
        self.serial: str | None = None  # memory only, never written

    # -- output -----------------------------------------------------------

    def scrub(self, text: str) -> str:
        if self.serial:
            text = text.replace(self.serial, "<serial>")
        text = re.sub(r"(serial:[ \t]+)(?!<serial>)\S+", r"\1<serial>", text)
        text = text.replace(str(WORK), "<work>")
        home = os.environ.get("HOME", "")
        return text.replace(home, "~") if len(home) > 1 else text

    def shown(self, argv: list[str], env: dict[str, str] | None = None) -> str:
        words = [f"{k}={shlex.quote(v)}" for k, v in (env or {}).items()]
        words += [shlex.quote(a) if a != "<serial>" else a for a in argv]
        return self.scrub(" ".join(words))

    def record(self, command: str, rc: int, output: str) -> None:
        table = self.path / "STEPS.tsv"
        if not table.exists():
            table.write_text("utc\tcommand\trc\toutput\n")
        with table.open("a") as handle:
            handle.write(f"{utc()}\t{command}\t{rc}\t{output}\n")

    def log_path(self, name: str) -> Path:
        steps = self.path / "steps"
        steps.mkdir(exist_ok=True)
        return steps / f"{len(list(steps.iterdir())) + 1:03d}-{name}.log"

    # -- commands ---------------------------------------------------------

    def step(self, name: str, argv: list[str], env: dict[str, str] | None = None,
             cwd: Path | None = None) -> tuple[int, str]:
        """Run a read-only command, keep its redacted output, return (rc, output)."""
        env = {"STLINK_CHIPS_DIR": str(CHIPS), **(env or {})}
        if self.dry:
            say(self.shown(argv, env))
            return 0, ""
        done = subprocess.run(argv, env={**os.environ, **env}, cwd=cwd, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out = done.stdout.decode(errors="replace")
        log = self.log_path(name)
        log.write_text(self.scrub(out))
        self.record(self.shown(argv, env), done.returncode, str(log.relative_to(self.path)))
        return done.returncode, out

    def guarded(self, argv: list[str], env: dict[str, str], cwd: Path, log: Path,
                stdin_text: str = "") -> int:
        """Run a command that must not be interrupted: own session, no timeout, signals ignored."""
        raw = log.with_name(log.name + ".raw")
        with shielded():
            say(f"running: {self.shown(argv, env)}")
            say("Ctrl+C and SIGTERM are ignored until this command ends.")
            start = time.monotonic()
            with raw.open("wb") as out:
                # its own session: the terminal's Ctrl+C does not reach st-flash
                proc = subprocess.Popen(argv, env={**os.environ, **env}, cwd=cwd, stdin=subprocess.PIPE,
                                        stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
                try:
                    proc.stdin.write(stdin_text.encode())
                    proc.stdin.close()
                except BrokenPipeError:
                    pass
                while True:
                    try:
                        rc = proc.wait(timeout=15)
                        break
                    except subprocess.TimeoutExpired:
                        say(f"still running, {int(time.monotonic() - start)} s elapsed")
            log.write_text(self.scrub(raw.read_text(errors="replace")))
            raw.unlink()
            self.record(self.shown(argv, env), rc, str(log.relative_to(self.path)))
            say(f"ended with code {rc} after {int(time.monotonic() - start)} s")
            return rc

    def flash_cmd(self, *args: str) -> list[str]:
        return [str(bin_dir() / "st-flash"), "--serial", self.serial or "<serial>", *self.opts, *args]

    def info_cmd(self, what: str) -> list[str]:
        # st-info connects in normal mode (NRST pulse): always hot-plug, so that a board
        # plugged in by mistake is refused without having been reset
        opts = [o for o in self.opts if o not in ("--hot-plug", "--connect-under-reset")]
        return [str(bin_dir() / "st-info"), what, *opts, "--hot-plug"]

    def probe(self) -> dict[str, str]:
        """Require exactly one ST-LINK and the expected chip; remember its serial."""
        rc, out = self.step("probe", self.info_cmd("--probe"))
        if self.dry:
            return {"version": "V2J0", "flash": "0", "chipid": hex(self.spec["chipid"])}
        count = re.search(r"Found (\d+) stlink programmers", out)
        if rc != 0 or not count:
            raise Refused(f"st-info --probe failed (code {rc})")
        if count.group(1) != "1":
            raise Refused(f"expected exactly one ST-LINK, st-info --probe found {count.group(1)}")
        found = {}
        for key, pattern in (("version", r"version:\s+(\S+)"), ("serial", r"serial:[ \t]+(\S+)"),
                             ("flash", r"flash:\s+(\d+)"), ("pagesize", r"pagesize:\s+(\d+)"),
                             ("sram", r"sram:\s+(\d+)"), ("chipid", r"chipid:\s+(0x[0-9a-fA-F]+)")):
            match = re.search(pattern, out)
            if not match:
                raise Refused(f"st-info --probe output has no {key}")
            found[key] = match.group(1)
        self.serial = found.pop("serial")
        if int(found["chipid"], 16) != self.spec["chipid"]:
            raise Refused(f"wrong chip id: target is {found['chipid']}, board {self.board} "
                          f"expects 0x{self.spec['chipid']:x}")
        if int(found["flash"]) <= 0:
            raise Refused("st-info --probe reports no flash")
        for key, pattern in (("descr", r"dev-type:\s+(\S+)"), ("voltage", r"voltage:\s+([^\n]+)")):
            match = re.search(pattern, out)
            found[key] = match.group(1).strip() if match else "not printed"
        return found

    def read(self, name: str, *args: str) -> None:
        rc, _ = self.step(name, self.flash_cmd(*args))
        if rc != 0:
            raise Refused(f"st-flash {name} failed with code {rc}")


# -- sub-commands ---------------------------------------------------------

def identify(run: Run) -> int:
    if not run.dry:
        if run.path.exists():
            raise Refused(f"run directory already exists: {run.scrub(str(run.path))}")
        run.path.mkdir(parents=True)
        (run.path / "RUN.json").write_text(json.dumps({"board": run.board, "test_tools": bool(TEST_DIR)}) + "\n")
    for tool in ("st-flash", "st-info"):
        rc, _ = run.step(f"{tool}-version", [str(bin_dir() / tool), "--version", *run.opts])
        if rc != 0:
            raise Refused(f"{tool} --version failed with code {rc}")
    found = run.probe()  # prints version, flash, sram, chip id, type and voltage at once
    if run.dry:
        return 0
    text = f"board {run.board}\nprobe_firmware {found.pop('version')}\n"
    text += "".join(f"{key} {value}\n" for key, value in found.items())
    (run.path / "IDENTITY.txt").write_text(run.scrub(text))
    say(text.rstrip())
    say(f"run directory: {run.scrub(str(run.path))}")
    return 0


def first_difference(a: bytes, b: bytes) -> int | None:
    for index, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return index
    return None if len(a) == len(b) else min(len(a), len(b))


def hexdump(data: bytes, base: int) -> str:
    return "".join(f"0x{base + i:08x}: {data[i:i + 16].hex(' ')}\n" for i in range(0, len(data), 16))


def numbered(path: Path, prefix: str) -> list[Path]:
    """<prefix>N entries of <path>, in the order of N."""
    found = [(int(p.name[len(prefix):].split(".")[0]), p) for p in path.glob(prefix + "*")]
    return [p for _, p in sorted(found)]


def next_number(path: Path, prefix: str) -> int:
    existing = numbered(path, prefix)
    return int(existing[-1].name[len(prefix):].split(".")[0]) + 1 if existing else 1


def snapshot(run: Run, label: str) -> int:
    if label == "recheck":  # as often as wanted, every attempt keeps its own folder
        if not run.dry:
            load_snapshot(run, "before")
        label = "recheck-N" if run.dry else f"recheck-{next_number(run.path, 'recheck-')}"
    folder = run.path / label
    if not run.dry:
        if not (run.path / "IDENTITY.txt").is_file():
            raise Refused("no successful `identify` in this run directory")
        if label == "after" and not (run.path / "hwcheck").is_dir():
            raise Refused("`snapshot --label after` comes after `hwcheck`")
        if (folder / "OK.json").exists():
            raise Refused(f"snapshot '{label}' already exists in this run")
    found = run.probe()
    if not run.dry:
        if folder.exists():  # an earlier attempt failed: keep its files, under another name
            number = 1
            while (run.path / f"{label}.failed-{number}").exists():
                number += 1
            folder.rename(run.path / f"{label}.failed-{number}")
        folder.mkdir()
    base, size = run.spec["option_base"], run.spec["option_size"]
    plan = (("flash", int(found["flash"]), lambda p: ("read", p, FLASH_BASE, "0")),
            ("options", size, lambda p: ("read", p, f"0x{base:08x}", str(size))),
            ("optword", 4, lambda p: ("--area=option", "read", p)))
    digests = {}
    for name, length, args in plan:
        first, second = folder / f"{name}.bin", folder / f"{name}.second.bin"
        for path in (first, second):
            run.read(f"{label}-{path.stem}", *args(str(path)))
        if run.dry:
            continue
        for path in (first, second):
            if not path.is_file() or (length and path.stat().st_size != length):
                raise Refused(f"{label}: {path.name} is missing or not {length} bytes long")
        offset = first_difference(first.read_bytes(), second.read_bytes())
        if offset is not None:
            raise Refused(f"{label}: two successive readings of {name} differ at offset 0x{offset:x}")
        digests[first.name] = {"sha256": sha256(first), "size": first.stat().st_size}
    if run.dry:
        return 0
    (folder / "options.hex").write_text(hexdump((folder / "options.bin").read_bytes(), base))
    (folder / "SHA256SUMS").write_text("".join(f"{d['sha256']}  {n}\n" for n, d in digests.items()))
    (folder / "OK.json").write_text(json.dumps(digests, indent=1) + "\n")
    for name, d in digests.items():
        say(f"{label}/{name}: {d['size']} bytes, sha256 {d['sha256']}")
    return 0


def load_snapshot(run: Run, label: str) -> dict[str, bytes]:
    folder = run.path / label
    if not (folder / "OK.json").is_file():
        raise Refused(f"no successful `snapshot --label {label}` in this run directory")
    data = {}
    for name, d in json.loads((folder / "OK.json").read_text()).items():
        if sha256(folder / name) != d["sha256"]:
            raise Refused(f"{label}/{name} changed since it was read")
        data[name] = (folder / name).read_bytes()
    return data


def inspect_g031(run: Run) -> int:
    """Offline: print the option bytes `snapshot --label before` read."""
    if run.board != "g031":
        raise Refused("inspect-g031 is for board g031 only")
    if run.dry:
        say("# inspect-g031 runs no command: it reads <run>/before")
        return 0
    before = load_snapshot(run, "before")
    text = (f"FLASH_OPTR (--area=option read): 0x{int.from_bytes(before['optword.bin'], 'little'):08x}\n"
            "option area, raw bytes:\n" + hexdump(before["options.bin"], run.spec["option_base"])
            # no NRST_MODE position anywhere in the sources of the tag
            + "NRST_MODE: bit field not decoded: reference manual needed\n")
    (run.path / "INSPECT-G031.txt").write_text(text)
    say(text.rstrip())
    return 0


def hwcheck(run: Run, confirmed: bool, no_tty_ok: bool, accepts_option_change: bool) -> int:
    folder = run.path / "hwcheck"
    env = {"ST_BIN": str(bin_dir()), "STLINK_CHIPS_DIR": str(CHIPS)}
    if run.board == "g031" and "--hot-plug" in run.script_opts:
        raise Refused("g031: --hot-plug is not allowed for hwcheck: hw_check.sh passes it to every st-flash "
                      "command,\nwhich drops the software reset before the writes and the restore, and it does "
                      "not stop the NRST pulses")
    if run.board == "g031" and not accepts_option_change:
        raise Refused("g031: hw_check.sh pulses NRST (line 69, and after its erase); ST's demo firmware, if "
                      "present, takes that\nfor its button and programs the NRST_MODE option byte. See README, "
                      "'STM32G0316-DISCO' (--owner-accepts-option-byte-change).")
    if not confirmed:
        raise Refused(f'hw_check.sh asks "{QUESTION}" and this wrapper answers yes for the owner: '
                      "pass --owner-confirmed-reprogrammable once the owner has confirmed it")
    if not run.dry:
        if not no_tty_ok and not sys.stdin.isatty():
            raise Refused("standard input is not a terminal: a launcher with a time limit could kill "
                          "hw_check.sh before the restore (--no-tty-ok overrides)")
        load_snapshot(run, "before")
        if folder.exists():
            raise Refused("`hwcheck` was already run in this run directory")
    source, expected = verified_source("hw_check.sh")
    say("advised: caffeinate -is python3 -I campaign.py hwcheck "
        + " ".join(shlex.quote(run.scrub(a)) for a in sys.argv[sys.argv.index("hwcheck") + 1:]))
    if run.board == "g031":
        say("g031: hw_check.sh WILL RESET the target (its line 69, st-info --probe without options). "
            "The readings of `snapshot --label before` are done.")
    run.probe()
    argv = ["/bin/sh", "hw_check.sh", "--serial", run.serial or "<serial>", *run.script_opts]
    if run.dry:
        say(f"cd <run>/hwcheck && echo yes | {run.shown(argv, env)}")
        return 0
    folder.mkdir()
    copy_verified(source, expected, folder / "hw_check.sh")
    with shielded():  # also covers what is written after the script ended
        rc = run.guarded(argv, env, folder, folder / "stdout.log", stdin_text="yes\n")
        log = folder / "hw_check.log"
        if log.is_file():
            original = folder / "hw_check.log.orig"  # as hw_check.sh wrote it, not for publication
            shutil.copyfile(log, original)
            run.record(f"sha256 {sha256(original)}", 0, str(original.relative_to(run.path)))
            log.write_text(run.scrub(log.read_text(errors="replace")))
        # hw_check.sh renames backup.bin to backup.old once its restore command succeeded
        restored = (folder / "backup.old").is_file()
        if restored:
            shutil.copyfile(folder / "backup.old", folder / "backup.bin")
        (folder / "RESULT.json").write_text(json.dumps({"rc": rc, "restore_command_ok": restored}) + "\n")
    say((folder / "stdout.log").read_text().rstrip())
    if not restored and (folder / "backup.bin").is_file():
        say("\nTHE FIRMWARE IS NOT RESTORED. Keep hwcheck/backup.bin, take `snapshot --label after`, "
            "then use `restore`.")
    return 0 if rc == 0 else 1


def verify(run: Run) -> int:
    if run.dry:
        say("# verify runs no command: it compares <run>/before, <run>/after and <run>/hwcheck")
        return 0
    verdict = run.path / "VERDICT.txt"
    if verdict.exists():
        raise Refused("VERDICT.txt already exists in this run")
    before, after = load_snapshot(run, "before"), load_snapshot(run, "after")
    folder = run.path / "hwcheck"
    lines, details = [], []

    result = folder / "RESULT.json"
    outcome = json.loads(result.read_text()) if result.is_file() else {}
    rc = outcome.get("rc")
    manual = any(run.path.glob("restore-*"))
    lines.append(f"hw_check.sh exit code: {'unknown (it did not end normally)' if rc is None else rc}")
    log = folder / "hw_check.log"
    steps = [s for s in log.read_text(errors="replace").splitlines()
             if s.startswith(("PASS", "FAIL"))] if log.is_file() else []
    lines += [f"hw_check.sh: {s}" for s in steps] or ["hw_check.sh: no PASS or FAIL line"]

    def compare(name: str, base: int) -> bool:
        old, new = before[name], after[name]
        offset = first_difference(old, new)
        details.append(f"{name} before {hashlib.sha256(old).hexdigest()}")
        details.append(f"{name} after  {hashlib.sha256(new).hexdigest()}")
        if offset is not None:
            details.append(f"{name}: first difference at address 0x{base + offset:08x}")
        return offset is None

    flash_ok = compare("flash.bin", int(FLASH_BASE, 16))
    options_ok = compare("options.bin", run.spec["option_base"])
    if before["optword.bin"] != after["optword.bin"]:
        options_ok = False
        details.append(f"option word (--area=option): before {before['optword.bin'].hex()} "
                       f"after {after['optword.bin'].hex()} (little endian)")
    equal = "yes" if flash_ok else "no"
    if manual:
        lines.append("flash restored by hw_check.sh: unknown (manual restore used)")
        lines.append(f"flash equals the reading before: {equal}")
    elif not outcome:
        lines.append("flash restored by hw_check.sh: unknown (no RESULT.json)")
        lines.append(f"flash equals the reading before: {equal}")
    elif not outcome["restore_command_ok"]:
        lines.append("flash restored by hw_check.sh: no (its restore step did not succeed)")
        lines.append(f"flash equals the reading before: {equal}")
    else:
        lines.append(f"flash restored: {equal} (by hw_check.sh)")
    lines.append(f"option bytes unchanged: {'yes' if options_ok else 'no'}")

    backup = next((folder / n for n in ("backup.old", "backup.bin") if (folder / n).is_file()), None)
    offset = first_difference(before["flash.bin"], backup.read_bytes()) if backup else None
    backup_ok = backup is not None and offset is None
    lines.append(f"hw_check.sh backup equals the reading before: {'yes' if backup_ok else 'no'}")
    if offset is not None:
        details.append(f"backup: first difference at address 0x{int(FLASH_BASE, 16) + offset:08x}")

    failed = sorted(run.path.glob("*.failed-*"))
    failed += [p for p in numbered(run.path, "recheck-") if not (p / "OK.json").is_file()]
    for attempt in failed:
        lines.append(f"ATTENTION failed snapshot attempt: {attempt.name}")
    for row in (run.path / "STEPS.tsv").read_text().splitlines()[1:]:
        when, command, code, output = row.split("\t")
        if code != "0":
            lines.append(f"ATTENTION command with exit code {code}: {when} {output} {command}")

    if not options_ok:
        lines.insert(0, "OPTION BYTES HAVE CHANGED. NOTHING WAS DONE TO PUT THEM BACK.")
    if TEST_DIR:
        lines.append("TEST TOOLS WERE USED: this is not a hardware result")
    verdict.write_text("\n".join(lines + details) + "\n")
    say(verdict.read_text().rstrip())
    passed = not manual and outcome.get("restore_command_ok") and rc == 0 and flash_ok and options_ok and backup_ok and not any(s.startswith("FAIL") for s in steps)
    return 0 if passed else 1


def verify_read_only(run: Run) -> int:
    """Compare every `recheck` snapshot with `before`; nothing was written in between by this file."""
    if run.dry:
        say("# verify --read-only runs no command: it compares each <run>/recheck-N with <run>/before")
        return 0
    before = load_snapshot(run, "before")
    attempts = numbered(run.path, "recheck-")
    if not attempts:
        raise Refused("no `snapshot --label recheck` in this run directory")
    lines, changed, options_changed = [], False, False
    for folder in attempts:
        if not (folder / "OK.json").is_file():
            lines.append(f"ATTENTION {folder.name}: the snapshot failed, see STEPS.tsv")
            changed = True
            continue
        now = load_snapshot(run, folder.name)
        for name, base, what in (("flash.bin", int(FLASH_BASE, 16), "flash"),
                                 ("options.bin", run.spec["option_base"], "option area"),
                                 ("optword.bin", None, "option word")):
            offset = first_difference(before[name], now[name])
            if offset is None:
                lines.append(f"{folder.name}: {what} unchanged")
                continue
            changed = True
            options_changed = options_changed or name != "flash.bin"
            if base is None:
                lines.append(f"{folder.name}: {what} CHANGED, before {before[name].hex()} "
                             f"now {now[name].hex()} (little endian)")
            else:
                lines.append(f"{folder.name}: {what} CHANGED, first difference at address 0x{base + offset:08x}: "
                             f"before {before[name][offset:offset + 1].hex()} now {now[name][offset:offset + 1].hex()}")
    if options_changed:
        lines.insert(0, "OPTION BYTES HAVE CHANGED. NOTHING WAS DONE TO PUT THEM BACK.")
    if TEST_DIR:
        lines.append("TEST TOOLS WERE USED: this is not a hardware result")
    verdict = run.path / f"VERDICT-READONLY-{next_number(run.path, 'VERDICT-READONLY-')}.txt"
    verdict.write_text("\n".join(lines) + "\n")
    say(verdict.read_text().rstrip())
    return 1 if changed else 0


def restore(run: Run, image: str, confirm: str, force_foreign: bool) -> int:
    try:
        confirmed = int(confirm, 16)
    except ValueError:
        raise Refused("--confirm-chipid is not a hexadecimal number") from None
    if confirmed != run.spec["chipid"]:
        raise Refused(f"--confirm-chipid {confirm} is not the chip id of board {run.board}")
    source = Path(image).resolve()
    if not run.dry:
        if not (run.path / "IDENTITY.txt").is_file():
            raise Refused("no successful `identify` in this run directory")
        if not source.is_file():
            raise Refused("the image file does not exist")
    found = run.probe()  # refuses a target whose chip id differs
    write = run.flash_cmd("write", str(source), FLASH_BASE)
    if run.board == "g031":  # without --hot-plug: software reset (no NRST) before the firmware is started
        write = [a for a in write if a != "--hot-plug"]
    if run.dry:
        say(run.shown(write, {"STLINK_CHIPS_DIR": str(CHIPS)}))
        run.read("restore-readback", "read", "<run>/restore-N/readback.bin", FLASH_BASE, "0")
        return 0
    if source.stat().st_size != int(found["flash"]):
        raise Refused(f"the image is {source.stat().st_size} bytes, the flash is {found['flash']} bytes")
    digest = sha256(source)
    say(f"image sha256 {digest}")
    saved = run.path / "before" / "flash.bin"
    if not force_foreign and not ((run.path / "before" / "OK.json").is_file() and sha256(saved) == digest):
        raise Refused("the image differs from before/flash.bin of this run (--force-foreign-image overrides)")
    number = 1
    while (run.path / f"restore-{number}").exists():
        number += 1
    folder = run.path / f"restore-{number}"
    folder.mkdir()
    rc = run.guarded(write, {"STLINK_CHIPS_DIR": str(CHIPS)}, folder, folder / "write.log")
    if rc != 0:
        raise Refused(f"st-flash write failed with code {rc}; keep the image")
    readback = folder / "readback.bin"
    run.read("restore-readback", "read", str(readback), FLASH_BASE, "0")
    if readback.read_bytes() != source.read_bytes():
        raise Refused("the flash read back differs from the image")
    say("restored: the flash read back equals the image")
    return 0


def dap(run: Run) -> int:
    folder = run.path / "dap"
    if not run.dry:
        if not (run.path / "IDENTITY.txt").is_file():
            raise Refused("no successful `identify` in this run directory")
        if (folder / "EXIT_CODE").exists():
            raise Refused("`dap` was already run in this run directory")
    source, expected = verified_source("dap_check.c")
    if not run.dry:
        folder.mkdir(exist_ok=True)
        copy_verified(source, expected, folder / "dap_check.c")
    pkg_config = str(bin_dir() / "pkg-config") if TEST_DIR else "pkg-config"
    cc = str(bin_dir() / "cc") if TEST_DIR else "cc"
    pkg_env = {"PKG_CONFIG_PATH": str(PREFIX / "lib" / "pkgconfig")}
    rc, out = run.step("pkg-config", [pkg_config, "--cflags", "--libs", "stlink"], env=pkg_env)
    if rc != 0:
        raise Refused(f"pkg-config failed with code {rc}")
    flags = ["<pkg-config output>"] if run.dry else shlex.split(out)
    if sys.platform == "darwin":  # the library's install name is @rpath/libstlink.1.dylib
        flags.append(f"-Wl,-rpath,{PREFIX / 'lib'}")
    cwd = None if run.dry else folder
    rc, out = run.step("cc", [cc, "-o", "dap_check", "dap_check.c", *flags], cwd=cwd)
    if rc != 0:
        raise Refused(f"compiling dap_check.c failed with code {rc}:\n{run.scrub(out)}")
    run.probe()  # exactly one ST-LINK, checked right before dap_check opens all of them
    argv = [str(folder / "dap_check")]
    env = {"STLINK_CHIPS_DIR": str(CHIPS)}
    if run.dry:
        say(run.shown(argv, env))
        return 0
    rc = run.guarded(argv, env, folder, folder / "dap_check.log")
    (folder / "EXIT_CODE").write_text(f"{rc}\n")
    text = (folder / "dap_check.log").read_text()
    say(text.rstrip())
    if not re.search(r"\b1 ST-LINK\(s\) found", text):
        raise Refused("dap_check did not report exactly one ST-LINK: do not attribute this result")
    return 0 if rc == 0 else 1


# -- self test ------------------------------------------------------------

FAKE_TOOL = r'''
import json, sys
from pathlib import Path
root = Path(__file__).resolve().parent.parent
state = json.loads((root / "state.json").read_text())
name, args = Path(__file__).name, sys.argv[1:]
flash, options = root / "flash.bin", root / "options.bin"
serial = "0123456789ABCDEF01234567"
if name == "pkg-config":
    print("-I/nonexistent -lstlink")
elif name == "cc":
    out = Path("dap_check")
    out.write_text("#!/bin/sh\necho 'stlink library v1.9.1, 1 ST-LINK(s) found'\necho '1 passed, 0 failed, 0 skipped'\n")
    out.chmod(0o755)
elif "--version" in args:
    print("v1.9.1-fake")
elif name == "st-info":
    what = args[0]
    if what != "--probe":
        sys.exit("fake st-info: unexpected command")
    print("Found %d stlink programmers" % state["probes"])
    for n in range(state["probes"]):
        if state["probes"] > 1:
            print("%u." % (n + 1))
        mute = not state["chipid"]
        print("  version:    V2J45S7\n  serial:     %s\n  flash:      %u (pagesize: %u)\n"
              "  sram:       %u\n  chipid:     0x%.3x" % (serial, 0 if mute else 8192, 0 if mute else 2048,
                                                          0 if mute else 8192, state["chipid"]))
        if not mute:
            print("  dev-type:   STM32G03x_G04x")
        print("  voltage:    3300 mV")
else:
    args = [a for a in args if a != "--debug"]
    if args[:2] != ["--serial", serial]:
        sys.exit("fake st-flash: wrong or missing --serial")
    rest = [a for a in args[2:] if a not in ("--connect-under-reset", "--hot-plug")
            and not a.startswith("--freq=")]
    area = rest[0] == "--area=option"
    print("st-flash 1.9.1", flush=True)
    print("2026-12-27T00:00:00 INFO file_io.c: fake log line", file=sys.stderr)
    cmd, *rest = rest[1:] if area else rest
    data = bytearray(flash.read_bytes())
    if cmd == "erase":
        import time
        (root / "erasing").touch()
        time.sleep(state.get("erase_seconds", 0))
        flash.write_bytes(b"\xff" * len(data))
        if state.get("options_change"):
            changed = bytearray(options.read_bytes())
            changed[8] ^= 1
            options.write_bytes(changed)
    elif cmd == "read" and area:
        Path(rest[0]).write_bytes(options.read_bytes()[:4]) if rest else print("fffffeaa")
    elif cmd == "read":
        if state.get("read_fails"):
            sys.exit(255)
        addr, size = int(rest[1], 0), int(rest[2], 0)
        if addr == 0x08000000:
            out = data[:size or len(data)]
            if state.get("flaky") and not size:
                count = root / "reads"
                n = int(count.read_text()) + 1 if count.exists() else 1
                count.write_text(str(n))
                out[100] ^= n & 1
        else:
            out = options.read_bytes()[:size]
        Path(rest[0]).write_bytes(out[:-4] if state.get("short_read") else out)
    elif cmd == "write":
        if state.get("write_fails") and Path(rest[0]).is_absolute():  # hw_check.sh uses relative names
            sys.exit(255)
        new = bytearray(Path(rest[0]).read_bytes())
        if state.get("bad_write") and rest[0] == "in.bin":
            new[0] ^= 1
        if not (state.get("no_restore") and rest[0] == "backup.bin"):
            data[:len(new)] = new
            flash.write_bytes(data)
    else:
        sys.exit("fake st-flash: unexpected command")
'''


def self_test() -> int:
    bad = []

    def expect(name: str, ok: bool, detail: str) -> None:
        say(f"{'ok  ' if ok else 'FAIL'} {name}: {detail}")
        if not ok:
            bad.append(name)

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        number = [0]

        def make(**state) -> Path:
            number[0] += 1
            case = root / f"case{number[0]}"
            (case / "bin").mkdir(parents=True)
            for tool in ("st-flash", "st-info", "cc", "pkg-config"):
                path = case / "bin" / tool
                path.write_text(f"#!{sys.executable} -I\n{FAKE_TOOL}")
                path.chmod(0o755)
            (case / "state.json").write_text(json.dumps({"probes": 1, "chipid": 0x466, **state}))
            (case / "flash.bin").write_bytes(bytes(i % 251 for i in range(8192)))
            (case / "options.bin").write_bytes(bytes(range(128)))
            return case

        def command(case: Path, *args: str, board: str = "g031") -> list[str]:
            sub = args[0]
            where = ["--run-dir" if sub == "identify" else "--run", str(case / "run")]
            extra = (["--owner-confirmed-reprogrammable", "--no-tty-ok", "--owner-accepts-option-byte-change"]
                     if args == ("hwcheck",) else [])
            return [sys.executable, "-I", "-B", str(Path(__file__).resolve()), sub, "--board", board,
                    *where, *args[1:], *extra]

        def env(case: Path) -> dict[str, str]:
            return {**os.environ, TEST_ENV: str(case)}

        def call(case: Path, *args: str, board: str = "g031") -> tuple[int, str]:
            done = subprocess.run(command(case, *args, board=board), env=env(case), stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True)
            return done.returncode, done.stdout

        def passes(case: Path, *steps: tuple[str, ...], board: str = "g031") -> None:
            for args in steps:
                rc, out = call(case, *args, board=board)
                if rc != 0:
                    expect(" ".join(args), False, out)

        def state_of(case: Path, **changes) -> None:
            state = json.loads((case / "state.json").read_text())
            (case / "state.json").write_text(json.dumps({**state, **changes}))

        def verdict_of(case: Path) -> str:
            path = case / "run" / "VERDICT.txt"
            return path.read_text() if path.is_file() else ""

        def refused(name: str, case: Path, args: tuple[str, ...], reason: str) -> None:
            rc, out = call(case, *args)
            found = next((s for s in out.splitlines() if reason in s), None)
            expect(name, rc != 0 and found is not None, found or f"code {rc}: {out}")

        before = ("snapshot", "--label", "before")
        after = ("snapshot", "--label", "after")

        case = make()
        passes(case, ("identify",), before, ("hwcheck",), after, ("verify",), ("dap",))
        passes(case, ("restore", "--file", str(case / "run" / "hwcheck" / "backup.bin"), "--confirm-chipid", "0x466"))
        leaks = [p.name for p in (case / "run").rglob("*")
                 if p.is_file() and b"0123456789ABCDEF01234567" in p.read_bytes()]
        verdict = verdict_of(case)
        expect("good case end to end", "flash restored: yes (by hw_check.sh)" in verdict
               and "option bytes unchanged: yes" in verdict and "ATTENTION" not in verdict and not leaks
               and (case / "run" / "hwcheck" / "hw_check.log.orig").is_file(),
               f"verdict written, files holding the serial: {leaks}")

        refused("existing snapshot", case, before, "snapshot 'before' already exists")
        refused("existing run directory", case, ("identify",), "run directory already exists")
        refused("forbidden option", case, ("hwcheck", "--st-flash-opt=--mass-erase"), "option not allowed")
        refused("forbidden option --opt", make(), ("identify", "--st-flash-opt=--opt"), "option not allowed")
        refused("no probe", make(probes=0), ("identify",), "exactly one ST-LINK")
        refused("two probes", make(probes=2), ("identify",), "exactly one ST-LINK")
        refused("wrong chip id", make(chipid=0x448), ("identify",), "wrong chip id")

        case = make(flaky=True)
        passes(case, ("identify",))
        refused("two flash readings differ", case, before, "two successive readings of flash differ")
        refused("hwcheck without a good snapshot", case, ("hwcheck",), "no successful `snapshot --label before`")

        for name, state, reason in (
                ("option bytes changed", {"options_change": True}, "OPTION BYTES HAVE CHANGED"),
                ("flash not restored", {"no_restore": True}, "flash restored: no")):
            case = make(**state)
            passes(case, ("identify",), before, ("hwcheck",), after)
            refused(name, case, ("verify",), reason)
            if "options_change" in state:
                first = (case / "run" / "VERDICT.txt").read_text().splitlines()[0]
                expect("option warning is the first line", first.startswith("OPTION BYTES"), first)

        case = make(bad_write=True)
        passes(case, ("identify",), before)
        refused("hw_check.sh fails", case, ("hwcheck",), "FAIL  write")
        passes(case, after)
        refused("verdict of a failed hw_check.sh", case, ("verify",), "hw_check.sh exit code: 1")

        case = make()
        passes(case, ("identify",), before)
        (case / "attach").mkdir()
        for name in ("hw_check.sh", "SHA256SUMS"):
            shutil.copyfile(WORK / "upstream-attachments" / name, case / "attach" / name)
        with (case / "attach" / "hw_check.sh").open("a") as handle:
            handle.write("# changed\n")
        refused("hw_check.sh digest differs", case, ("hwcheck",), "SHA-256 of hw_check.sh differs")
        refused("restore with another chip id", case,
                ("restore", "--file", str(case / "run" / "before" / "flash.bin"), "--confirm-chipid", "0x448"),
                "is not the chip id of board")

        case = make(erase_seconds=3)
        passes(case, ("identify",), before)
        proc = subprocess.Popen(command(case, "hwcheck"), env=env(case), stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, start_new_session=True)
        while not (case / "erasing").exists() and proc.poll() is None:
            time.sleep(0.05)
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGINT)  # what Ctrl+C in a terminal does
            proc.send_signal(signal.SIGTERM)
        out = proc.communicate()[0]
        same = (case / "flash.bin").read_bytes() == (case / "run" / "before" / "flash.bin").read_bytes()
        expect("SIGINT and SIGTERM during hwcheck",
               proc.returncode == 0 and "SIGINT IGNORED" in out and "SIGTERM IGNORED" in out and same,
               f"both ignored, exit code {proc.returncode}, flash restored: {same}")

        def commands(case: Path) -> list[str]:
            return [r.split("\t")[1] for r in (case / "run" / "STEPS.tsv").read_text().splitlines()[1:]]

        case = make()
        passes(case, ("identify",), before, ("hwcheck",), after, ("dap",))
        passes(case, ("restore", "--file", str(case / "run" / "before" / "flash.bin"), "--confirm-chipid", "0x466"))
        own = [c for c in commands(case) if ("/st-flash " in c or "/st-info " in c) and " write " not in c]
        script = [c for c in commands(case) if "hw_check.sh" in c and "/bin/sh" in c]
        expect("g031 without --hot-plug adds it", len(own) > 15 and all("--hot-plug" in c for c in own)
               and len(script) == 1 and "--hot-plug" not in script[0],
               f"all {len(own)} commands of the wrapper but the restore write carry it, hw_check.sh does not get it")
        case = make()
        passes(case, ("identify", "--allow-reset"))
        expect("g031 with --allow-reset", all(("--hot-plug" in c) == ("--probe" in c) for c in commands(case))
               and any("--probe" in c for c in commands(case)), "--hot-plug stays on st-info --probe only")

        def writes(case: Path) -> list[str]:
            return [c for c in commands(case) if "/st-flash " in c and " write " in c]

        def probes(case: Path) -> list[str]:
            return [c for c in commands(case) if "--probe" in c]

        restore_run = ("restore", "--file")
        case = make()
        passes(case, ("identify",), before)
        image = str(case / "run" / "before" / "flash.bin")
        passes(case, (*restore_run, image, "--confirm-chipid", "0x466"),
               (*restore_run, image, "--confirm-chipid", "0x466", "--allow-reset", "--st-flash-opt=--hot-plug"))
        expect("g031 restore writes without --hot-plug", len(writes(case)) == 2
               and not any("--hot-plug" in c for c in writes(case))
               and all("--hot-plug" in c for c in probes(case)), "both write commands lack it, every --probe has it")
        other = make(chipid=0x422)
        passes(other, ("identify",), before, board="f303")
        image = str(other / "run" / "before" / "flash.bin")
        passes(other, (*restore_run, image, "--confirm-chipid", "0x422"),
               (*restore_run, image, "--confirm-chipid", "0x422", "--st-flash-opt=--hot-plug"), board="f303")
        plain, asked = writes(other)
        expect("f303 restore write unchanged", "--hot-plug" not in plain and "--hot-plug" in asked,
               "the write carries exactly what was asked")
        expect("--probe always with --hot-plug", bool(probes(other))
               and all("--hot-plug" in c for c in probes(other)), f"{len(probes(other))} probes of board f303")

        case = make()
        passes(case, ("identify",), before)
        recheck, read_only = ("snapshot", "--label", "recheck"), ("verify", "--read-only")
        passes(case, recheck, read_only)
        first = (case / "run" / "VERDICT-READONLY-1.txt").read_text()
        expect("identical recheck", "recheck-1: option area unchanged" in first and "CHANGED" not in first,
               "flash and options unchanged")
        data = bytearray((case / "options.bin").read_bytes())
        data[8] ^= 1
        (case / "options.bin").write_bytes(data)
        passes(case, recheck)
        refused("recheck with changed option bytes", case, read_only,
                "recheck-2: option area CHANGED, first difference at address 0x1fff7808")

        case = make()
        passes(case, ("identify",), before)
        refused("abbreviated owner option", case, ("hwcheck", "--owner-a"), "unrecognized arguments: --owner-a")
        refused("g031 hwcheck with --hot-plug", case, ("hwcheck", "--st-flash-opt=--hot-plug"),
                "--hot-plug is not allowed for hwcheck")
        done = subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--dry-run", "hwcheck",
                               "--board", "g031"], env=env(case), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        expect("dry run of g031 hwcheck without the owner options",
               done.returncode == 2 and "REFUSED: g031: hw_check.sh pulses NRST" in done.stdout,
               f"refused with code {done.returncode}")
        refused("g031 with --connect-under-reset", make(), ("identify", "--st-flash-opt=--connect-under-reset"),
                "--connect-under-reset resets the target")
        passes(make(), ("identify", "--allow-reset", "--st-flash-opt=--connect-under-reset"))
        refused("mute target", make(chipid=0), ("identify",), "wrong chip id: target is 0x000")

        case = make()
        passes(case, ("identify",), before)
        accept = "--owner-accepts-option-byte-change"
        refused("g031 hwcheck without accepting an option byte change", case,
                ("hwcheck", "--owner-confirmed-reprogrammable", "--no-tty-ok"), "g031: hw_check.sh pulses NRST")
        refused("hwcheck without owner confirmation", case, ("hwcheck", "--no-tty-ok", accept), QUESTION)
        refused("standard input is not a terminal", case, ("hwcheck", "--owner-confirmed-reprogrammable", accept),
                "standard input is not a terminal")
        rc, out = call(case, "inspect-g031")
        expect("inspect-g031 on a fake snapshot", rc == 0 and "0x03020100" in out and "0x1fff7800: 00 01" in out
               and "bit field not decoded: reference manual needed" in out, "raw values shown, NRST_MODE not decoded")

        for name, state, reason in (("truncated read", {"short_read": True}, "is missing or not 8192 bytes long"),
                                    ("read with non-zero exit", {"read_fails": True}, "failed with code 255")):
            case = make(**state)
            passes(case, ("identify",))
            refused(name, case, before, reason)

        state_of(case, read_fails=False)
        passes(case, before, ("hwcheck",), after, ("verify",))
        line = next((s for s in verdict_of(case).splitlines() if "before.failed-1" in s), "")
        expect("retried snapshot is reported", bool(line) and "exit code 255" in verdict_of(case), line)

        case = make()
        passes(case, ("identify",), before, ("hwcheck",))
        good = str(case / "run" / "before" / "flash.bin")
        (case / "short.bin").write_bytes(b"x" * 100)
        (case / "other.bin").write_bytes(b"x" * 8192)
        restore_args = ("restore", "--confirm-chipid", "0x466", "--file")
        refused("image of the wrong size", case, (*restore_args, str(case / "short.bin")), "the image is 100 bytes")
        refused("foreign image", case, (*restore_args, str(case / "other.bin")), "differs from before/flash.bin")
        state_of(case, write_fails=True)
        refused("restore write fails", case, (*restore_args, good), "st-flash write failed with code 255")
        state_of(case, write_fails=False)
        passes(case, (*restore_args, good), after)
        refused("restore before snapshot after", case, ("verify",), "manual restore used")

        case = make()
        passes(case, ("identify",), before, ("hwcheck",), after)
        (case / "run" / "hwcheck" / "RESULT.json").unlink()
        refused("RESULT.json absent", case, ("verify",), "unknown (it did not end normally)")

        for probes in (0, 2):
            case = make()
            passes(case, ("identify",))
            state_of(case, probes=probes)
            refused(f"dap with {probes} probes", case, ("dap",), "exactly one ST-LINK")

    say(f"self-test: {'PASS' if not bad else 'FAIL: ' + ', '.join(bad)}")
    return 1 if bad else 0


# -- command line ---------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     allow_abbrev=False)
    parser.add_argument("--dry-run", action="store_true", help="print the commands, run nothing")
    parser.add_argument("--self-test", action="store_true", help="exercise the logic with fake tools")
    subs = parser.add_subparsers(dest="command")
    helps = {"identify": "read only; creates the run directory (st-info --probe --hot-plug: no reset)",
             "snapshot": "read flash and option bytes twice", "hwcheck": "run upstream hw_check.sh",
             "verify": "compare before and after, write VERDICT.txt",
             "inspect-g031": "offline: show the option bytes of snapshot before", "restore": "manual rescue: write an image back",
             "dap": "build and run upstream dap_check.c"}
    for name, text in helps.items():
        sub = subs.add_parser(name, help=text, description=text, allow_abbrev=False)
        sub.add_argument("--board", required=True, choices=BOARDS)
        if name == "identify":
            sub.add_argument("--run-dir", help="default: runs/<board>-<UTC time>")
        else:
            sub.add_argument("--run", help="run directory created by `identify`")
        if name not in ("verify", "inspect-g031"):
            sub.add_argument("--allow-reset", action="store_true",
                             help="g031: do not add --hot-plug to st-flash, allow --connect-under-reset")
            sub.add_argument("--st-flash-opt", action="append", default=[], metavar="OPT",
                             help="--st-flash-opt=--connect-under-reset, --hot-plug or --freq=<kHz>")
        if name == "hwcheck":
            sub.add_argument("--owner-confirmed-reprogrammable", action="store_true",
                             help=f"the owner answered yes to: {QUESTION}")
            sub.add_argument("--no-tty-ok", action="store_true", help="run without a terminal")
            sub.add_argument("--owner-accepts-option-byte-change", action="store_true",
                             help="g031: the owner accepts that NRST_MODE may be reprogrammed")
        if name == "snapshot":
            sub.add_argument("--label", required=True, choices=("before", "after", "recheck"))
        if name == "verify":
            sub.add_argument("--read-only", action="store_true", help="compare each recheck with before")
        if name == "restore":
            sub.add_argument("--file", required=True, help="backup image of the whole flash")
            sub.add_argument("--confirm-chipid", required=True, help="chip id of the target, e.g. 0x466")
            sub.add_argument("--force-foreign-image", action="store_true",
                             help="write a file that is not before/flash.bin of this run")
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    if not args.command:
        parser.error("a sub-command or --self-test is required")

    try:
        opts = getattr(args, "st_flash_opt", [])
        for opt in opts:
            if not ALLOWED_OPT.fullmatch(opt):
                raise Refused(f"option not allowed: {opt}")
        script_opts = opts
        if args.board == "g031" and not getattr(args, "allow_reset", False):
            if "--connect-under-reset" in opts:
                raise Refused("g031: --connect-under-reset resets the target (--allow-reset overrides)")
            if "--hot-plug" not in opts:
                opts = [*opts, "--hot-plug"]
        if args.command == "identify":
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            path = Path(args.run_dir) if args.run_dir else HERE / "runs" / f"{args.board}-{stamp}"
        elif args.run:
            path = Path(args.run)
        elif args.dry_run:
            path = Path("<run>")
        else:
            raise Refused("--run is required")
        if not args.dry_run:
            path = path.resolve()
            if args.command != "identify":
                if not (path / "RUN.json").is_file():
                    raise Refused("not a run directory (no RUN.json)")
                info = json.loads((path / "RUN.json").read_text())
                if info["board"] != args.board:
                    raise Refused(f"this run directory belongs to board {info['board']}")
                if info["test_tools"] != bool(TEST_DIR):
                    raise Refused(f"real and test tools cannot share a run directory, check {TEST_ENV}")
            missing = [n for n in ("st-flash", "st-info") if not (bin_dir() / n).is_file()]
            if missing:
                raise Refused(f"missing tools: {', '.join(missing)}")
        if TEST_DIR:
            say("TEST TOOLS IN USE: no hardware is touched")
        run = Run(path, args.board, opts, args.dry_run, script_opts)
        if args.dry_run:
            say("# <work> is the directory above bench/, <serial> the probe serial; nothing is run")
        if args.command == "identify":
            return identify(run)
        if args.command == "snapshot":
            return snapshot(run, args.label)
        if args.command == "hwcheck":
            return hwcheck(run, args.owner_confirmed_reprogrammable, args.no_tty_ok,
                           args.owner_accepts_option_byte_change)
        if args.command == "inspect-g031":
            return inspect_g031(run)
        if args.command == "verify":
            return verify_read_only(run) if args.read_only else verify(run)
        if args.command == "restore":
            return restore(run, args.file, args.confirm_chipid, args.force_foreign_image)
        return dap(run)
    except Refused as why:
        say(f"REFUSED: {why}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
