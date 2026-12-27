# stlink `testing` on a NUCLEO-F070RB

Hardware test of the `testing` branch of
[stlink-org/stlink](https://github.com/stlink-org/stlink) at `a3b7dac`, asked
for in issue 1519 before the v1.9.1 release candidate.

- Board: NUCLEO-F070RB, on-board ST-LINK/V2-1 with firmware V2J33S25, target
  STM32F070RBT6 (chip id 0x448).
- Host: macOS 27.3 on Apple silicon, libusb 1.0.30, arm-none-eabi-gdb 13.2.90.
- Date: 2026-12-26.

## What is here

| Path | Content |
|---|---|
| `bench.py` | the bench: phases `probe` (read only), `flash`, `gdb`, `restore` |
| [repro_sys_read.py](repro_sys_read.py) | interrupt a semihosting SYS_READ on stdin (fd 0) |
| [repro_semihost_stdin.py](repro_semihost_stdin.py) | interrupt a semihosting SYS_READC on stdin |
| [PR #1540 runs](logs/pr1540-de22c6b/) | 46 cycles on V2J49S36, comparing 29846b8 and de22c6b, with commands and [CSV](logs/pr1540-de22c6b/cycles.csv) |
| `repro_sigint.py` | loop that stops st-util with SIGINT after a gdb session |
| `fw/` | the bare-metal test image the bench loads (228 bytes, touches no pin) |
| `logs/exec-*/` | one directory per run of `bench.py`: `RESULTS.tsv`, `VERDICT.txt`, `steps/*.log` |
| `repro_stflash_sigint.py` | loop that sends a signal to `st-flash write` and then checks the probe and the flash; it overwrites the flash of the target |
| `logs/stflash-*/` | one directory per run of `repro_stflash_sigint.py`: `SUMMARY.txt` and the st-flash and st-info output of each cycle |
| `logs/ci-replay-*/` | the Linux jobs of stlink's CI run in containers: scripts and result lines |
| `logs/sigint-*/` | one directory per run of `repro_sigint.py`: `SUMMARY.txt` and the st-util, gdb and st-info output of each cycle |

In the logs the serial number of the probe is replaced by `<serial>`, the
bench directory by `<bench>` and the directory of the stlink build by `<work>`.
The default paths in the two scripts match the layout used for these runs;
pass `--stlink-bin`, `--chips-dir`, `--gdb` and `--fw-dir` for another one.

## Runs

| Run | What | Verdict |
|---|---|---|
| `exec-20261226-214416` | `probe`: connect, under reset, hot plug, 13 SWD frequencies, backup | PASS, 63 steps |
| `exec-20261226-215217` | `flash`, then `gdb` | `flash` passed; FAIL in `gdb`: 3 steps after the probe stopped answering |
| `exec-20261226-215500` | `restore` after replugging the board | PASS |
| `exec-20261226-220004` | `gdb` again, then `restore` | PASS, 52 steps |
| `sigint-20261226-215635` | SIGINT loop, `testing`, 3 cycles per variant | probe dead on cycle 11 (`detach`, immediate SIGINT) |
| `sigint-20261226-221434` | SIGINT loop, `testing`, immediate SIGINT only | 0 in 10 after `disconnect`, probe dead on the first cycle after `detach` |
| `sigint-20261226-222740` | same loop with the released v1.9.0 | st-util aborted on cycles 2 and 4, probe dead on cycle 4 |
| `sigint-20261226-230227` | `testing`, `detach` then immediate SIGINT | cycle 1: st-util aborted, probe fine; cycle 2: st-util still running after 15 s, probe dead |
| `sigint-20261226-230322` | same | st-util aborted, probe dead on cycle 1 |
| `sigint-20261226-230537` | same | st-util aborted, probe dead on cycle 1 |
| `sigint-20261226-230613` | same, 6 cycles | probe fine every time; st-util aborted on cycles 4 and 6 |

Totals for `testing`, `detach` then immediate SIGINT: 13 cycles, probe dead
5 times, st-util aborted 7 times (the probe survived 3 of those) and once
did not exit. After a plain `disconnect`: 0 in 13. With a 3 s wait: 0 in 6.

What decides is where the signal lands, not `detach` itself: in the 8 bad
cycles "Receive signal 2" is logged during the `stlink_run()` that the main
code does after the session; after `disconnect` it came before that call in
12 cycles of 13, so the 0 in 13 does not show that `disconnect` is safe.

With a patched st-util (the handler only sets a flag, the main thread closes
the ST-LINK; `v1.9.0-91-ga3b7dac-dirty` in the logs):

| Run | What | Result |
|---|---|---|
| `sigint-20261226-233309` | `detach` then immediate SIGINT, 20 cycles | probe fine 20 times, st-util exit 1, no BUSY line |
| `sigint-20261226-233345` | the three other variants, 5 cycles each | probe fine 15 times, st-util exit 1 |
| `sigint-20261226-234115` | SIGTERM, after `detach` and after `disconnect`, 10 cycles each | probe fine 20 times, st-util exit 0 |
| `sigint-20261226-234142` | `detach` then SIGINT, st-util without `-v`, 3 cycles | probe fine 3 times |

Unpatched st-util again, other settings:

| Run | What | Result |
|---|---|---|
| `sigint-20261227-000716` | without `-v`, `detach` then SIGINT | st-util aborted and probe dead on cycle 3 |
| `sigint-20261227-000854` | SIGTERM after `detach` | st-util still running after 15 s, probe dead on cycle 1 |

All runs above were made with ST-LINK firmware V2J33S25. The probe was then
updated to V2J49S36 with ST's STSW-LINK007:

| Run | What | Result |
|---|---|---|
| `sigint-20261227-005532` | unpatched st-util, `detach` then SIGINT | st-util aborted and probe dead on cycle 1 |
| `sigint-20261227-010629` | patched st-util, `detach` then SIGINT, 20 cycles | probe fine 20 times, st-util exit 1 |
| `sigint-20261227-010655` | patched st-util, SIGTERM, 10 cycles | probe fine 10 times, st-util exit 0 |
| `exec-20261227-010716` | `bench.py probe`, `testing` a3b7dac | PASS |
| `exec-20261227-010732` | `bench.py flash gdb restore`, `testing` a3b7dac | PASS, no failed step |
| `exec-20261227-012530` | `bench.py gdb restore` with the patched st-util (first version) | PASS |

Second version of the patch (`sigaction()` without `SA_RESTART` unless `--remote` is given, handlers installed
before the ST-LINK is opened), firmware V2J49:

| Run | What | Result |
|---|---|---|
| `sigint-20261227-015638` | `detach` then SIGINT, 20 cycles | probe fine 20 times, st-util exit 1 |
| `sigint-20261227-015706` | `detach` then SIGTERM, 10 cycles | probe fine 10 times, st-util exit 0 |
| `sigint-20261227-015720` | the three other variants, 3 cycles each | probe fine 9 times |
| `exec-20261227-015801` | `bench.py gdb restore` | PASS |
| `alt-20261227/fix` | `detach` then SIGINT, 10 runs of 4 cycles | probe fine 40 times |
| `alt-20261227/pass1` | same with the first version, runs alternated with the line above | probe fine 40 times |
| `sigint-20261227-020013` | first version again, 20 cycles | probe fine 20 times |

Semihosting read from stdin (`repro_semihost_stdin.py`): gdb resets and halts the
core, writes three instructions to the SRAM (`movs r0, #7`, `bkpt 0xab`, a branch
back) and continues, so st-util waits in `SYS_READC` on an empty pipe. Nothing is
written to the flash. The signal is sent one second later. "PR 1" is the patch
above, "PR 2" a follow-up that waits for stdin with `poll()`. `remote` means
st-util `--remote` through st-server on the same machine.

| Run | st-util | Result |
|---|---|---|
| `semihost-pr1-20261227-040037` | PR 1 | local: ends on SIGINT 3 of 3; remote: ends only after a byte on stdin, 3 of 3 |
| `semihost-pr2-20261227-040108` | PR 2 | ends on SIGINT, local 5 of 5, remote 5 of 5 |
| `semihost-pr2-20261227-040159` | PR 2 | ends on SIGTERM, local 3 of 3, remote 3 of 3 |
| `semihost-pr2-20261227-040017` | PR 2 | first run of the script, one local cycle |
| `sigint-pr2-20261227-032452` | PR 2 | `detach` then SIGINT, 10 cycles, probe fine 10 times |

The probe answered after every cycle.

### After the maintainer's answer (2026-12-27)

`testing` moved to 45a28a7, where `st-flash` no longer accesses the ST-LINK in
its signal handler (f06c461). The PR was rebased on it, with SIGPIPE ignored
(commit 73300ca). The commit of the PR is 29846b8: the same code, with two
comments in another style and one space less in the commit message.

| Run | Tool | Result |
|---|---|---|
| `stflash-testing-20261227-130637` | st-flash of `testing` 45a28a7 | SIGINT during `write` of 120 KiB: 9 cycles stopped with exit code 255 after the write was completed, 1 cycle ended before the signal; probe fine 10 times |
| `stflash-testing-20261227-130925` | st-flash of `testing` 45a28a7 | SIGTERM during `write`: 6 of 6 cycles stopped the same way, probe fine 6 times |
| `sigint-pr1v3-20261227-131131` | st-util 73300ca | `detach` (10 cycles) or `disconnect` (10 cycles), then SIGINT at once, exit code 1, probe fine 20 times |
| `sigint-pr1v3-20261227-131206` | st-util 73300ca | `detach`, then SIGTERM at once: 5 cycles, exit code 0, probe fine 5 times |
| `ci-replay-pr1v3-73300ca` | 73300ca | Ubuntu 22.04 (CMake 4.2.3 from Kitware), 24.04, 26.04; gcc 11 to 15, clang 14 to 18 and 20 to 22: builds without warnings, 27 of 27 tests. The SIGPIPE test fails 30 of 30 times without the new line and passes 30 of 30 times with it |

| `sigint-pr1v4-20261227-143450` | st-util 29846b8 | `detach` (10 cycles) or `disconnect` (10 cycles), then SIGINT at once: exit code 1, probe fine 20 times |
| `sigint-pr1v4-20261227-143518` | st-util 29846b8 | `detach`, then SIGTERM at once: 5 cycles, exit code 0, probe fine 5 times |
| `ci-replay-pr1v4-29846b8` | 29846b8 | Ubuntu 24.04, gcc 13 and clang 18: builds without warnings, 27 of 27 tests |
| `stflash-second-20261227-140422` | st-flash of `testing` 45a28a7 | SIGINT twice, 0.5 s apart, during erase: st-flash is killed, the probe fails three checks in 30 s and one more 2 minutes later; it answers again after a replug |
| `stflash-second-20261227-140946` | st-flash of `testing` 45a28a7 | SIGINT twice during the page writes: killed, the probe answers, flash partly written |
| `stflash-second-20261227-141030` | st-flash of `testing` 45a28a7 | SIGTERM twice during erase: killed, the probe answers, flash partly written |

The three `stflash-second` runs use `--second-after 0.5`: the same signal is
sent a second time, as a second Ctrl+C would do. Each run stops at the first
cycle after which the probe does not answer, so they give no rate. Before
them, a second Ctrl+C typed on the keyboard in two runs in a row had left the
probe without an answer; there is no log of those two runs.

In the st-flash runs the signal is sent with `kill()` once st-flash has logged
"Attempting to write". Two files alternate, so the read back shows whether the
write was done. The script was checked against fake tools before the run (each
simulated failure gives a non-zero exit status); that check is not in this
repository.

The first version was rebuilt from a copy of the source tree without git metadata:
its logs show `v1.9.0` as the st-util version, the second version shows
`v1.9.0-91-ga3b7dac-dirty`.

In about half of these cycles the signal arrives just after st-util is listening
again. Its last `stlink_run()` then reads xPSR from a core that already runs and
logs "READREG needs JTAG mode" (V2J49). The unpatched st-util logs the same in
`exec-20261227-010732/steps/st-util-multi.log`. The alternated runs show the same
share for both versions of the patch (19 and 20 of 40).

`bench.py` was changed after `exec-20261226-215217`: it now waits before
stopping st-util. The version here is the later one.

## What it shows

- Connect, erase, program with odd lengths, range checks, st-util with gdb:
  see `RESULTS.tsv` of each run.
- A SIGINT that reaches st-util right after a gdb session ended with `detach`
  can leave the ST-LINK unresponsive until it is replugged. In the st-util log
  the signal handler runs USB commands while one is pending
  (`LIBUSB_ERROR_BUSY`), libusb asserts and st-util aborts.
- Not covered: WAIT retries, DP/AP register access, several adapters, option
  byte writes, writes shorter than 10 bytes. Option bytes were only read.
- One board, one host.

## How this was made

The bench was written and reviewed with AI agents, then run on a physical
NUCLEO-F070RB.

## Licence

MIT, see `LICENSE` at the root of this repository. stlink is not included.
