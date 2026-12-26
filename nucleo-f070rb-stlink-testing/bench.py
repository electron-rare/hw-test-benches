#!/usr/bin/env python3
"""Hardware test bench for the stlink `testing` branch on a NUCLEO-F070RB.

Covers the parts of the upstream test list (stlink-org/stlink issue 1519)
that an on-board ST-LINK/V2-1 with an STM32F070RB can answer:

  probe   : connect, connect under reset, hot plug, SWD frequencies, target
            information, two full flash read-outs (the backup). No flash or
            option write; it does reset, halt and resume the target.
  flash   : program / read back with odd lengths, range check, page erase,
            mass erase, Intel HEX and binary images, reset.
  gdb     : st-util with gdb (load, breakpoint, stepi, watchpoint, memory
            write, monitor reset / jtag_reset, reconnect with --multi).
  restore : write the backup taken by `probe` back and compare it.

Not covered: WAIT retries, DP/AP register access, several adapters. The SWD
frequency steps show that a read succeeds with each setting requested; the
clock on the wire is not measured. Writes shorter than 10 bytes are left out:
st-flash only writes at the start of a page and then starts the core at the
word found at offset 4, which such a write leaves erased.

Safety rules built into the script:
  * nothing here writes option bytes; the option area is compared with its
    backup before every writing phase and at the end of a writing run;
  * the firmware files are copied into the run directory and validated
    there: every address of the HEX and ELF images is inside the main flash;
  * exactly one ST-LINK must be plugged in, and it must report an STM32F07x
    (chip id 0x448, 128 KiB flash, 2 KiB pages, 16 KiB SRAM);
  * `flash`, `gdb` and `restore` need --write and a backup that was read
    twice with the same digest through the ST-LINK that is plugged in now;
    the board is identified again before each of these phases;
  * a failed step ends its phase; when `restore` is requested it still runs.

Layout of --run-dir:
  backup/            flash backup, option bytes, identity (shared by all runs)
  exec-<timestamp>/  steps/*.log, RESULTS.tsv, VERDICT.txt for one invocation

A step that times out always counts as a failure, also an informational one.
Exit code 0 only if every step of this invocation passed.
Standard library only. Run it with `python3 -I`.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import random
import re
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

FLASH_BASE = 0x08000000
FLASH_SIZE = 0x20000  # 128 KiB, STM32F070RB
PAGE_SIZE = 0x800  # config/chips/F07x.chip: flash_pagesize
SRAM_BASE = 0x20000000
SRAM_SIZE = 0x4000  # config/chips/F07x.chip: sram_size
OPTION_BASE = 0x1FFFF800  # config/chips/F07x.chip: option_base
OPTION_SIZE = 0x10  # config/chips/F07x.chip: option_size
SCRATCH = 0x08010000  # page aligned, far above the 228 byte test image
LAST_PAGE = FLASH_BASE + FLASH_SIZE - PAGE_SIZE
GDB_PORT = 4242
ERR_EXIT = 255  # the tools return -1 on a handled error

# ST-LINK/V2 table in src/stlink-lib/usb.c (swdclk_v2), in kHz, plus the
# default 1800 kHz and 4000 kHz; "4M" is the MHz spelling of 4000.
SWD_FREQS = ["5", "15", "25", "50", "100", "125", "240", "480", "950", "1200", "1800", "4000", "4M"]

ODD_SIZES = [11, 13, 15, 255, 1023, 1025, 2047, 2049, 4097, 12345]

# Log lines that mean a step did not do what it claims (usb.c, device.c, common_flash.c).
BAD_NRST = ["NRST is not connected", "failed to drive NRST low", "NRST could not be released"]
# usb.c logs "<command> wait error (..), delaying .. us and retry" for a WAIT answer
# that is retried; every other line naming the frequency command is an error.
BAD_SET_FREQ = re.compile(r"SWD_SET_FREQ (?!wait error \(0x[0-9A-Fa-f]+\), delaying \d+ us and retry)")
BAD_CONNECT = [*BAD_NRST, "does not support frequency setup", BAD_SET_FREQ]
# target.c: a hard reset that logs one of these still returns success.
BAD_RESET = ["Reset: failed to drive NRST low", "Reset failed: NRST could not be released",
             "Reset: system reset command of the ST-LINK failed"]
BAD_WRITE = ["the core is not started", "the image was not started", "Failed to start the core"]


def pages(nbytes: int) -> int:
    """Size rounded up to whole flash pages."""
    return -(-nbytes // PAGE_SIZE) * PAGE_SIZE


def make_payload(rng: random.Random, size: int, addr: int) -> bytes:
    """Random payload of at least 10 bytes whose word at offset 4 is a controlled reset vector.

    After a successful write st-flash loads the word at <addr>+4 into PC and
    starts the core (fwrite_finalize_checked() in common_flash.c). That word
    points at a `b .` instruction placed at offset 8, so the core spins in a
    known place.
    """
    if size < 10:
        raise ValueError("payload too short to carry its own reset vector")
    data = bytearray(rng.randbytes(size))
    data[4:8] = ((addr + 8) | 1).to_bytes(4, "little")
    data[8:10] = (0xE7FE).to_bytes(2, "little")  # b .
    return bytes(data)


def parse_ihex(path: Path) -> dict[int, int]:
    """Address -> byte map of an Intel HEX file. Rejects overlaps and unknown records."""
    mem: dict[int, int] = {}
    upper = 0
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line:
            continue
        if not line.startswith(":"):
            raise ValueError(f"not an Intel HEX record: {line!r}")
        rec = bytes.fromhex(line[1:])
        if len(rec) < 5 or sum(rec) & 0xFF:
            raise ValueError(f"bad record or checksum: {line!r}")
        count, offset, rtype, data = rec[0], int.from_bytes(rec[1:3], "big"), rec[3], rec[4:-1]
        if count != len(data):
            raise ValueError(f"bad length: {line!r}")
        if rtype == 0x00:
            for i, byte in enumerate(data):
                addr = (upper << 16) + offset + i
                if addr in mem:
                    raise ValueError(f"address {addr:#010x} written twice")
                mem[addr] = byte
        elif rtype == 0x04:
            upper = int.from_bytes(data, "big")
        elif rtype not in (0x01, 0x05):
            raise ValueError(f"unsupported record type {rtype:#04x}")
    return mem


def elf_load_image(path: Path) -> dict[int, int]:
    """Address -> byte map of what `load` writes: the PT_LOAD segments at their physical address."""
    blob = path.read_bytes()
    if blob[:6] != b"\x7fELF\x01\x01":
        raise ValueError("not a 32-bit little-endian ELF file")
    phoff, = struct.unpack_from("<I", blob, 28)
    phentsize, phnum = struct.unpack_from("<HH", blob, 42)
    mem: dict[int, int] = {}
    for i in range(phnum):
        p_type, p_offset, _vaddr, p_paddr, p_filesz = struct.unpack_from("<IIIII", blob, phoff + i * phentsize)
        if p_type != 1:  # PT_LOAD
            continue
        for j in range(p_filesz):
            if p_paddr + j in mem:
                raise ValueError(f"address {p_paddr + j:#010x} loaded twice")
            mem[p_paddr + j] = blob[p_offset + j]
    return mem


def image_matches(mem: dict[int, int], image: bytes) -> bool:
    """True if <mem> is exactly <image> placed at the start of the main flash."""
    return (0 < len(image) <= FLASH_SIZE and len(mem) == len(image)
            and all(mem.get(FLASH_BASE + i) == byte for i, byte in enumerate(image)))


def markers_ok(out: str, expected: dict[str, int]) -> tuple[bool, str]:
    """Each NAME=value line must appear exactly once with the expected number."""
    notes = []
    for name, want in expected.items():
        found = re.findall(rf"^{re.escape(name)}=(\S+)$", out, re.M)
        if len(found) != 1:
            notes.append(f"{name}: found {len(found)} time(s), want once")
            continue
        try:
            got = int(found[0], 0)
        except ValueError:
            notes.append(f"{name}: {found[0]!r} is not a number")
            continue
        if got != want:
            notes.append(f"{name}: got {got:#x}, want {want:#x}")
    return not notes, "; ".join(notes) or "all markers have the expected value"


class Abort(Exception):
    """A phase cannot go on (the reason is already recorded as a failed step)."""


class Bench:
    def __init__(self, args: argparse.Namespace) -> None:
        self.bin = Path(args.stlink_bin).resolve()
        self.chips = Path(args.chips_dir).resolve()
        self.gdb = Path(args.gdb).resolve()
        root = Path(args.run_dir).resolve()
        self.backup_dir = root / "backup"
        stamp = time.strftime("exec-%Y%m%d-%H%M%S")
        self.run = root / stamp
        suffix = 1
        while self.run.exists():  # two invocations within the same second
            suffix += 1
            self.run = root / f"{stamp}-{suffix}"
        self.steps = self.run / "steps"
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.steps.mkdir(parents=True)
        # Private copies: what is validated below is what is written later.
        self.fw = self.run / "fw"
        self.fw.mkdir()
        for name in ("fw.bin", "fw.hex", "fw.elf"):
            shutil.copyfile(Path(args.fw_dir).resolve() / name, self.fw / name)
            (self.fw / name).chmod(0o444)
        self.image = (self.fw / "fw.bin").read_bytes()
        self.results = self.run / "RESULTS.tsv"
        self.results.write_text("step\tname\trc\tverdict\tseconds\tcommand\n")
        self.n = 0
        self.failed: list[str] = []
        self.serial: str | None = None
        self.wrote = False
        self.env = dict(os.environ, STLINK_CHIPS_DIR=str(self.chips))

    # -- plumbing ---------------------------------------------------------

    def tool(self, name: str) -> str:
        return str(self.bin / name)

    def flash_cmd(self, *args: str) -> list[str]:
        """st-flash bound to the identified probe, with the debug log upstream asks for."""
        if self.serial is None:
            raise Abort("probe not identified")
        return [self.tool("st-flash"), "--debug", "--serial", self.serial, *args]

    def record(self, name: str, rc, verdict: str, secs: float, cmd: str) -> None:
        with self.results.open("a") as fh:
            fh.write(f"{self.n:03d}\t{name}\t{rc}\t{verdict}\t{secs:.1f}\t{cmd}\n")
        print(f"[{self.n:03d}] {verdict:8s} rc={rc!s:8s} {secs:6.1f}s  {name}", flush=True)
        if verdict not in ("PASS", "INFO"):
            self.failed.append(f"{self.n:03d} {name} ({verdict})")

    @staticmethod
    def reap(proc: subprocess.Popen, sig: int = signal.SIGTERM) -> None:
        """End a child this script started. SIGTERM or SIGINT first: st-flash and
        st-util leave debug mode in their signal handlers."""
        if proc.poll() is None:
            proc.send_signal(sig)
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()

    def step(self, name: str, cmd: list[str], rc_expected: int | None = 0, timeout: int = 90,
             contains: list[str] | None = None, absent: list | None = None) -> tuple[bool, str]:
        """Run one command and judge it.

        rc_expected=None records the step as INFO. Otherwise the exit code must
        equal rc_expected, every string of `contains` must be in the output and
        none of `absent` (strings or compiled patterns). A timeout is always a failure.
        """
        self.n += 1
        log = self.steps / f"{self.n:03d}-{name}.log"
        shown = shlex.join(cmd)
        start = time.monotonic()
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=self.env, cwd=self.run)
        try:
            try:
                raw, _ = proc.communicate(timeout=timeout)
                rc: int | str = proc.returncode
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    raw, _ = proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    raw, _ = proc.communicate()
                rc = "timeout"
        except BaseException:  # Ctrl-C: do not leave a child that owns the probe
            self.reap(proc)
            raise
        secs = time.monotonic() - start
        out = raw.decode("utf-8", "replace")
        notes: list[str] = []
        if rc == "timeout":
            verdict = "TIMEOUT"
        elif rc_expected is None:
            verdict = "INFO"
        else:
            verdict = "PASS"
            if rc != rc_expected:
                verdict = "FAIL"
                notes.append(f"exit code {rc}, expected {rc_expected}")
            for text in contains or []:
                if text not in out:
                    verdict = "FAIL"
                    notes.append(f"missing expected text: {text!r}")
            for bad in absent or []:
                hit = bad.search(out) if isinstance(bad, re.Pattern) else bad in out
                if hit:
                    verdict = "FAIL"
                    notes.append(f"unexpected text: {getattr(bad, 'pattern', bad)!r}")
        log.write_text(f"$ {shown}\n# rc={rc} seconds={secs:.1f} verdict={verdict}\n"
                       + "".join(f"# {note}\n" for note in notes) + out)
        self.record(name, rc, verdict, secs, shown)
        return verdict in ("PASS", "INFO"), out

    def check(self, name: str, ok: bool, detail: str) -> bool:
        """Record a check computed by this script (no external command)."""
        self.n += 1
        (self.steps / f"{self.n:03d}-{name}.log").write_text(detail + "\n")
        self.record(name, "-", "PASS" if ok else "FAIL", 0.0, detail)
        return ok

    def need(self, ok: bool, why: str) -> None:
        if not ok:
            raise Abort(why)

    # -- helpers ----------------------------------------------------------

    @staticmethod
    def sha(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def write_file(self, tag: str, data: bytes) -> Path:
        path = self.run / f"payload-{tag}.bin"
        path.write_bytes(data)
        return path

    def read_mem(self, name: str, dest: Path, addr: int, size: int, extra: list[str] | None = None,
                 timeout: int = 120, contains: list[str] | None = None, absent: list | None = None) -> bool:
        """Read <size> bytes at <addr> into <dest>; a missing or short file is a failure."""
        if dest.exists():
            dest.unlink()
        ok, _ = self.step(name, self.flash_cmd(*(extra or []), "read", str(dest), f"0x{addr:08x}", f"0x{size:x}"),
                          timeout=timeout, contains=contains, absent=absent)
        if ok and not (dest.exists() and dest.stat().st_size == size):
            got = dest.stat().st_size if dest.exists() else None
            return self.check(f"{name}-file", False, f"read reported success but the file holds {got} bytes, want {size}")
        return ok

    def same(self, name: str, got: Path, want: bytes) -> bool:
        data = got.read_bytes() if got.exists() else b""
        first = next((i for i, (a, b) in enumerate(zip(data, want)) if a != b), None)
        return self.check(name, data == want,
                          f"got {len(data)} bytes, want {len(want)} bytes, first difference at offset {first}")

    def backup(self) -> Path:
        return self.backup_dir / "flash-a.bin"

    def backup_identity(self) -> dict[str, str]:
        path = self.backup_dir / "IDENTITY.txt"
        if not path.exists():
            return {}
        return dict(line.split(" ", 1) for line in path.read_text().splitlines() if " " in line)

    def backup_trusted(self) -> bool:
        """Two equal full read-outs whose digest is the recorded one, and a 16-byte option baseline."""
        a, b, opt = self.backup(), self.backup_dir / "flash-b.bin", self.backup_dir / "option-bytes.bin"
        ident = self.backup_identity()
        return (a.exists() and b.exists() and opt.exists() and a.stat().st_size == FLASH_SIZE
                and b.stat().st_size == FLASH_SIZE and opt.stat().st_size == OPTION_SIZE
                and self.sha(a) == self.sha(b) == ident.get("sha256") and bool(ident.get("serial")))

    def identify(self) -> None:
        """Exactly one ST-LINK, and the target is the expected STM32F07x. Sets self.serial."""
        self.serial = None
        ok, out = self.step("identify", [self.tool("st-info"), "--probe"],
                            contains=["Found 1 stlink programmers", "chipid:     0x448",
                                      f"flash:      {FLASH_SIZE} (pagesize: {PAGE_SIZE})", f"sram:       {SRAM_SIZE}"])
        self.need(ok, "unplug every other ST-LINK; the target must be an STM32F070RB")
        serial = re.search(r"^\s*serial:\s+(\S+)\s*$", out, re.M)
        version = re.search(r"^\s*version:\s+(V\d+J(\d+)\S*)\s*$", out, re.M)
        self.need(self.check("identify-serial", bool(serial) and bool(version),
                             "serial and ST-LINK firmware version parsed from st-info --probe"), "no serial or version")
        # src/stlink-lib/stlink_hw.c: setting the SWD frequency needs JTAG firmware J22 or later.
        self.need(self.check("identify-firmware", int(version.group(2)) >= 22,
                             f"ST-LINK firmware {version.group(1)}; frequency setup needs J22 or later"),
                  "ST-LINK firmware too old for this bench")
        self.serial = serial.group(1)
        (self.run / "IDENTITY.txt").write_text(f"serial {self.serial}\nversion {version.group(1)}\n")

    def same_board_as_backup(self) -> None:
        self.need(self.check("backup-trusted", self.backup_trusted(),
                             "two full read-outs match the recorded sha256, option baseline present"),
                  "no trusted backup: run the probe phase first")
        self.need(self.check("backup-same-probe", self.backup_identity().get("serial") == self.serial,
                             "the backup was read through the ST-LINK that is plugged in now"),
                  "the backup comes from another probe")

    def read_option_bytes(self, tag: str) -> Path:
        """Plain memory read of the option area. This script never writes it."""
        dest = self.run / f"option-{tag}.bin"
        self.need(self.read_mem(f"option-read-{tag}", dest, OPTION_BASE, OPTION_SIZE), "cannot read the option area")
        return dest

    def option_bytes_unchanged(self, tag: str) -> bool:
        return self.same(f"option-bytes-unchanged-{tag}", self.read_option_bytes(tag),
                         (self.backup_dir / "option-bytes.bin").read_bytes())

    # -- phases -----------------------------------------------------------

    def self_test(self) -> bool:
        """Known-good and known-bad cases for the helpers the verdicts rely on,
        and validation of the firmware copies before anything touches the board."""
        payload = make_payload(random.Random(1), 64, SCRATCH)
        hexmap = parse_ihex(self.fw / "fw.hex")
        elfmap = elf_load_image(self.fw / "fw.elf")
        option_map = {OPTION_BASE + i: 0xFF for i in range(4)}
        text = "A=0x400\nB=0\nC=0x4000\nA2=0x400\nA2=0x400\n"
        good, _ = markers_ok(text, {"A": 0x400, "B": 0})
        longer, _ = markers_ok(text, {"C": 0x400})  # 0x4000 must not pass as 0x400
        twice, _ = markers_ok(text, {"A2": 0x400})
        missing, _ = markers_ok(text, {"D": 1})
        vec = int.from_bytes(self.image[4:8], "little")
        retry_line = "DEBUG usb.c: SWD_SET_FREQ wait error (0x14), delaying 100 us and retry\n"
        error_line = "DEBUG usb.c: SWD_SET_FREQ wait error (0x14)\n"
        checks = [
            ("selftest-markers", good and not longer and not twice and not missing,
             "marker lines: exact value passes; longer number, duplicate and missing marker fail"),
            ("selftest-payload", payload[4:8] == (SCRATCH + 9).to_bytes(4, "little") and payload[8:10] == b"\xfe\xe7",
             "payload carries a reset vector that points at its own `b .`"),
            ("selftest-set-freq-pattern", not BAD_SET_FREQ.search(retry_line) and bool(BAD_SET_FREQ.search(error_line))
             and bool(BAD_SET_FREQ.search("SWD_SET_FREQ send request failed: LIBUSB_ERROR_IO\n")),
             "frequency command: a retried WAIT is accepted, a final wait error and a transfer error are not"),
            ("selftest-pages", pages(1) == PAGE_SIZE and pages(PAGE_SIZE) == PAGE_SIZE and pages(PAGE_SIZE + 1) == 2 * PAGE_SIZE,
             "page rounding"),
            ("selftest-image-check", image_matches({FLASH_BASE + i: b for i, b in enumerate(self.image)}, self.image)
             and not image_matches(option_map, bytes([0xFF] * 4)) and not image_matches({}, self.image),
             "image check: accepts the image itself, rejects an image at the option base and an empty one"),
            # The addresses inside fw.hex and fw.elf are the only write addresses this script does not set itself.
            ("selftest-ihex-in-main-flash", image_matches(hexmap, self.image),
             f"fw.hex holds exactly the {len(self.image)} bytes of fw.bin from {FLASH_BASE:#010x}"),
            ("selftest-elf-in-main-flash", image_matches(elfmap, self.image),
             f"the loadable segments of fw.elf are exactly fw.bin from {FLASH_BASE:#010x}"),
            ("selftest-image-vectors", int.from_bytes(self.image[0:4], "little") == SRAM_BASE + SRAM_SIZE
             and FLASH_BASE < vec < FLASH_BASE + len(self.image) and vec & 1 == 1,
             "test image: initial SP at the top of SRAM, Thumb reset vector inside the image"),
        ]
        return all([self.check(name, ok, detail) for name, ok, detail in checks])

    def phase_probe(self) -> None:
        info = self.tool("st-info")
        for tool in ("st-info", "st-flash", "st-util"):
            self.step(f"version-{tool}", [self.tool(tool), "--version"])
        self.identify()

        # st-info: exact values, a target that is not connected reads as zero.
        self.step("info-probe-under-reset", [info, "--probe", "--connect-under-reset"], contains=["chipid:     0x448"])
        self.step("info-probe-hot-plug", [info, "--probe", "--hot-plug"], contains=["chipid:     0x448"])
        for what, want in (("chipid", "0x0448"), ("flash", f"0x{FLASH_SIZE:x}"), ("pagesize", f"0x{PAGE_SIZE:x}"),
                           ("sram", f"0x{SRAM_SIZE:x}"), ("descr", "STM32F07x"), ("serial", self.serial)):
            self.step(f"info-{what}", [info, f"--{what}"], contains=[want])
        self.step("info-voltage", [info, "--voltage"], rc_expected=None)

        # Reference read at the default frequency; the connection variants and
        # every SWD frequency must read the same 256 bytes. st-info hides the
        # log, so these use st-flash --debug.
        ref = self.run / "ref256.bin"
        self.need(self.read_mem("ref-read-256", ref, FLASH_BASE, 0x100, absent=BAD_CONNECT), "cannot read the flash")
        want = ref.read_bytes()

        def read_variant(tag: str, extra: list[str], absent: list, contains: list[str] | None = None) -> None:
            dest = self.run / f"read-{tag}.bin"
            if self.read_mem(f"read-{tag}", dest, FLASH_BASE, 0x100, extra=extra, timeout=180,
                             contains=contains, absent=absent):
                self.same(f"compare-{tag}", dest, want)

        read_variant("under-reset", ["--connect-under-reset"], BAD_CONNECT)
        read_variant("hot-plug", ["--hot-plug"], BAD_CONNECT)
        for freq in SWD_FREQS:
            read_variant(f"freq-{freq}", [f"--freq={freq}"], [*BAD_CONNECT, "Unable to match requested speed"])
        # 777 kHz is not in the table: the closest entry is 950 kHz.
        read_variant("freq-unlisted-777", ["--freq=777"], BAD_CONNECT,
                     ["Unable to match requested speed 777 kHz, using 950 kHz"])

        # Known-bad inputs: a handled error with its own message, not just any failure.
        self.step("bad-freq-rejected", [info, "--chipid", "--freq=1x"], rc_expected=ERR_EXIT,
                  contains=["Incorrect argument: --freq=1x"])
        self.step("bad-serial-rejected", [self.tool("st-flash"), "--debug", "--serial", "00DEADBEEF00DEADBEEF0000",
                                          "read", str(self.run / "never.bin"), f"0x{FLASH_BASE:08x}", "4"],
                  rc_expected=ERR_EXIT, contains=["Couldn't find any ST-Link devices"])

        self.step("option-word-read", self.flash_cmd("--area=option", "read"), rc_expected=None)

        if self.backup_trusted():
            self.same_board_as_backup()  # an existing backup is never overwritten
            self.option_bytes_unchanged("probe")
            return
        self.need(self.check("backup-dir-empty", not any(self.backup_dir.iterdir()),
                             f"{self.backup_dir} holds no partial backup"),
                  "an incomplete backup exists: inspect it and move it away by hand")
        # Read into the run directory, publish to backup/ only once everything agrees.
        a, b = self.run / "flash-a.bin", self.run / "flash-b.bin"
        self.need(self.read_mem("backup-read-a", a, FLASH_BASE, FLASH_SIZE), "backup read failed")
        self.need(self.read_mem("backup-read-b", b, FLASH_BASE, FLASH_SIZE), "backup read failed")
        opt = self.read_option_bytes("at-backup")
        self.need(self.check("backup-two-reads-equal", self.sha(a) == self.sha(b), f"sha256 a={self.sha(a)} b={self.sha(b)}"),
                  "the two read-outs differ")
        for src, name in ((a, "flash-a.bin"), (b, "flash-b.bin"), (opt, "option-bytes.bin")):
            shutil.copyfile(src, self.backup_dir / name)
        (self.backup_dir / "IDENTITY.txt").write_text((self.run / "IDENTITY.txt").read_text() + f"sha256 {self.sha(a)}\n")
        self.need(self.check("backup-published", self.backup_trusted(), f"backup stored in {self.backup_dir}"),
                  "backup not usable")

    def write_check(self, tag: str, payload: bytes, addr: int, extra: list[str] | None = None) -> None:
        """Write, then read back whole pages: the payload followed by erased bytes."""
        back = self.run / f"readback-{tag}.bin"
        self.wrote = True
        ok, _ = self.step(f"write-{tag}", self.flash_cmd(*(extra or []), "write", str(self.write_file(tag, payload)),
                                                         f"0x{addr:08x}"), timeout=180, absent=BAD_WRITE)
        span = pages(len(payload))
        self.need(ok and self.read_mem(f"read-{tag}", back, addr, span), f"write {tag} failed")
        self.need(self.same(f"compare-{tag}", back, payload + b"\xff" * (span - len(payload))), f"read-back {tag} differs")

    def erase_check(self, tag: str, addr: int, size: int, allow_blank: bool = False) -> None:
        """Page erase of a range that holds data beforehand, then it must read as 0xFF."""
        before = self.run / f"before-erase-{tag}.bin"
        self.need(self.read_mem(f"read-before-erase-{tag}", before, addr, size), "read failed")
        if before.read_bytes() == b"\xff" * size and allow_blank:
            self.check(f"erase-{tag}-skipped", True, "the range is already blank: no erase to prove, nothing erased")
            return
        self.need(self.check(f"not-blank-before-erase-{tag}", before.read_bytes() != b"\xff" * size,
                             "the range holds data, so the erase has something to prove"), "range already blank")
        self.wrote = True
        ok, _ = self.step(f"erase-{tag}", self.flash_cmd("erase", f"0x{addr:08x}", f"0x{size:x}"), timeout=120)
        back = self.run / f"readback-erase-{tag}.bin"
        self.need(ok and self.read_mem(f"read-erase-{tag}", back, addr, size), f"erase {tag} failed")
        self.need(self.same(f"compare-erase-{tag}", back, b"\xff" * size), f"range {tag} not erased")

    def phase_flash(self) -> None:
        rng = random.Random(0x1519)  # fixed seed: the payloads are reproducible

        for size in ODD_SIZES:
            self.write_check(f"len{size}", make_payload(rng, size, SCRATCH), SCRATCH)

        # Odd length that ends one byte into the last page of the flash.
        self.write_check("tail2049", make_payload(rng, 2049, LAST_PAGE - PAGE_SIZE), LAST_PAGE - PAGE_SIZE)

        # Known-bad: 4097 bytes from the last page run past the end of the flash.
        # The tool must refuse before erasing anything: the page is compared.
        page_before = self.run / "last-page-before-overrun.bin"
        self.need(self.read_mem("read-last-page-before", page_before, LAST_PAGE, PAGE_SIZE), "read failed")
        self.step("write-overrun-rejected",
                  self.flash_cmd("write", str(self.write_file("overrun", make_payload(rng, 4097, LAST_PAGE))),
                                 f"0x{LAST_PAGE:08x}"),
                  rc_expected=ERR_EXIT, contains=["The size exceeds the size of the flash"], timeout=180)
        page_after = self.run / "last-page-after-overrun.bin"
        self.need(self.read_mem("read-last-page-after", page_after, LAST_PAGE, PAGE_SIZE), "read failed")
        self.need(self.same("last-page-untouched", page_after, page_before.read_bytes()),
                  "the rejected write changed the last page")

        # Known-bad: st-flash only writes from the start of a page. The page is compared.
        page_before = self.run / "scratch-before-unaligned.bin"
        self.need(self.read_mem("read-scratch-before-unaligned", page_before, SCRATCH, PAGE_SIZE), "read failed")
        self.step("write-unaligned-rejected",
                  self.flash_cmd("write", str(self.write_file("unaligned", make_payload(rng, 16, SCRATCH + 4))),
                                 f"0x{SCRATCH + 4:08x}"),
                  rc_expected=ERR_EXIT, contains=["addr not a multiple of current pagesize"], timeout=120)
        page_after = self.run / "scratch-after-unaligned.bin"
        self.need(self.read_mem("read-scratch-after-unaligned", page_after, SCRATCH, PAGE_SIZE), "read failed")
        self.need(self.same("scratch-page-untouched", page_after, page_before.read_bytes()),
                  "the rejected write changed the page")

        self.erase_check("two-pages", SCRATCH, 2 * PAGE_SIZE)

        # Mass erase (MER on the main flash only). The last pages still hold the
        # tail2049 payload, so the erase has something to prove.
        tail = self.run / "before-mass-erase-tail.bin"
        self.need(self.read_mem("read-before-mass-erase", tail, LAST_PAGE - PAGE_SIZE, 2 * PAGE_SIZE), "read failed")
        self.need(self.check("not-blank-before-mass-erase", tail.read_bytes() != b"\xff" * (2 * PAGE_SIZE),
                             "the flash holds data before the mass erase"), "flash already blank")
        ok, _ = self.step("mass-erase", self.flash_cmd("erase"), timeout=180)
        back = self.run / "readback-mass-erase.bin"
        self.need(ok and self.read_mem("read-mass-erase", back, FLASH_BASE, FLASH_SIZE), "mass erase failed")
        self.need(self.same("compare-mass-erase", back, b"\xff" * FLASH_SIZE), "flash not blank after the mass erase")

        # Test image as Intel HEX (addresses validated by the self test), then as binary.
        ok, _ = self.step("write-ihex", self.flash_cmd("--reset", "--format", "ihex", "write", str(self.fw / "fw.hex")),
                          timeout=120, absent=BAD_WRITE)
        back = self.run / "readback-ihex.bin"
        self.need(ok and self.read_mem("read-ihex", back, FLASH_BASE, PAGE_SIZE), "HEX write failed")
        self.need(self.same("compare-ihex", back, self.image + b"\xff" * (PAGE_SIZE - len(self.image))), "HEX image differs")
        # Erase it again so that the binary write cannot pass on leftover content.
        self.erase_check("page0-before-bin", FLASH_BASE, PAGE_SIZE)
        self.write_check("fw-bin-reset", self.image, FLASH_BASE, extra=["--reset"])
        self.step("reset", self.flash_cmd("reset"))

    def port_is_free(self) -> bool:
        with socket.socket() as sock:
            sock.settimeout(0.5)
            return sock.connect_ex(("127.0.0.1", GDB_PORT)) != 0

    def start_st_util(self, tag: str, extra: list[str]) -> tuple[subprocess.Popen, Path]:
        self.need(self.check(f"st-util-{tag}-port-free", self.port_is_free(),
                             f"nothing else listens on 127.0.0.1:{GDB_PORT}"), "the gdb port is taken")
        log = self.steps / f"st-util-{tag}.log"
        cmd = [self.tool("st-util"), "-v", "-p", str(GDB_PORT), "--serial", self.serial, *extra]
        with log.open("wb") as fh:
            fh.write(f"$ {shlex.join(cmd)}\n".encode())
            fh.flush()
            proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT, env=self.env, cwd=self.run)
        try:
            ready = self.wait_listening(proc, log, 1, f"st-util-{tag}-listening")
        except BaseException:
            self.reap(proc, signal.SIGINT)
            raise
        if not ready:
            self.reap(proc, signal.SIGINT)
            raise Abort("st-util did not start listening")
        return proc, log

    def wait_listening(self, proc: subprocess.Popen, log: Path, count: int, name: str) -> bool:
        """Wait until st-util has logged "Listening at" <count> times (no probe connection is made)."""
        deadline = time.monotonic() + 20
        seen = 0
        while time.monotonic() < deadline and proc.poll() is None:
            seen = log.read_text(errors="replace").count("Listening at *:")
            if seen >= count:
                break
            time.sleep(0.2)
        return self.check(name, seen >= count and proc.poll() is None,
                          f"st-util pid {proc.pid}: 'Listening at' logged {seen} time(s), want {count}; exit code {proc.poll()}")

    def gdb_batch(self, name: str, commands: list[str], contains: list[str], markers: dict[str, int],
                  rc_expected: int | None = 0) -> tuple[bool, str]:
        """Run a gdb script. gdb -batch stops at the first failing command with exit code 1;
        the END marker proves that the script ran to its end."""
        script = self.run / f"{name}.gdb"
        script.write_text("\n".join(["set confirm off", "set pagination off", *commands,
                                     "disconnect", 'printf "END=1\\n"']) + "\n")
        ok, out = self.step(name, [str(self.gdb), "-nx", "-batch", "-x", str(script), str(self.fw / "fw.elf")],
                            rc_expected=rc_expected, timeout=120, contains=contains if rc_expected is not None else None)
        if rc_expected is None:
            return ok, out
        marks_ok, detail = markers_ok(out, {**markers, "END": 1})
        return self.check(f"{name}-markers", marks_ok, detail) and ok, out

    def phase_gdb(self) -> None:
        # Start from an erased first page, so that `load` cannot pass on an image that is already there.
        self.erase_check("page0-before-gdb-load", FLASH_BASE, PAGE_SIZE, allow_blank=True)
        remote = f"target remote 127.0.0.1:{GDB_PORT}"
        flush = "maintenance flush register-cache"  # gdb caches registers across `monitor` commands
        in_tick = "$pc >= (unsigned long)&tick && $pc < (unsigned long)&Reset_Handler"
        in_startup = "$pc >= (unsigned long)&Reset_Handler && $pc < (unsigned long)&main"

        proc, log = self.start_st_util("multi", ["--multi"])
        try:
            _, out = self.gdb_batch("gdb-load-break-step-watch", [
                remote,
                "load",
                "compare-sections",
                'printf "VEC0=%#x\\n", *(unsigned int *)0x08000000',
                "break tick", "continue",
                "set $before = $pc", "stepi",
                'printf "STEPI_MOVED=%d\\n", $pc != $before',
                "step",
                "delete",
                # `watched` is written on passes 1024 (0x400) and 2048 (0x800): two stops, two values.
                "watch watched", "continue",
                f'printf "WATCHED=%#x\\nWATCH_PC_IN_TICK=%d\\n", watched, {in_tick}',
                "continue",
                f'printf "WATCHED_AGAIN=%#x\\nWATCH_AGAIN_PC_IN_TICK=%d\\n", watched, {in_tick}',
                "delete",
                # monitor reset: soft reset with halt. PC was inside tick() just before.
                "monitor reset", flush,
                'printf "RESET_PC_OK=%d\\n", $pc == (unsigned long)&Reset_Handler',
                # Spoil .data and .bss in RAM: only the startup code puts them back.
                "set var magic = 0", "set var loop_count = 0xF0000000",
                'printf "MAGIC_CLEARED=%#x\\nLOOP_SPOILED=%#x\\n", magic, loop_count',
                "break tick", "continue",
                'printf "MAGIC=%#x\\nLOOP_AT_BREAK=%u\\n", magic, loop_count',
                "delete",
                # monitor jtag_reset: hard reset through NRST, then halt. PC is inside
                # tick() and loop_count is spoiled: without a reset both stay as they are.
                # After a reset the core is either still in the startup code or has
                # cleared .bss again.
                "set var loop_count = 0xF0000000",
                f'printf "LOOP_SPOILED_AGAIN=%#x\\nPC_IN_TICK_BEFORE_JTAG_RESET=%d\\n", loop_count, {in_tick}',
                "monitor jtag_reset", flush,
                f'printf "JTAG_RESET_SEEN=%d\\n", loop_count < 0xF0000000 || ({in_startup})',
                "info registers pc",
            ], contains=["Breakpoint 1, tick", "Breakpoint 3, tick"],
                markers={"VEC0": SRAM_BASE + SRAM_SIZE, "STEPI_MOVED": 1, "WATCHED": 0x400, "WATCH_PC_IN_TICK": 1,
                         "WATCHED_AGAIN": 0x800, "WATCH_AGAIN_PC_IN_TICK": 1, "RESET_PC_OK": 1,
                         "MAGIC_CLEARED": 0, "LOOP_SPOILED": 0xF0000000, "MAGIC": 0x57AC0DE5, "LOOP_AT_BREAK": 0,
                         "LOOP_SPOILED_AGAIN": 0xF0000000, "PC_IN_TICK_BEFORE_JTAG_RESET": 1, "JTAG_RESET_SEEN": 1})
            # .isr_vector, .text and .data are the three loadable sections of the image.
            self.check("gdb-sections-match", out.count("matched.") == 3 and "MIS-MATCHED" not in out,
                       f"compare-sections: {out.count('matched.')} section(s) matched, want 3, none mismatched")
            # A hard reset whose commands failed still answers OK to gdb: the log tells.
            self.check("st-util-no-reset-warning", not any(bad in log.read_text(errors="replace") for bad in BAD_RESET),
                       "no failed-reset warning in the st-util log")
            # gdb asked for a write watchpoint on `watched` (0x20000008, 4 bytes).
            self.check("st-util-saw-watchpoint", "Z2,20000008,4" in log.read_text(errors="replace"),
                       "the st-util log shows the Z2 packet for the watchpoint")
            # A second `target remote` to the same server is only possible with --multi.
            if self.wait_listening(proc, log, 2, "st-util-multi-listening-again"):
                self.gdb_batch("gdb-reconnect-multi", [
                    remote, "monitor halt", flush,
                    'printf "RECONNECT_PC_IN_IMAGE=%d\\n", $pc >= 0x08000000 && $pc < 0x08000100',
                ], contains=[], markers={"RECONNECT_PC_IN_IMAGE": 1})
            # st-util has no handler for the detach packet: logged for the report, never a failure.
            if self.wait_listening(proc, log, 3, "st-util-multi-listening-third"):
                self.gdb_batch("gdb-detach-info", [remote, "detach"], contains=[], markers={}, rc_expected=None)
            # A SIGINT that reaches st-util while it resumes the core after a session
            # can leave the ST-LINK unusable until it is replugged (seen 2026-12-26,
            # repro_sigint.py). Let st-util get back to listening first.
            self.wait_listening(proc, log, 4, "st-util-multi-listening-before-stop")
            time.sleep(3.0)
        finally:
            self.reap(proc, signal.SIGINT)

        back = self.run / "readback-after-gdb-load.bin"
        if self.read_mem("read-after-gdb-load", back, FLASH_BASE, PAGE_SIZE):
            self.same("compare-after-gdb-load", back, self.image + b"\xff" * (PAGE_SIZE - len(self.image)))

        # Second server without --multi, connecting under reset: it must end with exit code 0
        # once gdb closes the connection.
        proc, log = self.start_st_util("under-reset", ["--connect-under-reset"])
        try:
            self.gdb_batch("gdb-under-reset", [
                remote, 'printf "VEC0=%#x\\n", *(unsigned int *)0x08000000', "info registers pc",
            ], contains=[], markers={"VEC0": SRAM_BASE + SRAM_SIZE})
            try:
                rc = proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                rc = None
            self.check("st-util-ends-after-disconnect", rc == 0, f"st-util without --multi: exit code {rc} after the connection closed")
            text = log.read_text(errors="replace")
            self.check("st-util-under-reset-nrst", not any(bad in text for bad in BAD_NRST),
                       "no NRST warning in the st-util log")
        finally:
            self.reap(proc, signal.SIGINT)

    def phase_restore(self) -> None:
        self.wrote = True
        ok, _ = self.step("restore-write", self.flash_cmd("--reset", "write", str(self.backup()), f"0x{FLASH_BASE:08x}"),
                          timeout=240)
        back = self.run / "readback-restore.bin"
        self.need(ok and self.read_mem("restore-read", back, FLASH_BASE, FLASH_SIZE), "restore failed")
        self.need(self.same("restore-compare", back, self.backup().read_bytes()), "the flash differs from the backup")


def main() -> int:
    here = Path(__file__).resolve().parent
    work = Path.home() / "code/_workspaces/contrib-2026-12-26"
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("phases", nargs="+", choices=["probe", "flash", "gdb", "restore"])
    ap.add_argument("--write", action="store_true", help="allow the phases that write the main flash")
    ap.add_argument("--run-dir", required=True, help="directory for the backup and the logs of each invocation")
    ap.add_argument("--stlink-bin", default=str(work / "stlink-build/bin"))
    ap.add_argument("--chips-dir", default=str(work / "stlink-src/config/chips"))
    ap.add_argument("--gdb", default=str(Path.home() / ".platformio/packages/toolchain-gccarmnoneeabi/bin/arm-none-eabi-gdb"))
    ap.add_argument("--fw-dir", default=str(here / "fw/build"))
    args = ap.parse_args()

    for path in (Path(args.stlink_bin) / "st-flash", Path(args.stlink_bin) / "st-info", Path(args.stlink_bin) / "st-util",
                 Path(args.chips_dir) / "F07x.chip", Path(args.gdb), Path(args.fw_dir) / "fw.bin",
                 Path(args.fw_dir) / "fw.hex", Path(args.fw_dir) / "fw.elf"):
        if not path.exists():
            print(f"missing: {path}", file=sys.stderr)
            return 2
    writing = [p for p in args.phases if p != "probe"]
    if writing and not args.write:
        print(f"phases {writing} write the main flash: pass --write to allow them", file=sys.stderr)
        return 2

    bench = Bench(args)
    stopped: list[str] = []

    def run_phase(phase: str) -> bool:
        """Run one phase; a failed step in it, or an Abort, stops the sequence."""
        print(f"--- phase {phase}", flush=True)
        failed_before = len(bench.failed)
        try:
            if phase != "probe":
                bench.identify()  # every writing phase checks the board again
                bench.same_board_as_backup()
                bench.need(bench.option_bytes_unchanged(f"before-{phase}"), "the option bytes differ from the backup")
            getattr(bench, f"phase_{phase}")()
        except Abort as why:
            stopped.append(f"{phase}: {why}")
            print(f"--- phase {phase} stopped: {why}", flush=True)
            return False
        except Exception as exc:  # a defect of this script must not skip the restore
            stopped.append(f"{phase}: unexpected {type(exc).__name__}: {exc}")
            bench.failed.append(f"--- {phase} (script error: {type(exc).__name__}: {exc})")
            return False
        if len(bench.failed) > failed_before:
            stopped.append(f"{phase}: ended with failed steps, later test phases skipped")
            return False
        return True

    completed = False
    selftest_ok = False
    try:
        selftest_ok = bench.self_test()
        if not selftest_ok:
            stopped.append("self test failed, nothing was run on the board")
        else:
            completed = all(run_phase(phase) for phase in ("probe", "flash", "gdb") if phase in args.phases)
    except KeyboardInterrupt:
        stopped.append("interrupted")
    finally:
        # Requested restore: not skipped because an earlier phase stopped.
        try:
            if "restore" in args.phases and selftest_ok:
                completed = run_phase("restore") and completed
            elif bench.wrote:
                print("--- the board holds test content: run the restore phase", flush=True)
        except KeyboardInterrupt:
            completed = False
            stopped.append("restore interrupted: run the restore phase again")
        # Hardware proof that the option area still holds what it held at backup time.
        try:
            if bench.wrote and bench.serial is not None:
                completed = bench.option_bytes_unchanged("at-end") and completed
        except (Abort, KeyboardInterrupt, Exception) as exc:
            completed = False
            stopped.append(f"final option-byte check not done: {type(exc).__name__}: {exc}")

    verdict = "PASS" if completed and not bench.failed else "FAIL"
    summary = [f"VERDICT {verdict}", f"phases requested: {' '.join(args.phases)}", f"all phases ran to their end: {completed}",
               *[f"stopped: {line}" for line in stopped], f"failed steps: {len(bench.failed)}", *bench.failed,
               f"logs: {bench.run}"]
    (bench.run / "VERDICT.txt").write_text("\n".join(summary) + "\n")
    print("\n".join(summary), flush=True)
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
