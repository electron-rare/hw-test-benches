# USB MIDI 2.0 bench, third round: PR 803 at 40d88d3

Result, on the five USB types: with `40d88d3` a sketch can call both `usbMIDI` and
`usbMIDI2` at alternate 1 without losing a message from the host; the same sketch
on `6a7afe3` loses some. The switch from alternate 0 to 1 is clean, 55 times out
of 55. A switch that lands inside a `usbMIDI` write still lets old MIDI 1.0 words
out (`USB_MIDI2` only, window stretched).

Short follow-up of
[../teensy41-usb-midi2-pr803-6a7afe3/](../teensy41-usb-midi2-pr803-6a7afe3/README.md),
which explains the tools, the interrupted write and
the limits. Same board, Mac and versions, night of 2026-12-28.

Type `USB_MIDI2` unless another one is named.

| Test | Core | Tried | Result | Evidence |
|---|---|---|---|---|
| Type 0x5, type 0xD, `wTotalLength`, notes both ways | `40d88d3` | 1 | pass | `reports/run-midi2-traffic.out` |
| Switch 0 to 1, ordinary sketch | `40d88d3` | 10 | 10 clean | `reports/transitions-midi2/` |
| Switch inside a `usbMIDI` write, window stretched | `40d88d3` | 5 | 5 with MIDI 1.0 words | `reports/race/` (`rc`) |
| Switch just after the write (control) | `40d88d3` | 5 | 5 clean | `reports/race/` (`rz`) |
| Both APIs called at alternate 1 | `40d88d3` | 5 | 5 pass, no word taken by `usbMIDI` | `reports/both-40d88d3/` |
| Switch 0 to 1, same sketch | `40d88d3` | 5 | 5 clean | `reports/both-transitions/` |
| Both APIs, types 0x5 and 0xD, `wTotalLength`: `serial`, `audio_serial`, `x4`, `x16` | `40d88d3` | 3 each | all pass, no word taken by `usbMIDI` | `reports/both-midi2_*/` |
| Switch 0 to 1, same sketch, same four types | `40d88d3` | 10 each | 10 clean each | `reports/both-transitions-midi2_*/` |
| SET_CONFIGURATION with the setting left at 1 (`rc`) | `40d88d3` | 9 | 1 on arrival, 0 after the core's reset, 9 times | `reports/reset/` |
| SET_CONFIGURATION, setting zeroed before (`rz`, control) | `40d88d3` | 9 | 0, 0 | `reports/reset/` |
| Both APIs called at alternate 1 (known bad) | `6a7afe3` | 3 | 3 fail | `reports/both-control-6a7afe3/` |

## The sketch that calls both

`both/` reads `usbMIDI`, then `usbMIDI2`, on every pass, and writes two `usbMIDI`
notes a second, whatever the alternate setting. The host sends known sequences
and compares, word for word, what `usbMIDI2` read.

- `midi1_took_at_1`: times `usbMIDI.read()` left fewer words waiting than before.
  0 on `40d88d3`; 5, 13, then 24 (running total) on `6a7afe3`.
- `midi1_sent_at_1`: `usbMIDI` notes written at alternate 1. They reach the host
  on `6a7afe3` (`643c9009`), never on `40d88d3`.

The known-bad image is `both/` built on `6a7afe3`, with that commit as `PR_HEAD` in
`both/scripts/upload_guard.py` and `host/usb_report.py`.

## The reset on the unmodified core

`reset/` is the sketch of `trace/` in the previous round, built on the pristine
core. The two values around the core's reset are read by wrapping
`usb_midi_configure()` and `usb_midi2_configure()` at link time, in the same
interrupt, so the hooks added to `usb.c` are not needed.

## Build and run

As in the previous round, with `40d88d3c70d7b772fd2cd08095eb62af6e82d661` checked
out in `cores-pr` and the directories `bench`, `race`, `both` and `reset`. The
exact sequences are `logs/run-1.sh`, `logs/run-2.sh` and `logs/run-3.sh`.

## Not covered

The interrupted write was run on `USB_MIDI2` only. Real MIDI 1.0 messages from the
host at alternate 0 were not tried. Low traffic only. Messages from the board to
the Mac are checked for content, not counted for losses.

Written and reviewed with AI agents, then run on a physical Teensy 4.1. The word
counter of `both/` was changed after its review.
