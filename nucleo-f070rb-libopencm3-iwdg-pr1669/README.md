# IWDG period bench for libopencm3 PR 1669

## What is tested

[PR 1669](https://github.com/libopencm3/libopencm3/pull/1669) makes
`iwdg_set_period_ms()` use the nominal LSI frequency of the device family
(40 kHz on STM32F0 and F1) instead of assuming 32 kHz. This bench runs on a
NUCLEO-F070RB and is built twice, once against each library:

| Name | Commit |
|---|---|
| `base` | `a3977e14519e4cff8d1feb96445655465797908b` |
| `PR` | `9c0c87ba93829c33fd7462a94fc2f977befbe885` |

## How it measures

No instrument is needed.

- SysTick counts an 8 MHz reference while the watchdog runs. The count is kept
  in a `.noinit` RAM section, which survives the watchdog reset. The next boot
  checks `RCC_CSR.IWDGRSTF` and stores the result.
- The LSI is measured with TIM14 input capture, its input routed to MCO = LSI,
  over 40000 LSI periods before and after the sequence, against the same
  reference.
- Requested periods: 100, 409, 410, 500, 512, 513, 1000 and 2000 ms, each in
  two modes:
  - `REFRESHED`: wait for `IWDG_SR` to clear, refresh, then time. This is the
    delay of the programmed PR/RLR. These runs are validated.
  - `LIBRARY`: time from the return of `iwdg_set_period_ms()` with no added
    refresh. These runs are exploratory and validate nothing.

Nothing is written to flash or to the option bytes by the firmware. It refuses
to run with the hardware watchdog option.

## How to reproduce

From the directory holding this file. Needs `arm-none-eabi-gcc`, `make`,
`python3` and `st-flash`.

```sh
git clone https://github.com/libopencm3/libopencm3.git lcm3-base
git -C lcm3-base checkout a3977e14519e4cff8d1feb96445655465797908b
git clone https://github.com/libopencm3/libopencm3.git lcm3-pr
git -C lcm3-pr fetch origin pull/1669/head
git -C lcm3-pr checkout 9c0c87ba93829c33fd7462a94fc2f977befbe885

make -C lcm3-base TARGETS=stm32/f0
make -C lcm3-pr TARGETS=stm32/f0
make -C bench TOOLCHAIN=/path/to/arm-toolchain/bin

python3 -I host/analyze.py --self-test
```

For each of `base` and `pr`, start the capture first, then flash from a second
shell:

```sh
python3 -I host/capture.py /dev/SERIAL_PORT base base.log
st-flash --reset write bench/build/iwdg-base.bin 0x08000000
```

A sequence takes about 15 s of watchdog time. Wait for the capture to finish
before flashing again (or connect under reset). Then:

```sh
python3 -I host/analyze.py base.log pr.log
```

## Measured and predicted

- Measured: the delay from the start of timing to the watchdog reset, the LSI
  frequency, and the PR/RLR values read back from the chip.
- Predicted: `4 * 2^PR * (RLR + 1) / f_LSI`, from the values read back and the
  measured LSI.
- `meas/pred` tells whether the chip did what its registers say. `meas/req`
  compares with the requested period and depends on the LSI of this very chip.

## Limits

- One board, at room temperature: it does not prove the nominal LSI value of
  the STM32F0 family.
- The reference is the 8 MHz clock from the ST-LINK (HSE bypass) when present,
  else the internal HSI, whose error then carries over to absolute times. The
  `CLOCK=` line of each capture says which one was used. It cancels in
  `meas/pred`.

## Results

Run on 2026-12-26 on a NUCLEO-F070RB, `CLOCK=HSE_BYPASS` for both builds.
Captures: `base.log`, `pr.log`. Full output of the analyzer: `COMPARISON.txt`.

LSI of this chip, measured: 40.37 kHz (40367 to 40373 Hz over the two runs).

Timeout measured after the reload was confirmed (`REFRESHED` mode):

| requested (ms) | base PR/RLR | base measured (ms) | PR 1669 PR/RLR | PR 1669 measured (ms) |
|---|---|---|---|---|
| 100 | 0/799 | 79.3 | 0/999 | 99.1 |
| 409 | 0/3271 | 324.2 | 0/4089 | 405.3 |
| 410 | 0/3279 | 325.0 | 1/2049 | 406.2 |
| 500 | 0/3999 | 396.4 | 1/2499 | 495.3 |
| 512 | 0/4095 | 405.9 | 1/2559 | 507.2 |
| 513 | 1/2051 | 406.6 | 1/2564 | 508.2 |
| 1000 | 1/3999 | 792.6 | 2/2499 | 990.5 |
| 2000 | 2/3999 | 1585.1 | 3/2499 | 1980.9 |

Measured over requested is 0.793 with the base library and 0.990 to 0.991
with the PR. Every measured value is within 0.06 % of the prediction from the
registers read back and the measured LSI. One measurement per period; the
ambient temperature was not measured.

Timed from the return of `iwdg_set_period_ms()` (`LIBRARY` mode, exploratory),
the values agree within 0.03 ms: on this board, starting from reset, the first
timeout follows the programmed settings. The base library at 512 ms cannot
tell (the programmed reload equals the reset value).

## How this was made

The bench was written and reviewed with AI agents, then run on a physical
NUCLEO-F070RB.

## Licence

MIT, see `LICENSE` at the root of this repository. libopencm3 is not included:
clone it at the two commits given above.

