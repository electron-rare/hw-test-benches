# PR 803 at 6a7afe3 on a Teensy 4.1: targeted campaign, 2026-12-28

Core `6a7afe392d9bac9e3c7d0c27d83596548d9e4278`, clean and unmodified for the ordinary image.
All five USB types for the switch, `USB_MIDI2` for the reset and the interrupted write. macOS 27.3 (26C62), Apple M5, link at 480 Mb/s,
PlatformIO teensy@6.0.0, framework 1.162.0. Image hashes: `../logs/identity.txt`.

| Test | Kind | Tried | Valid | Raw result | Verdict | Evidence |
|---|---|---|---|---|---|---|
| Five USB types build | build | 5 | 5 | all succeed | PASS | `../logs/build-all.log` |
| `usbMIDI2` address taken | link only, never flashed | 1 | 1 | links | PASS | `../logs/build-probe_usbmidi2_symbol.log` |
| Host self-tests | self-test | 3 tools | 3 | 0 failure | PASS | `../logs/self-test-*.txt` |
| Alternate 0 to 1, baseline order | board | 30 | 30 | 0 contaminated, 0 shifted, 0 dropped | PASS | `transitions-baseline-order/` |
| Alternate 0 to 1, direct listen | board | 10 | 10 | 0 contaminated, 0 shifted, 0 dropped | PASS | `transitions-direct-order/` |
| Alternate 0 to 1, `serial`, `audio_serial`, `x4`, `x16` | board | 10 each | 10 each | 0 contaminated, 0 shifted, 0 dropped | PASS | `transitions-midi2_*/` |
| Traffic, type 0x5, type 0xD, `wTotalLength`, same four types | board | 1 each | 1 each | as `midi2` | PASS | `types/run-*-traffic.out` |
| Switch inside a `usbMIDI` write, window stretched (`rc`) | board, race image | 5 | 5 | see "Interrupted write" | FAIL | `race/` |
| Switch just after the write (`rz`, control) | board, race image | 5 | 5 | see "Interrupted write" | PASS | `race/` |
| Type 0x5 control | board | 1 | 1 | whole | PASS | `run-midi2-traffic.out` |
| Type 0xD | board | 1 | 1 | 4 words, next note intact | PASS | `run-midi2-traffic.out` |
| MS header `wTotalLength`, alternate 1 | ELF, both speeds; board, high speed only | 1 | 1 | 7 | PASS | `run-midi2-traffic.out`, `../host/expected/` |
| SET_CONFIGURATION, `rc` | board, trace image | 9 | 9 | 1 on arrival, 0 after the core's reset | PASS | `reset-trace/`, `reset-witness.txt` |
| SET_CONFIGURATION, `rz` (control) | board, trace image | 9 | 9 | 0, 0 | PASS | same |
| GET_INTERFACE seen before any SET_INTERFACE | board, trace image | 18 | 0 | macOS sent SET_INTERFACE first each time | INCONCLUSIVE | `reset-trace/trace-midi2-03.summary.txt` |
| UMP `write()` at alternate 0 | board, trace image | 77 calls per run, 3 runs | all | 0 returned | PASS | `reset-trace/report-*.log` |
| UMP `read()` at alternate 0 | board, trace image | as above | none discriminating | 0 returned, nothing pending | INCONCLUSIVE | same |

Counted apart, not in the table: `transitions-pilot/` (stopped; the bench read
GET_INTERFACE after the CoreMIDI query, too late) and three set-up attempts,
`transitions-check-*/`, all clean.

`race-check/` (one `rz`, one `rc`) is also counted apart: same outcome as `race/`.

## Interrupted write

`../race/` wraps `usb_start_sof_interrupts()`, which `usb_midi_write_packed()`
calls while `tx_noautoflush` is still 1, and waits there for the switch. The
core is not modified. Three MIDI 1.0 notes are in the buffer. After the switch
the three notes `643c9009` reach the host; the board's own endpoint state
(`primed`, bit 8) says a transfer was queued after the reset. With the same wait
just after the write, nothing goes out.

- The window is stretched on purpose: this says nothing about how often it happens.
- macOS sends SET_INTERFACE 1 twice: 0.27 to 0.55 ms apart when a program uses
  MIDI, 5 to 9 ms apart just after the attach (17 of 18). The bench waits 20 ms after the
  last one. Without that, the second request would probably discard the words
  (code reading, not measured).
- The other wait in the core, for a free buffer when the queue is full, was not tried.

## Differences from the baseline

- The baseline (39 of 39 contaminated, 2 shifted) covers five USB types, and so does this campaign (80 switches).
- The old core was not flashed again on this day. That the tool still detects
  the defect rests on replaying the 72 recorded switches: 72 contaminated.
- macOS selects alternate 1 as soon as CoreMIDI is queried, before a port is opened.
- The reset was read with a traced copy of the core (`trace/usb-trace.diff`),
  which changes the timing slightly. The main test used the ordinary sketch.

## Limits

- No failure in 80 switches (40 on `midi2`, 10 on each other type) does not prove there is none.
- No USB analyser. Full speed not observed. No Windows, Linux or audio.
- Bench reviewed by Claude Opus before the runs. The race image was reviewed
  three times, last version included; the early fixes to `transitions.py` were
  read again during those reviews. No review by another model
  family (quota).
