# stlink v1.9.1-rc1 hardware report

> Written before the runs and edited after the first F3 pass: what it predicts for the STM32G0316-DISCO option byte did not
> happen on the board used, see [README.md](README.md). Paths are those of the work
> directory (`<work>/bench/`), not of this repository.

`campaign.py` runs the maintainer's `hw_check.sh` and `dap_check.c` unmodified
and keeps independent evidence around them: flash and option bytes before and
after, every command and its exit code.

## Hardware

One board at a time, one ST-LINK plugged in.

| `--board` | Board | Chip id |
|---|---|---|
| `g031` | STM32G031 Discovery (STM32G0316-DISCO, STM32G031J6) | 0x466 |
| `f303` | STM32F3DISCOVERY (STM32F303VC) | 0x422 |
| `f070` | NUCLEO-F070RB | 0x448 |

**STM32G0316-DISCO (`g031`): read the section below before connecting.**

The layout expected around `bench/`: `stlink-rc1/` (tag), `build-rc1/bin/`,
`prefix/` and `upstream-attachments/` with its `SHA256SUMS`.

## STM32G0316-DISCO

What is documented, by kind of source:

- Board manual, UM2603 rev 1, section 6.5.2: "B1 RESET/USER. This push-button is
  connected to NRST (PF2-NRST)".
- Schematic MB1454 B-02: T_NRST links the on-board ST-LINK, button B1 and pin 4
  of the microcontroller directly, without solder bridge or series resistor.
- Demonstration firmware manual, UM2568 rev 1, sections 4.1 and 4.2.
- ST source code of that demonstration (STM32CubeG0,
  `Projects/STM32G0316-DISCO/Demonstrations/Src/main.c`, branch master, not
  necessarily the factory binary): in NRST mode, `MainNrstDemoMode()` tests
  `RccBootFlags == RCC_CSR_PINRSTF`; after a reset by the pin alone it programs
  the `NRST_MODE` option byte (PF2 becomes a GPIO) and runs `OBL_LAUNCH`.

So an NRST pulse from the probe acts like the button, if that firmware is on the
board and `NRST_MODE` is in reset mode. Power-on and software reset do not. In
GPIO mode, the probe pulling the line low is read as a press (short: standby;
held about 240 ms: `NRST_MODE` is rewritten). Which firmware the board really
holds is not checked.

`hw_check.sh` line 69 runs `st-info --probe` in normal mode, which pulses NRST:
it would very likely change an option byte. The script is not modified here.
`hwcheck` therefore refuses `g031` without `--owner-accepts-option-byte-change`,
and without it the G031 campaign stops after `identify` and
`snapshot --label before` (then `inspect-g031`).

Every `st-info --probe` of `campaign.py`, on every board, uses `--hot-plug`, so
that a G031 plugged in by mistake is refused without having been reset. On
`g031` the wrapper also adds `--hot-plug` to its `st-flash` commands, except the
`write` of `restore`: without the option, `st-flash write` does a software reset
(no NRST) before the firmware is written and started. `--connect-under-reset` is
refused on `g031` without `--allow-reset`, and `--st-flash-opt=--hot-plug` is
refused for `hwcheck` on `g031` (the script would pass it to every `st-flash`
command, dropping that software reset, without stopping the NRST pulses).

**If a connection fails on this board**, the library advises "connect under
reset". Do not follow that advice here: unplug the USB cable and plug it in
again.

The option register is read as it is. The position of `NRST_MODE` in it is given
by the reference manual RM0444; the script does not decode it.

### What resets the target (from the sources of the tag)

| Command | Without `--hot-plug` | With `--hot-plug` |
|---|---|---|
| `st-info --version`, `st-flash --version` | no connection | no connection |
| `st-info --probe` (normal mode by default) | NRST pin pulse, then ST-LINK system reset command | none |
| `st-flash read`, `--area=option read` (hot-plug by default) | none: core halted, then resumed | none |
| `st-flash write` to the flash | no NRST; software reset (`SYSRESETREQ`) with halt before writing; image started by loading PC | no reset at all; same start |
| `st-flash erase` | nothing at connect; **NRST pin pulse and system reset command after the erase** | the same |
| `dap_check` (opens in hot-plug) | | none |

- `st-info` default: `src/st-info/info.c:145` (`CONNECT_NORMAL`). `st-flash`
  default: `src/st-flash/flash_opts.c:151` zeroes the options and
  `CONNECT_HOT_PLUG` is 0 (`inc/stlink.h:252`, `src/st-flash/flash_opts.h:82`).
- Reset at connect: `src/stlink-lib/device.c:632-633` (normal mode only).
- `RESET_AUTO`: `src/stlink-lib/target.c:299-312` (NRST low, high, system reset
  command); `target.c:325-330` falls back to `SYSRESETREQ`.
- Read: `src/st-flash/flash.c:231` (halt) and `:523` (resume).
- Write: `flash.c:240-241` (skipped with `--hot-plug`), `target.c:217`
  (`SYSRESETREQ`), `src/stlink-lib/common_flash.c:1989-2007` (start by PC).
- Erase: `flash.c:427`, whatever the connect mode.
- `--connect-under-reset`: `src/stlink-lib/usb.c:1941`, `device.c:592-603` and
  `:623` (NRST pin, then `SYSRESETREQ`).

`doc/tutorial.md:166-172` of the tag says that `st-flash` resets the target
through NRST while connecting unless `--hot-plug` or `--connect-under-reset`
is given: in the code hot-plug is the default. The `--debug` logs of the runs
show 30 `stlink_soft_reset` and no `stlink_jtag_reset` per pass.

What the ST-LINK firmware itself does on NRST when it enters SWD is not checked.

## Commands, in order, for one board

The flash is erased and rewritten by `hwcheck`. Use only a board whose firmware
can be lost or programmed again another way.

```sh
python3 -I campaign.py --self-test
python3 -I campaign.py identify --board g031      # prints the run directory
RUN=runs/g031-<time>
python3 -I campaign.py snapshot --board g031 --run "$RUN" --label before
python3 -I campaign.py inspect-g031 --board g031 --run "$RUN"   # g031 only, offline
# g031 stops here unless the owner accepts an option byte change
caffeinate -is python3 -I campaign.py hwcheck --board g031 --run "$RUN" \
    --owner-confirmed-reprogrammable   # g031: plus --owner-accepts-option-byte-change
python3 -I campaign.py snapshot --board g031 --run "$RUN" --label after
python3 -I campaign.py verify   --board g031 --run "$RUN"
python3 -I campaign.py dap      --board g031 --run "$RUN"   # ST-LINK/V2 or V2-1 from J24, V3
```

`--owner-confirmed-reprogrammable` stands for the owner's yes to the question of
`hw_check.sh`: "Can you program its firmware again in another way, and
continue?". Run `hwcheck` from a terminal; without one it refuses to start
unless `--no-tty-ok` is given, because a launcher with a time limit could kill
it before the restore.

`--dry-run` before the sub-command prints the commands. Connection options go to
`identify`, `snapshot`, `hwcheck`, `restore` and `dap` as
`--st-flash-opt=--connect-under-reset`, `--st-flash-opt=--hot-plug` or
`--st-flash-opt=--freq=<kHz>`; `dap_check` itself takes none, and the first
probe inside `hw_check.sh` is always run without options. `st-info --probe` of
the wrapper always uses `--hot-plug`, also when `--connect-under-reset` is given.

`identify` and `snapshot` do not reset the target. While
`hwcheck` runs, Ctrl+C and SIGTERM are ignored. Do not kill the process or
unplug the board.

### Read-only campaign

To check that nothing moved without running `hwcheck`, after `before`:

```sh
python3 -I campaign.py snapshot --board g031 --run "$RUN" --label recheck   # as often as wanted
python3 -I campaign.py verify   --board g031 --run "$RUN" --read-only
```

It compares every `recheck-N` with `before` and exits non-zero if the flash or
the option bytes changed, or if a `recheck` failed.

If the flash was not restored, take `snapshot --label after` **first**, so that
the state left by the script is recorded, then:

```sh
python3 -I campaign.py restore --board g031 --run "$RUN" \
    --file "$RUN/hwcheck/backup.bin" --confirm-chipid 0x466
```

`restore` prints the SHA-256 of the file and refuses one that differs from
`before/flash.bin` unless `--force-foreign-image` is given. A run with a manual
restore never gets a passing verdict.

## Output, one directory per run

| Path | Content |
|---|---|
| `RUN.json`, `IDENTITY.txt` | board; probe firmware, chip id, sizes, voltage |
| `STEPS.tsv` | UTC time, command, exit code, output file |
| `steps/*.log` | redacted output of each command |
| `before/`, `after/` | `flash.bin`, `options.bin`, `optword.bin`, their second readings, `options.hex`, `SHA256SUMS` |
| `hwcheck/` | the script, `hw_check.log` (redacted), `hw_check.log.orig` (as written by the script, its SHA-256 is in `STEPS.tsv`), `stdout.log`, `backup.bin`, `RESULT.json` |
| `before.failed-N/`, `after.failed-N/` | a snapshot attempt that failed, kept when it is retried |
| `INSPECT-G031.txt` | raw option register and option area of `before` |
| `recheck-N/`, `VERDICT-READONLY-N.txt` | later readings and their comparison with `before` |
| `VERDICT.txt` | `hw_check.sh` result, flash restored and by whom, option bytes unchanged yes/no, failed attempts and non-zero exit codes (`ATTENTION`) |
| `dap/` | source, binary, `dap_check.log`, `EXIT_CODE` |
| `restore-N/` | `write.log`, `readback.bin` |

In text files the probe serial is replaced by `<serial>`, the work directory by
`<work>` and the home directory by `~`. Post `hwcheck/hw_check.log` and
`dap/dap_check.log`. Do not publish `hw_check.log.orig` (not redacted),
`dap/dap_check` (the binary's rpath holds a personal path) or the `.bin` files
(the board's firmware).

## Limits

- One board per flash type is not a validation of the family.
- stlink checks itself: `before`, `after` and the script all read with the same
  `st-flash`. Only a read-back with another tool would be independent.
- The restored firmware runs again. One that writes its own flash can make
  `after` differ from `before`.
- `st-info --probe` counts the probes it could open; keep other ST-LINKs
  unplugged.
