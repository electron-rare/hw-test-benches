# Control request trace for PaulStoffregen/cores PR 803

A variant of the bench in `../bench` that records what the host sends on
endpoint 0, to tell what was received when the board and the host disagree on
the alternate setting after a re-attach. Types `midi2_serial` and `midi2_x16`.

## Published results

`series-ard2-midi2_x16/` and `series-ard2-midi2_serial/`, 8 runs of 6
re-attaches each, arduino-cli builds: `SERIES.txt`, the 8 reports, the 8
summaries, and the decoded trace of run 8, which holds all 48 re-attaches (its
raw capture is `trace-*-08.txt.gz`). `series-ard-midi2_x16/SERIES.txt` is an
earlier series with an earlier image, stopped at its second run; see "One
difference in MIDI behaviour" below.

## What is traced

A ring of 4096 records in RAM, each with `micros()`, the alternate setting and
`usb_configuration` at that instant:

- every SETUP packet the core handles (`bmRequestType`, `bRequest`, `wValue`,
  `wIndex`, `wLength`), recorded before the core acts on it;
- every USB reset interrupt;
- the software detach and attach of the `rc` and `rz` commands.

## Changes to the firmware of the original bench

The core is a copy, `core-traced/`, of `cores-pr/teensy4` at
`de46013b0b496862e8cb80ed66bea15badf46f33` with `usb-trace.diff` applied:
two declarations and two calls in `usb.c`, which only write to RAM. The build
stops if the copy differs in anything else. To recreate it:

    cp -R ../cores-pr/teensy4 core-traced
    patch -d core-traced -p1 < usb-trace.diff
    mkdir -p .fw-overlay/cores
    ln -sfn ../../core-traced .fw-overlay/cores/teensy4
    cp ~/.platformio/packages/framework-arduinoteensy/package.json .fw-overlay/

`scripts/use_pr_core.py` reads the core from `.fw-overlay/cores/teensy4`.

A copy is needed because `endpoint0_setup()` is `static` and inlined into
`usb_isr()`, so the linker option `--wrap` cannot reach it. Replacing the
interrupt vector from the sketch would miss a SETUP that arrives while
`usb_isr()` is already running, which the core handles in its own loop.

In the sketch: the two `trace_event()` calls, `dump_trace()`, and `src/trace.c`.
The `rc`/`rz` commands and the status messages are those of `../bench`.

**One difference in MIDI behaviour.** While the alternate setting is 0, this
sketch sends no status, note or trace on its own (it still echoes what it
receives); `../bench` sends them as MIDI 1.0. Those packets stayed queued, reached
the host after it selected alternate 1 and could leave its UMP stream with a
stray word every second. In the second run of the first series here, that word
(`387df004`, a MIDI 1.0 packet) took the head of one build id message, and the
host tool stopped on "build id None". The same pattern is in
`../host/reports/run-midi2_audio_serial-reenum.out`, where it hit another
message. Why it recurs is not established.

## Reading the trace

The dump is sent only while the alternate setting is 1. It uses the same SysEx status messages as the rest of the sketch (ids
`0x50` to `0x59`), because `midi2_x16` has no serial port. It starts only after
30 s without any new record and only while configured, sends at most one record
per millisecond, and repeats every 10 s. A new record aborts the pass. So
nothing of the trace is sent during a series of re-attaches whose requests are
less than 30 s apart. Status messages and notes are sent every second as before.

Opening the MIDI ports can itself make the host send `SET_INTERFACE`, which is
recorded and restarts the 30 s: listen for at least 60 s.

## Run

Flashing erases what is on the board. Same guard as `../bench`: one `-e`, and
`BENCH_UPLOAD_ENV` naming it. All commands from the parent directory, with
`pio run -d trace` done. For each type, `midi2_x16` first, then
`midi2_serial`:

1. Flash, wait for the enumeration, close all MIDI software:

       BENCH_UPLOAD_ENV=midi2_x16 pio run -d trace -e midi2_x16 -t upload

2. Run the re-attach test of the original bench:

       python3 -I host/usb_report.py --variant midi2_x16 \
         --hex trace/.pio/build/midi2_x16/firmware.hex \
         --test reenum --outdir trace/reports

3. At once, capture the trace and decode it, keeping the raw file (`NN`: a
   new number each time):

       host/build/teensy_probe listen 60 > trace/trace-midi2_x16-NN.txt
       python3 -I trace/host/trace_decode.py trace/trace-midi2_x16-NN.txt

4. Repeat 2 and 3 eight to ten times without cutting the power. Beyond 4096
   records the decoder exits 1.
5. Pair by attachment number the "INFO device state" line of the report with
   the segment of the trace.

`host/run_series.py` does steps 2 and 3 in a loop. It does not flash, deletes
nothing, stops at the first command that fails, and appends to `SERIES.txt` a
header per launch and a line per run:

    python3 -I trace/host/run_series.py --type midi2_x16 --runs 8 \
      --usb-report host/usb_report.py --probe host/build/teensy_probe \
      --hex trace/.pio/build/midi2_x16/firmware.hex \
      --outdir trace/series-midi2_x16

Right after a flash `--expect-start` stays at 0; for a later launch without a
reboot, give the number of re-attaches already done. `usb_report.py` runs the
probe next to itself (`host/build/`); `--probe` is the one used for the trace
capture. When the series stops it prints the commands that save the trace still
held by the board: run them before anything else, without power-cycling or
reflashing. Exit code 124 means a command timed out.

**The trace is cumulative.** The trace of run 8 also holds the attachments of
runs 1 to 7. Count either in the last trace of a series only, or in each trace
only the range of its own run; adding up whole traces counts the same
re-attach several times. `trace_decode.py --only A-B` prints the summary of
attachments `A` to `B`.

**Pairing.** Attachment `n` of the trace is the `n`-th software re-attach since
the board started. A run is paired by the range written in `SERIES.txt`
("attachments `N-5..N` = passes 1..6"), not by the file number; passes are
`rz` odd, `rc` even. In the report, the "INFO device state" lines are one
before any re-attach, then two per pass (before, after): the line after pass
`k` is number `2k+1`.

**How many passes.** The 3 disagreements seen in 30 `rc` passes all come from
the arduino-cli builds (3 of 15); the PlatformIO builds have 0 of 15. At 3 of
15, about 11 `rc` passes give a 90 % chance of seeing one; that rate is not
established for a traced build, which adds time in the interrupt. A series
without a disagreement proves nothing.

**Reading a summary.** All `SET_INTERFACE` and `GET_INTERFACE` of the MIDI
interface are listed with their delay after the attach. The probe's read is the
first `GET_INTERFACE` 10 s or later (`PROBE_GET_MIN_MS`); an earlier one is the
host's own. The value "just before the next detach" comes after the probe has
opened the ports.

## arduino-cli build

`arduino/build.py` builds the same sketch and core with the arduino-cli
installation of `../arduino-ref` (a local folder, not published), which it only
reads, without network access:

    python3 -I trace/arduino/build.py

The images are `arduino/build/<type>/bench_midi2.ino.hex`; their build id ends
in ` trace ard`. To flash one (the command that worked for this bench):

    ~/.platformio/packages/tool-teensy/teensy_reboot -s
    ~/.platformio/packages/tool-teensy/teensy_loader_cli -mmcu=imxrt1062 -w -s -v \
      trace/arduino/build/midi2_x16/bench_midi2.ino.hex

Then steps 2 and 3, or `run_series.py`, with that `.hex`.

What `build.py` writes under `arduino/` (`data`, `build`, `sketch`, `user`,
`downloads`, `arduino-cli.yaml`) is generated, holds local absolute paths and
third-party files, and is not for publication.

The two halves of a value must be two consecutive messages of one source; a
pass with a half lost is set aside. The decoder exits nonzero on an empty or
truncated trace, on lost records, on an unreadable line, and when the number of attach records differs from the
sketch's `reconnects` counter. A SETUP or reset recorded between a detach and
the next attach is listed apart. Capture with the probe only; a report of
`usb_report.py` is not an input. The build id of this firmware ends in
` trace`.

## Limits

- The board records what reaches it. When the trace holds no `SET_INTERFACE`,
  the statement is "the board accepted no SET_INTERFACE". It does not tell what
  the host believes, what it tried to send, or anything about transactions that
  failed before a SETUP was accepted.
- Data and status stages are not recorded, nor whether a request was stalled.
- A SETUP overwritten by the next one before the interrupt reads it is not
  recorded (the core does not handle it either).
- In an interrupt that also handles a USB reset, a SETUP that arrives between
  the end of the core's SETUP loop and the clearing of `ENDPTSETUPSTAT` is
  discarded by the core and is absent from the trace.
- The `config` column is the core's `usb_configuration`, which a bus reset does
  not clear: it reads 1 during a re-enumeration.
- A USB reset and a SETUP pending in the same interrupt are recorded SETUP
  first, whatever their order on the wire.
- The added `micros()` and RAM writes change the timing slightly. A trace of
  this build is not a trace of the original one.
- A reboot (including the sketch's 10 s re-attach timeout) clears the trace.
- About 4096 records; beyond that the oldest are overwritten and the decoder
  refuses the trace.
