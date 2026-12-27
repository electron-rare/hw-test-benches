# OpenOCD `kitprog` driver on a CY8CKIT-059, KitProg firmware 2.21

Runs behind the comment of 2026-12-27 on OpenOCD change
[10618](https://review.openocd.org/c/openocd/+/10618) (patch set 2, a
zero-length packet after a bulk OUT transfer that is a multiple of 64 bytes),
after the on-board KitProg was updated from firmware 2.11 to 2.21.

- Board: CY8CKIT-059, original KitProg (not KitProg2), firmware 2.21, target
  PSoC 5LP, plugged straight into the host.
- Host: macOS 27.3 on Apple silicon, libusb 1.0.30.
- One series in a Debian 13 arm64 guest (libusb 1.0.28) under QEMU on the same
  Mac, the probe handed over with `usb-host`. The guest still goes through the
  USB stack of the Mac: it is not a native Linux test.
- Date: 2026-12-27.

Nothing is programmed. A session resets and halts the target, reads and writes
debug port registers, then lets the target run again.

## What is here

| Path | Content |
|---|---|
| `bench_kp221.py` | one OpenOCD session per `test_swd_batch W R`, with a recovery session after a failure |
| `patches/diag-sleep-20ms.diff` | diagnostic only: 20 ms before each control transfer in `kitprog.c` |
| `patches/experiment-retry-4-attempts.diff` | first experiment: send a control request again when it returns no status byte |
| `patches/control-retry.diff` | the candidate change, three attempts, not after a USB error |
| `patches/test-double-send.diff` | test only: every control request is sent twice |
| `logs/` | one directory per series: `SUMMARY.txt` and the OpenOCD output of each session |

The patches apply to OpenOCD `src/jtag/drivers/kitprog.c` and carry its
licence, GPL-2.0-or-later. `logs/init-final-170711/candidate-retry.diff` is
the candidate as it was measured; `patches/control-retry.diff` differs from it
by one comment.

In the logs the home directory is replaced by `<home>`, the build directory by
`<work>` and the bench directory by `<bench>`.

## Builds

| Name in the logs | Source |
|---|---|
| `master` | 3afb6b9 plus the test command of change [10623](https://review.openocd.org/c/openocd/+/10623) (version string `g34c8b79`); `kitprog.c` is unmodified |
| `ps2` | the same, with `kitprog.c` of change 10618 patch set 2 (c27f4a1) |
| `diag` | `master` or `ps2` plus `diag-sleep-20ms.diff` |
| `fix` | `master` or `ps2` plus the candidate retry |
| `double` | the candidate retry plus `test-double-send.diff` |
| `0.12.0` | the 0.12.0 release tarball |

The test command queues W writes of zero to DP SELECT and R reads of DPIDR in
one batch: 5W + R bytes out, W + 5R bytes in. The byte counts in the summaries
are computed; the bulk transfers were not captured in these series.

## Batches

| Series | Builds | Result |
|---|---|---|
| `kp221-20261227-161114` | `master`, `ps2`, no sleep | stopped: the witness batch did not get through `init` |
| `kp221-20261227-162931` | `diag` | 20/28 (128 out, 160 in): bulk read timeout 3 of 3 on `master`, pass 3 of 3 on `ps2`; 24/8 and 8/24 pass on both |
| `kp221-20261227-163005` | `diag` | `ps2`: 30 of 30 pairs with 64, 128, 192 or 256 bytes out pass, and 8 of 8 pairs one byte off; `master`: 8 of 8 pairs one byte off pass; 59/1 on `master`: the follow-up read failed and the probe did not recover, run stopped |
| `kp221-20261227-170337` | `fix`, no sleep | same as `162931`: 20/28 times out 3 of 3 on `master`, passes 3 of 3 on `ps2` |

59/1 was not run with `ps2` on firmware 2.21.

## `init` on firmware 2.21

Sessions that only do `init` and `shutdown`. The count is the sessions that
print the SWD DPIDR.

| Series | Build | Plain `init` | With `kitprog init_acquire_psoc` |
|---|---|---|---|
| `init-161547` | `master` | 2 of 12 | 0 of 12 |
| `init-aba-162341` | `master`, alternating with `diag` | | 1 of 12 |
| `init012-161822` | `0.12.0` | 4 of 12 | not run |
| `init-diag20ms-162100` | `diag` | 12 of 12 | 12 of 12 |
| `init-aba-162341` | `diag`, alternating with `master` | | 12 of 12 |
| `qemu-debian13-guest` | `master`, in the guest | 8 of 12 | 3 of 12 |
| `qemu-debian13-guest` | `diag`, in the guest | 12 of 12 | 12 of 12 |

`usb-debug-set-protocol-zero-length.log` is one failed session with
`LIBUSB_DEBUG=4`: a control transfer completes with kernel status 0 and
`actual_length=0`, then `kitprog_set_protocol()` logs "Zero bytes
transferred".

## Sending the request again

| Series | What | Result |
|---|---|---|
| `init-retry-164927` | experiment, up to 4 attempts, with and without a 1 ms pause, against `master` | 16 of 16 for each variant, 0 of 16 for `master` |
| `init-candidate-165752` | candidate before the final wording, against `master` | 30 of 30, 0 of 10 for `master` |
| `init-final-170711` | candidate, alternating with `master` | with acquire 10 of 10 against 0 of 10; plain 10 of 10 against 1 of 10; 34 requests repeated, never more than once in a row |
| `double-send-170245` | every request sent twice, 9 sessions, and 3 with the candidate | target halted then running, same four flash words in all 12 |
| `double-and-srst-170927` | the same with a reset pulse, 8 sessions, and 4 with the candidate | same states and words in all 12; each session logs one "Polling failed, trying to reexamine" after the reset |

The three requests seen to come back empty are set protocol, SWD sequence and
acquire. The other three requests that use the same helper never came back
empty in these series.

## Limits

- One board, one Mac. The cause is not known.
- No native Linux or Windows host, no KitProg2.
- It is not known whether a request that returned no status byte was executed
  by the probe; the double-send series only show that running these requests
  twice did no harm on this board.
- The shell loops behind the `init-*` and `double-*` series were not kept;
  the command line of each session is in the first lines of its log.
