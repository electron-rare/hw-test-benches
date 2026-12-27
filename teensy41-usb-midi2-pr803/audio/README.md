# USB audio bench for cores PR 803

Teensy 4.1, core at `de46013b0b496862e8cb80ed66bea15badf46f33`, one Mac, Audio
library 1.3 of the installed `framework-arduinoteensy` 1.162.0 package.

| Environment | USB type | Role |
|---|---|---|
| `midi2_audio_serial_audio` | `USB_MIDI2_AUDIO_SERIAL` | under test |
| `midi_audio_serial_stock` | `USB_MIDI_AUDIO_SERIAL` | control |

The audio code itself is unchanged by this PR; the stock type is the control.
Both report PID 0x048A, so the `AUDID` line says which one is running.

Published here: the sketch, the host scripts, and under `runs/` the result
tables, the judgments and the serial logs. Not published: the oscilloscope
captures (`scope-*.csv`, about 1.3 GB), the recordings and the stimulus files
(`.wav`, `gen` recreates the stimuli). Judging a series again therefore needs a
new capture.

## What is measured

| Direction | Signal | Judged on |
|---|---|---|
| host to board | 1000 Hz left, 1500 Hz right, from a WAV | `AUD` lines on Serial |
| board to host | 440 Hz left, 880 Hz right, amplitude 0.5 | a recording made on the host |
| physical | host audio copied to MQS | oscilloscope |

One `AUD` line per second gives, per channel, the peak and RMS level (fraction
of full scale) and the detected frequency (0 when silent), plus:

- `usb_in_updates`, `rxR_blocks`: audio blocks received, out of
  `graph_updates` (about 344 per second). Blocks with zero RMS are a silent
  stream; no block is no stream.
- `rx_alt`, `tx_alt`: alternate setting of the two streaming interfaces.
- `underruns`, `overruns`: increase of the core counters. `underruns` also
  grows while the host is not streaming.
- `usb_vol`: volume set by the host. The sketch does not apply it.

Thresholds are constants at the top of `host/audio_check.py`.

Host to board (`serial`): the port is drained for 2 s, then every line must be
good, and there must be at least `seconds - 3` of them: blocks at least 300,
`rx_alt=1`, RMS at least 0.05, frequency within 1 %, peak/RMS 1.414 +/- 0.05,
`t` stepping by 1000 +/- 50 ms, at most 5 underruns plus overruns in a second
(an arbitrary limit), and an `AUDID` line naming `--env`.

Board to host (`wav`), two verdicts. Transport: two channels, the requested
duration, level in every window, and frequency: the median over the windows,
and every clean window. Continuity: windows of 8192 samples, half overlapping,
whose energy around the peak is below 0.999; they are listed with their
frequency, which a brief cut can move.

Continuity is judged board to host only. Host to board, the script reports the
underrun and overrun totals and does not judge continuity.

`--expect-tx-alt 1` wants `tx_alt=1` on at least 5 lines.

Exit status: 0 passed, 1 failed, 2 could not be run, 3 transport passed but
continuity flagged.

This is not a test of audio quality, latency or long-run clock drift.

## Build

With `../cores-pr` at the PR head and clean, and `teensy@6.0.0` installed:

```sh
pio run -e midi2_audio_serial_audio -e midi_audio_serial_stock
python3 -I host/audio_check.py --self-test
```

`.fw-overlay/` holds `cores/teensy4`, a link to `../../../cores-pr/teensy4`, and
a copy of the `package.json` of `framework-arduinoteensy`. The libraries are
those of the installed package.

## Core overlay

From `audio/`, before the first build:

```sh
git clone https://github.com/PaulStoffregen/cores.git ../cores-pr
git -C ../cores-pr fetch origin pull/803/head
git -C ../cores-pr checkout de46013b0b496862e8cb80ed66bea15badf46f33
mkdir -p .fw-overlay/cores
ln -sfn ../../../cores-pr/teensy4 .fw-overlay/cores/teensy4
cp ~/.platformio/packages/framework-arduinoteensy/package.json .fw-overlay/
```

## Run

Flashing erases what is on the board. Connect exactly one Teensy. Do the whole
sequence once per environment: the control first, then again with
`ENV=midi2_audio_serial_audio`.

```sh
ENV=midi_audio_serial_stock
BENCH_UPLOAD_ENV=$ENV pio run -e $ENV -t upload
ls /dev/cu.usbmodem*
python3 -I host/audio_check.py gen tone.wav --seconds 30
```

Playback goes straight to the Teensy through `ffmpeg`, which leaves the Mac's
default output alone. List the output devices:

```sh
ffmpeg -f lavfi -i anullsrc -t 0.1 -f audiotoolbox -list_devices true -
```

The Teensy appears twice, input then output; `P` is the index of the second.
List the input devices for the recording (the terminal needs microphone access):

```sh
ffmpeg -f avfoundation -list_devices true -i ""
```

Then, in one terminal, with `R` the recording index (it was 0 in the runs made)
and `PORT` the serial port:

```sh
rm -f rec.wav
T0=$(date +%s)
ffmpeg -nostdin -re -i tone.wav -f audiotoolbox -audio_device_index P - &
ffmpeg -nostdin -f avfoundation -i ":R" -t 14 -c:a pcm_s16le rec.wav &
sleep 3
python3 -I host/audio_check.py serial PORT --env $ENV --seconds 14 \
  --expect-tx-alt 1 --log serial-$ENV.log
echo "serial status $?"
wait
python3 -I host/audio_check.py wav rec.wav --seconds 8 --newer-than $T0
echo "wav status $?"
```

The recording lasts 14 s so that enough serial lines see it after the 3 s wait
and the 2 s drain.

## Scope capture

`AudioOutputMQS` drives pin 12 (left) and pin 10 (right). Hantek 6022BL, x10
probes directly on the pins without an RC filter, ground clips on GND: CH1 on
pin 12, CH2 on pin 10. For the four captures below, the environment running was
`midi2_audio_serial_audio`.

```sh
python3 -I host/audio_check.py gen zeros.wav --seconds 30 --level 0
python3 -I host/audio_check.py gen tone-1000-1500.wav --seconds 30
python3 -I host/audio_check.py gen tone-1100-1650.wav --seconds 30 \
  --freq-left 1100 --freq-right 1650
# playback, P as above, one file per capture (none for "noplay"):
ffmpeg -nostdin -re -i zeros.wav -f audiotoolbox -audio_device_index P -
sigrok-cli -d hantek-6xxx -c samplerate=1m --samples 600000 -C CH1,CH2 -O csv -o scope-zeros.csv
```

`--samples 600000` was asked for the captures made by hand; each file held
1048576 samples per channel.

The four captures are `noplay`, `zeros`, `tone1000` and `tone1100`, in that
order, about 1 s each.

The captures of this first trial (`runs/scope2/`) are not published; cite the
series below. Judgments, as run on them:

```sh
ABSENT=(--expect 1000 --also 1100 --also 1500 --also 1650 --expect-absent)
for c in CH1 CH2; do
  python3 -I host/scope_check.py scope-noplay.csv --channel $c "${ABSENT[@]}"
  python3 -I host/scope_check.py scope-zeros.csv --channel $c "${ABSENT[@]}"
done
python3 -I host/scope_check.py scope-tone1000.csv --channel CH1 --expect 1000 --also 1500
python3 -I host/scope_check.py scope-tone1000.csv --channel CH2 --expect 1500 --also 1000
python3 -I host/scope_check.py scope-tone1100.csv --channel CH1 --expect 1100 --also 1650 --also 1000
python3 -I host/scope_check.py scope-tone1100.csv --channel CH2 --expect 1650 --also 1100 --also 1000
```

`--also` only reports in these last four; the absence of a tone is judged
separately:

```sh
python3 -I host/scope_check.py scope-tone1100.csv --channel CH1 --expect 1000 --expect-absent
python3 -I host/scope_check.py scope-tone1100.csv --channel CH1 --expect 1650 --expect-absent
python3 -I host/scope_check.py scope-tone1100.csv --channel CH2 --expect 1000 --expect-absent
python3 -I host/scope_check.py scope-tone1100.csv --channel CH2 --expect 1100 --expect-absent
python3 -I host/scope_check.py scope-tone1000.csv --channel CH1 --expect 1500 --expect-absent
python3 -I host/scope_check.py scope-tone1000.csv --channel CH2 --expect 1000 --expect-absent
python3 -I host/scope_check.py --self-test
```

What the script requires: the pin switches between two levels and carries a
pulse-width modulated carrier at 8 x 44100 Hz (measured 352756.24 Hz); without that
line a capture is refused in both modes. Sampled at 1 MS/s, the 17th, 34th, 51st,
68th and 85th harmonics fold to about 3144, 6288, 9432, 12576 and 15720 Hz; the
17th is the strongest line when nothing plays. A tone is
therefore accepted only if its amplitude is also at least 0.1 of the carrier's
high to low swing. With `--expect-absent` every listed frequency must stay below
0.02 of the swing. The duty cycle printed is indicative.

The script analyses 80 Hz to 16 kHz. It averages the samples by 10 and divides
the amplitudes by the exact response of that average. A frequency within 20 Hz
of one of the five folded lines is refused. A capture must hold exactly
`--segments` segments of 0.5 s (default 2).

Exit status: 0 passed, 1 failed, 2 could not be run.

With the `USB_MIDI2_AUDIO_SERIAL` type on one Teensy 4.1 and one Mac, about 1 s was captured on both MQS pins with an oscilloscope in each of four conditions. With no playback, and with a stream of zeros, the PWM carrier was present and none of the four test tones was detected on either pin. With 1000 Hz left / 1500 Hz right, and then 1100 Hz left / 1650 Hz right, each pin carried the tone sent to its channel, and the other channel's tone was not detected on it. When the source moved from 1000 to 1100 Hz the line moved with it, so it is not the 1 kHz USB frame rate.

"Not detected" means below 0.02 of the high-low swing, about 4.5 % of full scale. Only the listed tones are judged.

`serial-noplay.out`, `serial-zeros.out` and `serial-tone1100.out` end with
`FAIL`, status 1, because the host-to-board check expects a 1000/1500 Hz tone,
while their `AUD` lines read no stream and 0/0 Hz (noplay, nothing played), 0/0
Hz (zeros, a silent stream) and 1099.6 to 1099.7 / 1650.8 Hz (tone1100).

The two one-channel captures, `runs/scope-silent.csv` and `runs/scope-tone.csv`,
have no serial log. They were a first trial; the four captures of `runs/scope2/`
are the ones to cite.

Limits:

In the two-channel captures CH1 shows short spikes that follow the edges of the CH2 signal; their path is not established. They displace the duty cycle printed by the script, not the tone lines. Voltages are as reported by sigrok, without the x10 probe factor.

- each condition was captured only once, for about 1 s;
- that CH1 is pin 12 and CH2 pin 10 rests on the wiring as declared;
- these captures say nothing about the board to host direction, about how the
  stock type compares, or about distortion, level, crosstalk or the absence of
  cuts.

## Series of captures

`host/run_scope.py` plays, reads the serial port, captures both pins and judges,
one condition after the other, into a directory that must be new or empty. It
does not flash: the board must already run the environment given by `--env`,
which the script checks on the `AUDID` line first. `PORT` is the serial port,
`N` the `ffmpeg` output index of the Teensy.

Four conditions, three times, type under test:

```sh
python3 -I host/run_scope.py --port PORT --env midi2_audio_serial_audio \
  --audio-index N --outdir runs/four-pr --plan four --repeat 3
```

The same with the stock type as control, after flashing it:

```sh
python3 -I host/run_scope.py --port PORT --env midi_audio_serial_stock \
  --audio-index N --outdir runs/four-stock --plan four --repeat 3
```

Frequency sweep, between a `noplay` and a `zeros` capture (100/150, 300/450,
1000/1500, 3000/4500, 6000/9000 and 10000/15000 Hz, left/right):

```sh
python3 -I host/run_scope.py --port PORT --env midi2_audio_serial_audio \
  --audio-index N --outdir runs/sweep-pr --plan sweep
```

`--dry-run` prints the commands without running anything;
`python3 -I host/run_scope.py --self-test` runs the logic on stand-in tools.

`RESULTS.tsv` holds, per condition, a `serial` row (stream present or not, RMS,
and the frequencies the sketch reports, which are not judged) and one row per
channel and check, with the depth per segment, the carrier and the status. The
raw output of each judgment is kept in `judge-*.out`. Exit status: 0 all passed,
1 a judgment failed, 2 the series or a judgment could not be run.

The depth threshold is the same over the whole sweep: if the output or the probe
attenuates the top of the band, the measured depth drops and the verdict follows.

Sweep with the stock type as control, after flashing it:

```sh
python3 -I host/run_scope.py --port PORT --env midi_audio_serial_stock \
  --audio-index N --outdir runs/sweep-stock --plan sweep
```

Without that control sweep, the sweep would cover the type under test only.

Expected at the top of the band: the sample and hold at 44.1 kHz attenuates by
about 0.92 at 10 kHz and 0.82 at 15 kHz, so from the 0.22 measured near 1 kHz
the depth would be about 0.19 on CH1 at 10 kHz and 0.20 on CH2 at 15 kHz (from 0.21 and 0.24 measured near 1 kHz). A depth below 0.1 at these frequencies
would need about a further factor of two, which the hold does not explain.

A series that stops is judged as far as it was captured and ends with status 2.
After Ctrl-C or SIGTERM nothing is judged;
`python3 -I host/run_scope.py --rejudge DIR` judges a directory again, into
`rejudge-*.out` and `RESULTS-rejudge.tsv`, without overwriting anything.
The `serial` row holds for every `AUD` line of the condition, at least four.
