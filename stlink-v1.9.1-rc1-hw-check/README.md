# stlink v1.9.1-rc1: `hw_check.sh` and `dap_check.c`

Hardware test of the release candidate of
[stlink-org/stlink](https://github.com/stlink-org/stlink), tag `v1.9.1-rc1`
(tag object `3f28fb3`, commit `566b029`), asked for in issue 1519. Each pass
runs the maintainer's script unmodified; a wrapper reads the flash and the
option bytes before and after and compares them.

- Boards: STM32G0316-DISCO, STM32F3DISCOVERY, NUCLEO-F070RB.
- Host: macOS 27.3 on Apple silicon, libusb 1.0.30, Apple clang 21.0.0,
  cmake 4.4.5. The build has no compiler warning and passes 21 of 21 tests.
- Date: 2026-12-27.

## What is here

| Path | Content |
|---|---|
| `campaign.py` | the wrapper: identify, snapshot, `hwcheck`, verify, `dap` |
| [CAMPAIGN.md](CAMPAIGN.md) | how the wrapper works, and what resets the target |
| `f303_passes.sh` | the second and third pass on the F3 |
| `msp_experiment.sh` | follow-up on the G0: core state after erase then write, five variants |
| `logs/<board>-<time>/` | one directory per run (UTC): identity, commands with exit codes, verdict, `hw_check.sh` and `dap_check` logs, OpenOCD logs |
| `logs/*/openocd-dumps.sha256` | SHA-256 of the OpenOCD dumps, to compare with `before/SHA256SUMS` |

The dumps themselves hold the firmware of the boards and are not published.
In the logs the probe serial number is replaced by `<serial>` and the work
directory by `<work>`.

The maintainer's files are not copied here. They are attached to his comment on
[issue 1519](https://github.com/stlink-org/stlink/issues/1519):

| File | SHA-256 |
|---|---|
| [hw_check.sh](https://github.com/user-attachments/files/36898272/hw_check.sh) | `58052272b9b400b1bdd59f96d050c9bd8e270fe36996fa1b582d11af1098fc83` |
| [dap_check.c](https://github.com/user-attachments/files/36898273/dap_check.c) | `f96182f421ca78debd5c65d902afc3652620520b5de84209e3515e6e3b91075d` |

## Results

| | STM32G0316-DISCO | STM32F3DISCOVERY | NUCLEO-F070RB |
|---|---|---|---|
| Target, chip id | STM32G031J6, 0x466, 32 KiB | STM32F303, 0x422, 256 KiB | STM32F070RB, 0x448, 128 KiB |
| On-board probe | ST-LINK/V2-1 V2J34S25 | ST-LINK/V2-1 V2J37S26 | ST-LINK/V2-1 V2J49S36 |
| `hw_check.sh` passes | 2 | 3 | not run |
| Steps | 26 PASS, 0 FAIL | 39 PASS, 0 FAIL | |
| Flash restored (before/after) | identical, 2 of 2 | identical, 3 of 3 | not written |
| Option bytes | unchanged | unchanged | not read |
| `dap_check` | 1 passed (before pass 1) | 1 passed (after pass 1) | 1 passed |
| Read back with OpenOCD 0.12.0 | identical (run 1) | identical (runs 1 and 3) | not done |

Each pass is 13 steps: 10 writes of different lengths, 20 writes of 20000 bytes,
mass erase, restore. Every command of the wrapper exited with code 0.

Runs:

| Run | What |
|---|---|
| `g031-20261227T194449Z` | read-only recheck, `dap_check`, second recheck, pass 1, OpenOCD read back, a later read of the core |
| `g031-20261227T195229Z` | core state before, pass 2, core state after, rewrite of the image |
| `f303-20261227T193446Z` | pass 1, `dap_check`, OpenOCD read back |
| `f303-20261227T194106Z` | pass 2 |
| `f303-20261227T194238Z` | pass 3, OpenOCD read back |
| `f070-20261227T195552Z` | not a test: the F3 was still plugged in, the wrapper stopped after the probe (chip id 0x422 for `--board f070`). The refusal message was not saved |
| `f070-20261227T195626Z` | `dap_check` |

## STM32G0316-DISCO: core in HardFault after the script

Seen on one board.

| When | Core state (OpenOCD, halt without reset) | Log |
|---|---|---|
| after pass 1 | HardFault, MSP 0xffffffd8 | `g031-…194449Z/independent-openocd/` |
| later read (folder name says power cycle; whether the board was unplugged was not recorded) | Thread, MSP 0x20000450 | `g031-…194449Z/after-powercycle/` |
| before pass 2, 3 reads | Thread, MSP 0x20000450 | `g031-…195229Z/core-before/` |
| after pass 2, 2 reads | HardFault, MSP 0xffffffd8 | `g031-…195229Z/core-after/` |
| after `st-flash write` of the same image, no mass erase first, 2 reads | Thread, MSP 0x20000450 | `g031-…195229Z/experiment-write-without-erase/` |

The core state was not read before pass 1.

`st-flash write` starts the image by setting the PC from the reset vector and
does not set the MSP (`fwrite_finalize_checked()`,
`src/stlink-lib/common_flash.c:1989-2009` at the tag). A likely explanation,
not shown beyond the reads above: in `hw_check.sh` the restore follows a mass
erase, so the software reset that `st-flash write` does before writing loads
MSP from an empty flash. 0xffffffd8 is 0xfffffffc minus one exception frame of
32 bytes, aligned to 8. The flash content is right and `PASS restore` is
correct.

The reset handler of the image on this board does not set SP (first
instructions `ldr r0; blx r0; ldr r0; bx r0`, no write to SP in the image), so
it depends on the MSP loaded at reset. What was not separated: whether the
mass erase is needed, or any invalid first word before the write.

The F3 does not rule anything out. Its reads after passes 1 and 3 show Thread
mode, but the first instruction of its reset handler is `ldr.w sp, [pc, #52]`:
that image reloads SP by itself.

Both G0 logs also hold, once per pass, right after the mass erase:
`NRST is not connected --> using software reset via AIRCR`. The F3 logs do
not. On this board `NRST_MODE` is GPIO (below), so an NRST pulse does not
reset the chip.

### Follow-up: erase then write, five variants

`msp_experiment.sh`, run `g031-msp-20261227T214715Z`. Two series, the second
in reverse order; two reads of the core after each write, all pairs agree.
v1.9.0 was built from its tag (0697e56) next to the release candidate.

| Commands | Core after the write | PC | MSP |
|---|---|---|---|
| rc1: `erase`, `write` | HardFault, 2 of 2 | 0x08000f72 | 0xffffffd8 |
| rc1: `write` again, no erase | Thread, 2 of 2 | in the image | 0x20000450 |
| rc1: `erase`, `write --reset` | Thread, 2 of 2 | in the image | 0x20000450 |
| rc1: `erase`, `--hot-plug write` | HardFault, 2 of 2 | 0xfffffffe | 0xffffffd8 |
| v1.9.0: `erase`, `write` | HardFault, 2 of 2 | 0xfffffffe | 0xffffffd8 |

Right after `erase` (one read): HardFault, PC 0xfffffffe, MSP 0xffffffd8,
DHCSR 0x01080001 (S_LOCKUP). 0x08000f72 is the HardFault handler of the image.
All 67 commands exited with code 0; flash and option bytes were identical to
the saved ones after each of the 11 writes (`SHA.tsv`); every reset was a
software reset (`NRST is not connected` in each erase log). Readings are in
`CORE.tsv`.

The `--debug` logs of the writes show two paths. With the default `write` of
rc1 there is one software reset before writing, xPSR is 0xf1000000 (Thread)
just before the image is started and 0x21000003 right after. With `--hot-plug`
and with v1.9.0 there is no reset before writing: xPSR is 0xf1000003 before
the start, the core is still in the HardFault left by the erase, PC is set all
the same and the core locks up (status 01080001). So v1.9.0 shows the same
symptom by another path.

The OpenOCD command lines of `core-before`, `core-after` and the rewrite
experiment were not saved.

## STM32G0316-DISCO: before running the script on a new board

This concerns the board and ST's demonstration firmware, not stlink.

- Button B1 and the NRST driven by the ST-LINK are the same line (UM2603 rev 1
  section 6.5.2, schematic MB1454 B-02).
- ST's demonstration rewrites the `NRST_MODE` option byte after a reset by that
  pin ([main.c](https://github.com/STMicroelectronics/STM32CubeG0/blob/master/Projects/STM32G0316-DISCO/Demonstrations/Src/main.c),
  `MainNrstDemoMode()`; UM2568 rev 1 section 4.2).
- `hw_check.sh` pulses NRST while the board firmware is still in flash:
  `st-info --probe` at line 69 (`src/st-info/info.c:145`, normal connect).
  `st-flash erase` pulses it too (`src/st-flash/flash.c:427`), but by then the
  flash is empty.

So on a board that still runs the demonstration, the script may change that
option byte, and B1 then no longer resets the chip. This was not seen here.

On the board used, `FLASH_OPTR` read 0xf7fffeaa in the first snapshot, that is
`NRST_MODE` = 10, GPIO, and the option bytes did not change. Which firmware the
board holds was not identified.

## Logs kept here

To keep the repository small, the full `--debug` output of `hw_check.sh` is
kept for one pass per board (`hw_check.log.gz`, passes `g031-…194449Z` and
`f303-…193446Z`). For every pass there is `hw_check.summary.txt` (the PASS and
FAIL lines) and `hw_check.log.sha256` (hash of the full log). In all logs the
work directory is replaced by `<work>`. Flash dumps are not published.

## Not covered

- `campaign.py` and `CAMPAIGN.md` were edited after the first F3 pass (files
  dated 20:39 local, pass 1 ended 20:37): review fixes to the wrapper. The
  copy here is the one used from F3 pass 2 on. `hw_check.sh` and `dap_check.c`
  were the maintainer's files, unchanged, in every pass (SHA-256 in each run).

- No write test on the F070 with this release candidate.
- No stand-alone ST-LINK/V2, no V1, no V3.
- `st-util`, option byte writes and OTP: not tried.
- One board of each type, one host.
- OpenOCD and stlink go through the same probe: the read back is independent of
  the stlink code, not of the probe.

## How to run it again

Read [CAMPAIGN.md](CAMPAIGN.md) first: the script erases the flash. The wrapper
expects this layout.

```
<work>/stlink-rc1/            clone of stlink-org/stlink at v1.9.1-rc1
<work>/build-rc1/bin/         the built tools
<work>/prefix/                the installed library, used to build dap_check
<work>/upstream-attachments/  hw_check.sh, dap_check.c, SHA256SUMS
<work>/bench/                 campaign.py
```

`SHA256SUMS` holds the two lines of the table above, hash first. The command
sequence is in [CAMPAIGN.md](CAMPAIGN.md#commands-in-order-for-one-board).

## How this was made

The wrapper was written and reviewed with AI agents, then run on the physical
boards.

## Licence

MIT, see `LICENSE` at the root of this repository. stlink is not included.
