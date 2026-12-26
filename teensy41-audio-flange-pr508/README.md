# AudioEffectFlange test bench, Teensy 4.1

Before/after run of [PaulStoffregen/Audio pull request 508](https://github.com/PaulStoffregen/Audio/pull/508)
(`effect_flange.cpp`) on a Teensy 4.1, without audio hardware.

| variant | commit |
|---|---|
| base | `3039be2773e86daf1f381a1e8bdc1e6a55ed11f1` |
| PR head | `c77a5f8e53fe45b6922595d3ce331d1f8299baa6` |

## Contents

| path | content |
|---|---|
| `bench/` | PlatformIO project (`base` and `pr` environments) and host scripts |
| `bench/host/reference.py` | reference models and strict comparator |
| `bench/host/capture.py` | serial capture |
| `bench/host/fixed_echo.py` | fixed-echo check that uses no model |
| `bench/host/sim/` | the sketch and both versions of the effect, run on a computer |
| `capture_base.txt`, `capture_pr.txt` | output of the board |
| `COMPARISON.txt` | output of `reference.py` on those two captures |

## How it works

- The sketch calls `update()` by hand on a noise source, the flanger and a
  capture sink, one block of 128 samples at a time.
- `AudioMemory()` starts a timer that runs the audio graph when no object has
  claimed the update. The sketch calls `update_setup()` before
  `AudioMemory(8)`, so no timer is created, then `update_stop()`, which
  disables the audio software interrupt. USB stays enabled. Each case reports
  how many times the source ran (`updates=`), and the header reports the state
  of the interrupt (`audio_irq=0`).
- The delay line sits inside one larger array, with 1024 samples or more of a
  sentinel value (+28672 or -28672) on each side. A read outside the delay
  line stays inside the array and returns the sentinel. The sketch checks that
  nothing outside the delay line was written (`canary_ok=`).
- The input is pseudo-random noise in [-8192, 8191], restarted for each case.
  An output sample outside that range means a sentinel was read.
- The effect uses half of the length passed to `begin()` as its delay line.

### Serial protocol

The host sends `RUN` followed by a newline. The board answers:

```
BENCH flange 2 variant=.. sha=.. hw=.. block=.. fs=.. audio_irq=.. sinsum=..
CASE name=.. api=.. dlen=.. offset=.. depth=.. rate=.. blocks=.. canary=.. begin=.. voices=..
D <16 samples>
ENDCASE name=.. samples=.. updates=.. canary_ok=.. lost=..
END cases=18 tx_dropped=0
```

`sinsum` is a hash of `arm_sin_q15` over all non-negative inputs, compared
with the same function in `reference.py`. `voices=-1` means `voices()` was not
called. For `api=voices`, the sketch calls
`begin(line, length, FLANGE_DELAY_PASSTHRU, 0, 0)` and then `voices()`.

## Reproducing

Versions used: PlatformIO Core 6.1.19, platform `teensy@6.0.0`,
`framework-arduinoteensy` 1.162.0, `toolchain-gccarmnoneeabi-teensy` 1.150201.0,
macOS. From the root of this repository:

```sh
git clone https://github.com/PaulStoffregen/Audio.git Audio-base
git -C Audio-base checkout 3039be2773e86daf1f381a1e8bdc1e6a55ed11f1
git clone https://github.com/PaulStoffregen/Audio.git Audio-pr
git -C Audio-pr fetch origin pull/508/head
git -C Audio-pr checkout c77a5f8e53fe45b6922595d3ce331d1f8299baa6

pio run -d bench -e base -e pr
```

Uploading replaces whatever firmware is on the board. The port name can change
after an upload.

```sh
pio run -d bench -e base -t upload
python3 -I bench/host/capture.py /dev/cu.usbmodemXXXX new_base.txt
pio run -d bench -e pr -t upload
python3 -I bench/host/capture.py /dev/cu.usbmodemXXXX new_pr.txt

python3 -I bench/host/reference.py --base new_base.txt --pr new_pr.txt
python3 -I bench/host/fixed_echo.py new_pr.txt doc_short_voices 127 doc_long_voices 767
```

Without a board:

```sh
python3 -I bench/host/reference.py --self-test
python3 -I bench/host/fixed_echo.py --self-test
sh bench/host/sim/run.sh
```

## Cases

`example*` uses the settings of `examples/Effects/Flange` (there at 0.5 Hz).
`doc_short*` and `doc_long*` use the two settings suggested in the help text of
`gui/index.html`; their offset is larger than the delay line, so it is limited
to 127 and 767 samples, and `begin()` or `voices()` returns false.

| case | call | length | offset | depth | Hz | blocks | sentinel |
|---|---|---|---|---|---|---|---|
| `passthru` | begin | 512 | 0 | 0 | 0 | 32 | +28672 |
| `passthru_depth` | voices | 512 | 0 | 100 | 17 | 32 | +28672 |
| `static` | begin | 512 | 100 | 50 | 0 | 32 | +28672 |
| `depth0` | begin | 512 | 100 | 0 | 17 | 32 | +28672 |
| `inbounds` | voices | 512 | 128 | 60 | 17 | 32 | +28672 |
| `oob_begin` | begin | 512 | 200 | 100 | 17 | 32 | +28672 |
| `oob_begin_neg` | begin | 512 | 200 | 100 | 17 | 32 | -28672 |
| `oob_voices` | voices | 512 | 200 | 100 | 17 | 32 | +28672 |
| `oob_voices_neg` | voices | 512 | 200 | 100 | 17 | 32 | -28672 |
| `negdepth` | voices | 512 | 20 | -50 | 17 | 32 | +28672 |
| `example_begin` | begin | 768 | 192 | 192 | 17 | 32 | +28672 |
| `example_voices` | voices | 768 | 192 | 192 | 17 | 32 | +28672 |
| `example05_begin` | begin | 768 | 192 | 192 | 0.5 | 192 | +28672 |
| `example05_voices` | voices | 768 | 192 | 192 | 0.5 | 192 | +28672 |
| `doc_short_begin` | begin | 256 | 128 | 64 | 3 | 32 | +28672 |
| `doc_short_voices` | voices | 256 | 128 | 64 | 3 | 32 | +28672 |
| `doc_long_begin` | begin | 1536 | 1152 | 192 | 0.0625 | 64 | +28672 |
| `doc_long_voices` | voices | 1536 | 1152 | 192 | 0.0625 | 64 | +28672 |

## Results on the Teensy 4.1

From `capture_base.txt` and `capture_pr.txt`, not from the simulation.

- "Measured" columns are read from the captures alone.
- "Measured vs. model" is the RMS gap between the captured output and a
  floating-point fractional delay computed by `reference.py`. "n/a": less than
  1 % of the requested delays fit in the delay line.
- "Return" is the value returned by `voices()` for voices cases, by `begin()`
  for begin cases.
- Each capture matches, sample for sample, the model of its own version. The
  counts of out-of-bounds reads and wrapped taps in `COMPARISON.txt` (columns
  `model:oob` and `model:wrapped`) come from the model, not from the board.

| case | return base / PR | samples differing base/PR (measured) | \|out\| > 8192 base / PR (measured) | RMS to ideal delay base / PR, LSB (measured vs. model) |
|---|---|---|---|---|
| `passthru` | true / true | 0 of 4096 | 0 / 0 | 0.0 / 0.0 |
| `passthru_depth` | true / false | 0 of 4096 | 0 / 0 | 0.0 / 0.0 |
| `static` | true / true | 0 of 4096 | 0 / 0 | 0.3 / 0.3 |
| `depth0` | true / true | 3989 of 4096 | 0 / 0 | 1866.8 / 0.3 |
| `inbounds` | true / true | 3945 of 4096 | 0 / 0 | 1866.1 / 19.2 |
| `oob_begin` | true / true | 3848 of 4096 | 82 / 0 | 1615.2 / 29.8 |
| `oob_begin_neg` | true / true | 3848 of 4096 | 73 / 0 | 1615.2 / 29.8 |
| `oob_voices` | true / false | 3867 of 4096 | 82 / 0 | 1615.2 / 2587.2 |
| `oob_voices_neg` | true / false | 3867 of 4096 | 73 / 0 | 1615.2 / 2587.2 |
| `negdepth` | true / false | 4079 of 4096 | 0 / 0 | 1627.2 / 2692.7 |
| `example_begin` | true / true | 3766 of 4096 | 0 / 0 | 1782.5 / 57.6 |
| `example_voices` | true / false | 3765 of 4096 | 0 / 0 | 1782.5 / 1651.4 |
| `example05_begin` | true / true | 24378 of 24576 | 0 / 0 | 2165.2 / 95.2 |
| `example05_voices` | true / false | 24344 of 24576 | 0 / 0 | 2165.2 / 1824.6 |
| `doc_short_begin` | false / false | 4094 of 4096 | 593 / 0 | n/a / n/a |
| `doc_short_voices` | false / false | 4059 of 4096 | 593 / 0 | n/a / n/a |
| `doc_long_begin` | false / false | 8170 of 8192 | 21 / 0 | n/a / n/a |
| `doc_long_voices` | false / false | 7586 of 8192 | 21 / 0 | n/a / n/a |

The large RMS values of the PR for `oob_voices*`, `negdepth` and the
`example*_voices` cases include the effect of `voices()` reducing `depth`: the
ideal delay uses the requested depth.

With the two `gui/index.html` settings, `voices()` of the PR reduces `depth`
to 0. On `capture_pr.txt`, `fixed_echo.py` finds 0 differing samples against a
fixed echo at 127 samples (3969 compared) and at 767 samples (3329 compared).

## Limits

- The input is white noise. The figures compare two implementations; they say
  nothing about audibility.
- The count of output samples beyond 8192 is a lower bound on the
  out-of-bounds reads: a read of a sentinel does not always give such a sample.
- The example sketch calls `begin(settings)`, then `voices(PASSTHRU)`, then
  `voices(settings)` on a button press. That sequence was not run as is.
- One board, one run of each version, host on macOS.
- `update()` is called from the sketch, not from the audio interrupt, and no
  audio input or output is used.
- If the host stops reading, the sketch waits up to 10 s per line.

## How this was made

The bench was written and reviewed with AI agents, then run on a physical
Teensy 4.1.

## Licence

MIT, see `LICENSE` at the root of this repository.
`bench/host/sim/stubs/arm_math.h` is adapted from CMSIS-DSP and stays under
Apache-2.0 (see its header and `LICENSE-APACHE`). The `base` model in
`bench/host/reference.py` follows `effect_flange.cpp` of PaulStoffregen/Audio,
whose MIT notice is reproduced in the header of `reference.py`.
