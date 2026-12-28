# stlink `testing`: is a written image started? (issue 1541)

Result: yes. On the STM32G0316-DISCO, `erase` then `write`, and `erase` then
`--hot-plug write`, now leave the core in Thread mode with the stack pointer of
the image. v1.9.1-rc1 still ends in HardFault in the same session.

Check of commit `e4ecb953` of [stlink-org/stlink](https://github.com/stlink-org/stlink),
asked for in issues 1541 and 1519. Build: branch `testing` at `72b852f2`,
`st-flash --version` prints `v1.9.1-rc1-4-g72b852f2`; no compiler warning, 21 of
21 tests. Host: macOS 27.3 on Apple silicon, libusb 1.0.30. Night of 2026-12-28.

The first bench, with the defect, is
[../stlink-v1.9.1-rc1-hw-check/](../stlink-v1.9.1-rc1-hw-check/README.md).

## Core after the write, STM32G031J6

`start_check.sh`, three series, the second in reverse order. Two reads of the core
after each write, one second apart, with OpenOCD (halt without reset, then
resume); all pairs agree. Values in `logs/g031-start-*/CORE.tsv`.

| Commands | Core | MSP |
|---|---|---|
| `testing`: `erase`, `write` | Thread, 3 of 3 | 0x20000450 |
| `testing`: `erase`, `--hot-plug write` | Thread, 3 of 3 | 0x20000450 |
| `testing`: `write` again, no erase | Thread, 2 of 2 | 0x20000450 |
| v1.9.1-rc1: `erase`, `write` (known bad) | HardFault, 2 of 2 | 0xffffffd8 |

In series 1 the core was also read between erase and write: HardFault, locked up.
Series 2 and 3 do without that read, because OpenOCD resumes the core.

## Firmware after `hw_check.sh`

`board_pass.sh`, one pass per board, the maintainer's script unmodified. "Runs" means
Thread mode, PC in the flash, MSP in the RAM and the core not halted, at two reads
taken before anything else touches the board.

| | STM32G0316-DISCO | STM32F3DISCOVERY |
|---|---|---|
| ST-LINK/V2-1 | V2J34S25 | V2J37S26 |
| `hw_check.sh` | 13 PASS, 0 FAIL | 13 PASS, 0 FAIL |
| Firmware right after, no reset | runs | runs |
| Flash and option bytes, before and after | identical | identical |

The firmware of the F3 loads SP by itself and already ran with v1.9.1-rc1: its line
shows that the new start does not break it, not that the defect is fixed.

### New errors in `hw_check.log`

Both logs hold, for most writes of random data:

```
ERROR common_flash.c: Failed to set the stack pointer to 0xffffffde and the program counter to 0xffffffff, the core is not started
WARN common_flash.c: The flash has been written, but the image was not started
```

24 of 30 writes on the G031 and 25 of 30 on the F303; none in the published
v1.9.1-rc1 logs, and none in the writes of the real firmware. All 49 have a first
word that is not a multiple of 4, the 11 writes without the message have a multiple
of 4. `hw_check.sh` counts them as PASS: the data is right and the exit code is 0.

Just before the error the log says `WRITEREG verification error`. Likely cause, not
proven: bits 1:0 of SP always read as 0, so the check made by the probe fails. The
log then shows `stlink_run`: `st-flash` resumes the core (`flash.c:523`) although the
new PC was not set.

## Not covered

Images in the SRAM, `--connect-under-reset`, a previous firmware that masks
interrupts or uses the process stack, other families, V1, V3 or stand-alone V2
probes. One board of each type.

## Run it again

Both scripts erase and rewrite the flash, and do nothing without `--write`. They
expect the layout of the first bench and its `campaign.py`; `start_check.sh` also
needs the saved image of this very board, which is not published. In `board_pass.sh`,
`stlink-rc1/` and `build-rc1/` are links to the `testing` clone and build.

`start_check.sh` got its `--write` flag after the run. The logs are scrubbed: serial
numbers, home and work directories. The flash dumps are not published.

Written and reviewed with AI agents, then run on the physical boards. MIT, see
`LICENSE` at the root; stlink is not included.
