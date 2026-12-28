# USB MIDI 2.0 bench, second round: PR 803 at 6a7afe3

Result: on all five USB types the switch from alternate 0 to 1 is clean, 80
times out of 80, and the points found on `de46013b` that were measured again are
fixed. One narrow case is left: if the switch lands inside a `usbMIDI` write,
the MIDI 1.0 words already in the buffer go out at alternate 1.

Follow-up of [../teensy41-usb-midi2-pr803/](../teensy41-usb-midi2-pr803/README.md),
which measured `de46013b` and is left as it was. Its README explains the sketch,
the host tools and their limits; only what changed is described here.

| | Commit |
|---|---|
| Core, built and run | `6a7afe392d9bac9e3c7d0c27d83596548d9e4278` |
| Measured before | `de46013b0b496862e8cb80ed66bea15badf46f33` |

2026-12-28, one Teensy 4.1, macOS 27.3 on an Apple M5, 480 Mb/s, PlatformIO
`teensy@6.0.0`, framework 1.162.0. The table of every test, with the number of
attempts and the evidence, is in [reports/REPORT.md](reports/REPORT.md).

## What is new

- `host/transitions.py` drives and judges switches from alternate 0 to 1. An
  attempt counts only if GET_INTERFACE said 0 before CoreMIDI was used and 1
  after. Empty and invalid attempts are kept and counted apart.
- `trace/` also records the alternate setting before and after the core's own
  reset in SET_CONFIGURATION. The first bench read it before that reset.
- `race/` makes the switch land inside a `usbMIDI` write.
- `bench/src/main.cpp` is the sketch of the first bench, unchanged.

## The interrupted write

`usb_midi_reset()` keeps the current buffer when it interrupts a write
(`tx_noautoflush` is 1). If MIDI 1.0 words are already in that buffer, they are
sent at alternate 1. The host receives three old Note On, then the first UMP:

```
643c9009 643c9009 643c9009 40903c00
```

5 times out of 5 (`rc` in `reports/race/`). With the same wait just after the
write, 0 out of 5 (`rz`).

The window is stretched, or it would hardly ever be hit: the sketch wraps
`usb_start_sof_interrupts()`, which the core calls near the end of the write, and
waits there for the switch. The core is not modified. This shows what happens,
not how often. When a program uses MIDI, macOS sends SET_INTERFACE twice, 0.3 to
0.6 ms apart, and the sketch waits for both; from reading the code, the second one
would normally discard the words. Just after the attach the two are 5 to 9 ms
apart (17 times out of 18), so it may protect less there. The gaps come from
`reports/reset-trace/trace-midi2-0*.summary.txt`.

## Build and run

From this directory. Flashing erases what is on the board.

```sh
git clone https://github.com/PaulStoffregen/cores.git cores-pr
git -C cores-pr fetch origin pull/803/head
git -C cores-pr checkout 6a7afe392d9bac9e3c7d0c27d83596548d9e4278
cp -R cores-pr/teensy4 trace/core-traced
patch -d trace/core-traced -p1 --no-backup-if-mismatch < trace/usb-trace.diff
for d in bench race trace; do
  mkdir -p $d/.fw-overlay/cores
  cp ~/.platformio/packages/framework-arduinoteensy/package.json $d/.fw-overlay/
done
ln -sfn ../../../cores-pr/teensy4 bench/.fw-overlay/cores/teensy4
ln -sfn ../../../cores-pr/teensy4 race/.fw-overlay/cores/teensy4
ln -sfn ../../core-traced trace/.fw-overlay/cores/teensy4
for d in bench race trace; do pio run -d $d; done

mkdir -p host/build
clang -Wall -Wextra -o host/build/teensy_probe host/teensy_probe.c \
  -framework IOKit -framework CoreFoundation -framework CoreMIDI
python3 -I host/expected_from_elf.py
python3 -I host/usb_report.py --self-test
python3 -I host/transitions.py --self-test
```

The switch, ordinary sketch (about 25 s per attempt, no MIDI software open):

```sh
BENCH_UPLOAD_ENV=midi2 pio run -d bench -e midi2 -t upload
python3 -I host/transitions.py --variant midi2 \
  --hex bench/.pio/build/midi2/firmware.hex --count 30 --outdir my-switches
```

The interrupted write:

```sh
BENCH_UPLOAD_ENV=midi2 pio run -d race -e midi2 -t upload
python3 -I host/transitions.py --race \
  --hex race/.pio/build/midi2/firmware.hex --count 10 --outdir my-race
```

The reset, with the trace image:

```sh
BENCH_UPLOAD_ENV=midi2 pio run -d trace -e midi2 -t upload
python3 -I trace/host/run_series.py --type midi2 --runs 3 \
  --usb-report host/usb_report.py --probe host/build/teensy_probe \
  --hex trace/.pio/build/midi2/firmware.hex --outdir my-reset
```

## Notes on the evidence

- `reports/transitions-pilot/` is a stopped series, not counted: the script read
  GET_INTERFACE after querying CoreMIDI, and macOS switches at that query.
- The switches were run with successive versions of `transitions.py`. Changes
  made after the `midi2` series add the other USB types and `--race`; those made
  after the other four types concern `--race` only.
- Each `usb-*.txt` named at the end of a report is a copy of it, not published.
  The raw traces of `reports/reset-trace/` are compressed.
- The sha256 of the images are in `logs/identity.txt` and `logs/race-sha256.txt`
  (in the first, the trace and ordinary images; the race image was built later).
  A rebuild gives another hash, because the build date is in the image.

## Limits

- One board, one Mac. No failure in 80 switches does not prove there is none.
- Not tried: a switch while the core waits for a free buffer (queue full).
- No USB analyser, no Windows or Linux, full speed not observed, audio not run.
- `read()` at alternate 0 returned 0, but nothing was waiting to be read.

## How this was made

Written and reviewed with AI agents, then run on a physical Teensy 4.1.

MIT, see `LICENSE` at the root. The Teensy core is not included.
