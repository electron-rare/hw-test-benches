# USB MIDI 2.0 bench for PaulStoffregen/cores PR 803

Result: all five USB types enumerate and pass notes both ways on macOS. Four
findings: type 0xD is read as 2 words, MIDI 1.0 packets reach the host after
the switch to alternate 1, the alternate setting survives `SET_CONFIGURATION`,
and `usbMIDI2` is not linkable as an object.

Added on 2026-12-27: audio streamed both ways on the audio type, the MQS pins
measured with an oscilloscope, a trace of the control requests on the board,
and a Linux guest under QEMU.

## What is tested

[PR 803](https://github.com/PaulStoffregen/cores/pull/803) adds USB MIDI 2.0
device descriptors for Teensy 4.x. This bench runs the PR on one Teensy 4.1
connected to a Mac, once for each of its five USB types. The MIDI sketches drive no pin; the audio sketch drives the two MQS pins (12 and 10).

| Name | Commit |
|---|---|
| base of the PR | `7f107ee0a309f3813ed13f0d8f615497eca2ee49` |
| PR head, built and run | `de46013b0b496862e8cb80ed66bea15badf46f33` |

| Environment | USB type | PID | bcdDevice | Groups |
|---|---|---|---|---|
| `midi2` | `USB_MIDI2` | 0x0485 | 0x0220 | 1 |
| `midi2_serial` | `USB_MIDI2_SERIAL` | 0x0489 | 0x0230 | 1 |
| `midi2_audio_serial` | `USB_MIDI2_AUDIO_SERIAL` | 0x048A | 0x0240 | 1 |
| `midi2_x4` | `USB_MIDI2_4` | 0x0485 | 0x0221 | 4 |
| `midi2_x16` | `USB_MIDI2_16` | 0x0485 | 0x0222 | 16 |

A sixth environment, `probe_usbmidi2_symbol`, is expected to fail at link time.

## Results

Run on 2026-12-26 and 27 (local time; the reports are in UTC) with macOS 27.3.
Retained traffic reports, all ending with `bench checks passed`:
`run-midi2-traffic-2.out`, `run-midi2_serial-flex-rerun2.out`,
`run-midi2_audio_serial-traffic.out`, `run-midi2_x4-traffic.out`,
`run-midi2_x16-traffic.out`, all in `host/reports/`. A passed verdict means that
the bench ran and its checks passed; findings about the PR are on the `RESULT`
lines and below.

`run-midi2_serial-flex-rerun1.out` gives the same results as `rerun2`, but it
precedes the published version of `host/usb_report.py`. The table and findings
for `midi2_serial` rest on `rerun2`. What changed in the tool between the two is
only partly established: the self-test inputs `host/testdata/listen-seq5.txt`
and `listen-seqd.txt` are received lines taken from `rerun1`, so the checks that
read them came after it.

| | `midi2` | `serial` | `audio_serial` | `x4` | `x16` |
|---|---|---|---|---|---|
| Descriptors read at high speed equal the build | yes | yes | yes | yes | yes |
| PID, bcdDevice, group count as in the PR | yes | yes | yes | yes | yes |
| Group Terminal Blocks protocol | 0x11 | 0x11 | 0x11 | 0x11 | 0x11 |
| CoreMIDI sources and destinations in MIDI 2.0 | yes | yes | yes | yes | yes |
| Notes both ways, on exactly the groups | 1 | 1 | 1 | 4 | 16 |
| 16-bit velocity `0xC123` kept both ways | yes | yes | yes | yes | yes |
| Type 0x5 packet (control) | read whole | read whole | read whole | read whole | read whole |
| Type 0xD packet | split | split | split | split | split |
| Alternate setting still 1 at SET_CONFIGURATION | 3 of 3 | 3 of 3 | 3 of 3 | 3 of 3 | 3 of 3 |
| MS header `wTotalLength`, alternate 1 | 31 | 31 | 31 | 37 | 61 |

### 1. Message type 0xD is read as 2 words

`usb_midi2.c` line 43 puts type 0xD with the 2-word types. UMP 1.1.2 Table 4
gives it 128 bits. The host sends
`D0100100 54455854 64657620 41424344`, then a note on. All words reach the
board (`RESULT flexdata`), but `usb_midi2_read_message()` returns them as 2,
then 1, then 2 words, and the last read takes the first word of the note on:

```
decoded sketch log (words per message as read):
  2: d0100100 54455854
  1: 64657620
  2: 41424344 40904000
  3: c1230000 10f80000 10f80000
```

The note is lost. See `decoded sketch log` in each retained traffic report.

### 2. MIDI 1.0 packets reach the host after the switch to alternate 1

The sketch of this bench sends MIDI 1.0 while alternate 0 is active. macOS
selects alternate 1 when a program opens the port. Counted over the 13 run
reports:

```
$ python3 -I host/recount.py
...
first listen after GET_INTERFACE said alternate 0: 39
  with the MIDI 1.0 note 643c9009: 39 of 39
  starting with a MIDI 1.0 packet: 39 of 39
  with a shifted UMP stream:       2 of 39

first listen after GET_INTERFACE said alternate 1: 34
  with the MIDI 1.0 note 643c9009: 0 of 34
  starting with a MIDI 1.0 packet: 1 of 34
  with a shifted UMP stream:       3 of 34
```

So each of the 39 times, the host received USB-MIDI 1.0 words, read as UMP. One
of the 39 comes from `run-midi2_serial-traffic.out`, made with the earlier host
tool, where the two sources are not labelled; its first word is `643c9009` as
well. In
2 of them the UMP stream then stayed misaligned and notes were garbled:
`run-midi2-traffic.out` (from line 232) and
`run-midi2_audio_serial-reenum.out` (listen starting at line 3256). The 3
shifted listens after alternate 1 are those same two streams, still misaligned
before the next re-enumeration: `run-midi2-reenum.out`, lines 82 and 442 (the
run that followed `run-midi2-traffic.out`), and
`run-midi2_audio_serial-reenum.out`, line 3969. The one listen after alternate 1
that starts with a MIDI 1.0 packet is this last one.

From reading the code: `SET_INTERFACE` flushes the pending buffer (`usb.c` line
670) and nothing drops what is already queued. There is no USB trace to
confirm it. A sketch that sends nothing before alternate 1 should not show this
(not tried).

### 3. The alternate setting is not reset by SET_CONFIGURATION

The sketch detaches and re-attaches USB without restarting the CPU.
`usb_midi2_alt_setting` is still 1 when `SET_CONFIGURATION` is handled, 3 times
out of 3 on each type; in the control passes, where the sketch zeroes it while
detached, it reads 0. USB 2.0 (9.2.3) says the default is 0. Only
`SET_INTERFACE` writes the variable (`usb.c` line 669). With macOS, in 3 of
the 30 re-attaches where the variable was left at 1, the board still answered
alternate 1 to `GET_INTERFACE` while `ioreg` showed alternate 0
(`arduino/reports/run-midi2_serial-reenum.out` line 2006,
`arduino/reports/run-midi2_x16-reenum.out` lines 4320 and 6651); in the 30
control passes, never. The checks that followed those 3 passed. The `ioreg`
field was not checked against a USB capture. See the `RESULT reenum` line of
each
`run-*-reenum.out`. A board-side trace of 96 more re-attaches is described in
[Control requests traced on the board](#control-requests-traced-on-the-board).
The values themselves are in the second `30067d07` line
received from source `rx@1` after each `listen 1 rz` (control, `00000000`) and
`listen 1 rc` (run, `00000001`).

### 4. `usbMIDI2` is declared but never defined

The definition sits in a `.c` file under `#ifdef __cplusplus` (`usb_midi2.c`
line 81). `usbMIDI2.read()` and `write()` link because they are inlined
(`bench/build-all.log`); taking the address of the object fails at link time
(`bench/build-probe_usbmidi2_symbol.log`, line 114).

### Also observed

`wTotalLength` of the MS header of alternate 1 is 31, 37 or 61; USB MIDI 2.0
Table 5-2 says 7, and also says the field is not used. macOS enumerates the
board all the same.

## Audio streamed both ways

Sketch and scripts in [audio/](audio/README.md). `USB_MIDI2_AUDIO_SERIAL` (the
PR type) and `USB_MIDI_AUDIO_SERIAL` (stock type, control), PlatformIO builds,
playback and recording with `ffmpeg` on macOS 27.3.

| | PR type | stock type |
|---|---|---|
| Mac to board, `AUD` lines with 1000 / 1500 Hz, RMS 0.354, no underrun or overrun | 14 | 14 |
| Board to Mac, level and 440 / 880 Hz | pass | pass |
| Board to Mac, windows with purity below 0.999 (of 172) | 60 | 83 |
| Scope series, conditions with 10 or 11 buffer overruns and 1 underrun (of 20) | 3 | 8 |

The `AUD` counts are those of `audio/runs/serial-*.log`, the continuity counts
those of `audio/runs/rejudge-*.out`. One recording per type. Both types show the
flagged windows and the overruns. The counts differ between the types; with one
recording and one series each, this is no comparison of the two. The cause of
the overruns is not established. This says nothing about audio quality,
latency or long-run drift.

## MQS output on the oscilloscope

Mac to board to MQS, Hantek 6022BL on pins 12 and 10, `sigrok-cli`. For each
type, four conditions (no playback, zeros, 1000 / 1500 Hz, 1100 / 1650 Hz)
three times, and a sweep from 100 / 150 to 10000 / 15000 Hz.

| | PR type | stock type |
|---|---|---|
| Rows of the two `RESULTS.tsv` of the type with status 0 | 84 of 84 | 84 of 84 |
| of which judgments on a pin | 64 | 64 |
| of which serial rows | 20 | 20 |

An expected tone read a depth of 0.208 to 0.238 of the pin swing (threshold
0.1), an absent one at most 0.0016 (limit 0.02). The serial rows check that a
stream is present or not; the frequencies they list come from the sketch's
detector and are not judged (they are wrong from 3 kHz up). Not measured:
distortion, level, crosstalk, cuts. Data: `audio/runs/four-*`,
`audio/runs/sweep-*`.

## Control requests traced on the board

Sources in [trace/](trace/README.md). A copy of the core with two hooks in
`usb.c` (`trace/usb-trace.diff`) records every SETUP packet in RAM. 48 software
re-attaches per type, half `rc` (the alternate setting is kept while detached)
and half `rz` (zeroed, control). arduino-cli builds.

| | `midi2_x16` `rc` | `midi2_x16` `rz` | `midi2_serial` `rc` | `midi2_serial` `rz` |
|---|---|---|---|---|
| Re-attaches | 24 | 24 | 24 | 24 |
| No `SET_INTERFACE` before the probe's `GET_INTERFACE` | 3 | 5 | 7 | 11 |
| Board answered alternate 1 | 3 | 0 | 7 | 0 |

In both types, the `rc` re-attaches answered with alternate 1 are exactly those
with no `SET_INTERFACE`. The reports show `ioreg` at alternate 0 for the same
re-attaches (3 and 7). A `SET_INTERFACE` does arrive later in all 96, when a
program opens the port; it is missing only between the attach and the first
`GET_INTERFACE`. In `rz` it was missing too, 5 and 11 times, and the board
then answered 0. Counted in
`trace/series-ard2-*/trace-*-08.decoded.txt` and `report-*.log`.

Reading of the code, not tried: zeroing `usb_midi2_alt_setting` in the
`SET_CONFIGURATION` case of `usb.c` would make these answer 0, as `rz` does.

Not established: what macOS believes or why it skips the request. The board
records only what it accepts, and the added hooks change the timing slightly.

## Linux guest (QEMU, not a native test)

Fedora Cloud 43 arm64, kernel 6.17.1, under QEMU on the same Mac, the Teensy
handed over with `usb-host`. Everything still goes through the macOS USB stack.
Details in [guest/](guest/README.md).

- Two 12 s `arecord` recordings of the PR type: level and 440 / 880 Hz pass, no
  window below 0.999 (`guest/audio/judge-audio*.out`). The stock type was not
  recorded in the guest. That the windows flagged on macOS come from the macOS
  capture path is a likely reading, not a proof.
- One playback to the board in the guest (`guest/audio/serial-play.log`): no
  overrun, but the left frequency read by the sketch was off by more than 1 %
  in 3 of the 14 seconds with a stream (1066, 1094 and 1100 Hz for 1000 Hz).
  Cause not established.
- usbmon next to the board trace for one `rc` and one `rz` re-attach of
  `midi2_serial`: the one `SET_INTERFACE` of each capture is in the board trace; the guest sent
  no `GET_INTERFACE`
  (`guest/runs-serial-1/pair-*.txt`).

## Two first attempts failed

Both reports are published and end with `verdict: NOT passed`. They come from
the same builds as the runs that passed.

- `run-midi2_serial-traffic.out`: a defect of the host tool. macOS exposes two
  CoreMIDI sources ("Main" and "MIDI 2.0") that deliver the same stream, and the
  probe did not tell them apart, so the log was doubled and the type 0x5 control
  failed. The tool was then corrected to tag each line (`rx@N`); the published
  code is the corrected one. A capture of the merged case is kept as a
  known-bad input in `host/testdata/`.
- `run-midi2-traffic.out`: not a tool defect. The UMP stream was shifted after
  queued MIDI 1.0 packets (finding 2), the capture of the note test came out
  empty and the control failed. `run-midi2-traffic-2.out` is the next traffic run
  of that type, after a new upload (`upload-midi2-2.log`).

## Build

Requirements, already installed: PlatformIO with `teensy@6.0.0` and
`framework-arduinoteensy` 1.162.0. Nothing else is installed or modified.
From the directory holding this file:

```sh
git clone https://github.com/PaulStoffregen/cores.git cores-pr
git -C cores-pr fetch origin pull/803/head
git -C cores-pr checkout de46013b0b496862e8cb80ed66bea15badf46f33
mkdir -p bench/.fw-overlay/cores
ln -sfn ../../../cores-pr/teensy4 bench/.fw-overlay/cores/teensy4
cp ~/.platformio/packages/framework-arduinoteensy/package.json bench/.fw-overlay/
pio run -d bench -v

mkdir -p host/build
clang -Wall -Wextra -o host/build/teensy_probe host/teensy_probe.c \
  -framework IOKit -framework CoreFoundation -framework CoreMIDI
python3 -I host/expected_from_elf.py
python3 -I host/usb_report.py --self-test
```

`bench/scripts/use_pr_core.py` points the builder at `bench/.fw-overlay` for the
duration of the build. It stops unless `cores-pr` is at the PR head and clean,
and defines the build id (environment, core commit, build date) that the sketch
reports. `build_unflags = -DUSB_SERIAL` is required: the builder adds that flag
for USB types it does not know.

`host/expected/` holds the descriptors extracted from the builds that were run;
`expected_from_elf.py` overwrites them. The `.hex` files are not published;
their sha256 is at the top of each report.

## Run one variant

Before flashing: connect exactly one Teensy, close the Teensy Loader and all
MIDI software. Uploading erases whatever is on the board. `-e` must be given
exactly once and `BENCH_UPLOAD_ENV` must name the same environment, otherwise
the upload is refused.

```sh
python3 -I host/usb_report.py --phase before
BENCH_UPLOAD_ENV=midi2 pio run -d bench -e midi2 -t upload
# wait a few seconds for the device to enumerate
python3 -I host/usb_report.py --variant midi2 \
  --hex bench/.pio/build/midi2/firmware.hex --traffic --test flexdata
python3 -I host/usb_report.py --variant midi2 \
  --hex bench/.pio/build/midi2/firmware.hex --test reenum
```

Re-enumeration runs last and alone (a little over 2 minutes). Do not rebuild between the
upload and the reports: the build id is compared with the one in the `.hex`.
If the loader waits, press the PROG button and run the upload again.
`midi2`, `midi2_x4` and `midi2_x16` have no CDC serial port. Between variants,
remove the old "Teensy MIDI" entry in Audio MIDI Setup.

Serial numbers, host names and home paths are replaced by the tool. Each
`run-*.out` ends with the name of a `usb-*.txt` copy of the same text; the
copies are not published.

## How it works

Without modifying the core, two functions are intercepted with the linker
option `--wrap`: `usb_midi_read_message` (words pulled by the PR's UMP reader,
before it groups them) and `usb_midi_configure` (called from the
`SET_CONFIGURATION` handler). The sketch echoes channel voice messages only and
never answers discovery, MIDI-CI or SysEx. Its status travels as SysEx with
manufacturer ID 0x7D, described at the top of `bench/src/main.cpp`.

## Limits

- One board, one Mac, one macOS version. Nothing is said about Windows or
  native Linux; the Linux guest above runs under QEMU.
- No USB analyzer. The board trace holds control requests only. CoreMIDI may translate between protocols, so words seen on
  the host are not proof of the wire format.
- Not a conformance test. Audio is checked for presence, tones and gross cuts
  only. No MIDI throughput or loss measurement.
- The detach is done by the sketch, not by unplugging the cable.

## How this was made

The bench was written and reviewed with AI agents, then run on a physical
Teensy 4.1.

## Licence

MIT, see `LICENSE` at the root of this repository. The Teensy core is not
included: clone it at the commit given above.

## Arduino build

The same five variants built with `arduino-cli` and the Teensy package 1.62.0 give the
same descriptors and the same results: see [arduino/README.md](arduino/README.md).
