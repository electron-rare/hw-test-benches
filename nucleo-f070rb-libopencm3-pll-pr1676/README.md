# PLL shutdown bench for libopencm3 PR 1676

Result: on a NUCLEO-F070RB the PR works. A running PLL that is not the system
clock is stopped and can be reprogrammed (5 of 5 resets); with the base library
it keeps running. One case differs from the reference manual: a switch to the
PLL still waiting for the lock (see Results).

## What is tested

[PR 1676](https://github.com/libopencm3/libopencm3/pull/1676) makes
`rcc_osc_off(RCC_PLL)` clear `RCC_CR.PLLON` on STM32F0. In the base library
this case does nothing (`lib/stm32/f0/rcc.c`). This bench runs on a
NUCLEO-F070RB and is built twice, once against each library:

| Name | Commit |
|---|---|
| `base` | `a3977e14519e4cff8d1feb96445655465797908b` |
| `PR` | `8d55548153df66a0993b7402e007f757483ac5d0` |

## Cases

The function returns nothing. For each call the firmware records `RCC_CR` and
`RCC_CFGR` before it, on return and after a wait bounded to 10 ms, and times
the fall of `PLLRDY` with SysTick. The PLL runs from HSI/2, times 6 (24 MHz).

| Case | State when `rcc_osc_off(RCC_PLL)` is called |
|---|---|
| `NEVER_STARTED` | PLL untouched since reset |
| `FREE` | PLL running, not the system clock |
| `OFF_TWICE` | second call in a row, after a first one on a running PLL |
| `RECONFIG` | as `FREE`; then ask for x12, restart, switch to the PLL |
| `SYSCLK` | PLL is the system clock |
| `PENDING` | PLL selected in `SW` but still locking |

In `RECONFIG`, `SYSCLK` and `PENDING` the system clock is then measured with
TIM14 capturing the reference clock divided by 32, routed internally through
the MCO multiplexer. Between cases the firmware stops the PLL with direct
register writes, so that both variants are cleaned up alike.

## Predictions

Made before the captures were taken, from the library code and from RM0360
Rev 5 (7.2.3, 7.2.6, 7.4.1, 7.4.2), and checked by `host/analyze.py`:

- `FREE`, `OFF_TWICE`: the base leaves the PLL running, the PR stops it.
- `RECONFIG`: the multiplier can only be written while the PLL is off. The
  base is expected to stay at x6 (24 MHz), the PR to reach x12 (48 MHz).
- `SYSCLK`, `PENDING`: `PLLON` cannot be reset while the PLL is used, or is
  selected to be used, as system clock. Both libraries are expected to behave
  alike.

## Results

Run on 2026-12-26 on a NUCLEO-F070RB (`DBGMCU_IDCODE` 0x20016448), 5 resets per
library, `CLOCK=HSE_BYPASS`, `SRC_SHA=fc50269d3d927265`. The five resets agree
in every case. "on/ready" below is `PLLON`/`PLLRDY`.

| Case | Library | on/ready before | on return | after the wait | SYSCLK/ref | as predicted |
|---|---|---|---|---|---|---|
| `NEVER_STARTED` | base | 0/0 | 0/0 | 0/0 | - | 5 of 5 |
| `NEVER_STARTED` | PR | 0/0 | 0/0 | 0/0 | - | 5 of 5 |
| `FREE` | base | 1/1 | 1/1 | 1/1 (10 ms) | - | 5 of 5 |
| `FREE` | PR | 1/1 | 0/0 | 0/0 | - | 5 of 5 |
| `OFF_TWICE` | base | 1/1 | 1/1 | 1/1 (10 ms) | - | 5 of 5 |
| `OFF_TWICE` | PR | 0/0 | 0/0 | 0/0 | - | 5 of 5 |
| `RECONFIG` | base | 1/1 | 1/1 | 1/1, then stays at x6 | 3.001 to 3.002 | 5 of 5 |
| `RECONFIG` | PR | 1/1 | 0/0 | 0/0, then x12 | 6.002 to 6.003 | 5 of 5 |
| `SYSCLK` | base | 1/1 | 1/1 | 1/1 | 3.001 to 3.002 | 5 of 5 |
| `SYSCLK` | PR | 1/1 | 1/1 | 1/1 | 3.001 | 5 of 5 |
| `PENDING` | base | 1/0 | 1/0 | 1/1, switch completes | 3.001 | 5 of 5 |
| `PENDING` | PR | 1/0 | 0/0 | 0/0, no switch | - | **0 of 5** |

So the change does what it says on this board: a PLL that is running and not
used as system clock is stopped, and can then be reprogrammed. The test asks
for x12 with the base library too; x6 is what remains because the chip ignores
the `PLLMUL` write while the PLL is on.

### The aggregate ends with FAIL

`runs-20261226/AGGREGATE.txt` ends with
`FAIL: 35 observation(s) away from the prediction`. This is the `PENDING` case
with the PR: 7 observations on each of the 5 resets. The prediction followed
the manual; with the PR, the chip did not behave as the manual says in this
case.

`host/analyze.py` was extended after the captures (the `--set` aggregate, the
handling of inconclusive cases, more checks), and the exit status of
`host/capture.py` was changed to match. The firmware did not change
(`SRC_SHA`). The prediction for this case did not change: `runs-20261226/capture-pr-1.out` to `capture-pr-5.out`, printed at
capture time by the earlier version, already list the same 7 differences.

In that case the PLL is enabled and selected in `SW`, but `PLLRDY` reads 0 and
`SWS` is still HSE just before the call. With the PR the call clears `PLLON`;
10 ms later `SW` is still PLL, `SWS` is still HSE and the PLL is off. With the
base library the switch completes. RM0360 Rev 5 (7.4.1) says `PLLON` "can not
be reset if the PLL clock is used as system clock or is selected to become the
system clock". On this chip `PLLON` was protected once the PLL was the system
clock, but not while the switch was waiting for the lock. This takes a call
between `rcc_set_sysclk_source(RCC_PLL)` and the lock. It is noted here, not
held against the PR.

### Captures 2 to 6 for the base library

The first base flash failed with `Can not connect to target`
(`runs-20261226/flash-base-1.log`). The capture that followed timed out without
a complete block (`capture-base-1.out`; `base-1.log.partial` is empty). The
base runs are therefore `base-2.log` to `base-6.log`, the PR runs `pr-1.log` to
`pr-5.log`.

## How to reproduce

From the directory holding this file. Needs `arm-none-eabi-gcc` (12.3.1 was
used), `make`, `python3` and `st-flash`.

```sh
git clone https://github.com/libopencm3/libopencm3.git lcm3-base
git -C lcm3-base checkout a3977e14519e4cff8d1feb96445655465797908b
git clone https://github.com/libopencm3/libopencm3.git lcm3-pr
git -C lcm3-pr fetch origin pull/1676/head
git -C lcm3-pr checkout 8d55548153df66a0993b7402e007f757483ac5d0

make -C lcm3-base TARGETS=stm32/f0
make -C lcm3-pr TARGETS=stm32/f0
make -C bench TOOLCHAIN=/path/to/arm-toolchain/bin

python3 -I host/analyze.py --self-test
```

The binaries that produced the captures are not published. The compiler version
(12.3.1) and these sha256 were read from the local build files, which are not
published either:

```
c88cb9ec36343682440f69089577cad3715127438a8440a16b32d2c4c53efffc  pll-base.bin
f52f1b86d55c6a4fbae193518015208b1f30a6bc0b8cbf065e59c0b9ed06adc4  pll-pr.bin
```

The `flash-*.log` files record the md5 of what was flashed:
`de4172d9492fae588b128ecc148b80d6` (base) and
`93efd96cfce2e2166de6f5796656b4bd` (PR).

Each run was made as follows, five per variant, alternating `base` and `PR`:
flash, start the capture with a 40 s timeout, then reset the board 1.5 s later.

```sh
# base, run 1; for the PR: pll-pr.bin, pr, pr-1.log
st-flash --reset write bench/build/pll-base.bin 0x08000000
python3 -I host/capture.py /dev/SERIAL_PORT base base-1.log --timeout 40 &
sleep 1.5
st-flash reset
wait
```

The capture keeps what follows the last `START` line it received, so a run may
come from the reset at the end of the flash or from the following
`st-flash reset`. Each capture is a distinct session (the analyzer checks the
session identifier and the CRC).

To redo the comparison on the published captures:

```sh
python3 -I host/analyze.py --set runs-20261226/base-[2-6].log \
    --pr runs-20261226/pr-[1-5].log
```

It prints the content of `AGGREGATE.txt` and exits with 3. Exit codes: 0 all
six cases judged and as predicted, 3 a valid capture contradicts a prediction,
4 nothing contradicts one but a case is `INCONCLUSIVE`, 1 a capture is
rejected, 2 usage error. `analyze.py` gives a case as `INCONCLUSIVE` when its
starting state was not seen or its measurement is partial.

In the published logs, the local directory is replaced by `<work>` and the
serial port number by `<serial>`.

## About `rdy_fall_us`

The 13.375 us of the aggregate is the duration of the measurement itself, call
and polling included (107 ticks at 8 MHz). The same count comes out when the
PLL was never started (`NEVER_STARTED`, PR). It is not the time the PLL takes
to stop.

## What the firmware touches

Nothing is written to flash or to the option bytes by the firmware, no watchdog
is used, and the only pin configured is PA2 (USART2 TX, 115200 8N1, ST-LINK
virtual COM port).

## Limits

- One board, one chip, at room temperature. Other STM32F0 parts were not tried.
- The PLL is fed from HSI/2 only, not from HSE.
- The reference is the 8 MHz clock from the ST-LINK (HSE bypass).
- The wait is bounded to 10 ms: nothing is said about later.
- In `PENDING`, the last sample before the call is not simultaneous with the
  register write.

## How this was made

The bench was written and reviewed with AI agents, then run on a physical
NUCLEO-F070RB.

## Licence

MIT, see `LICENSE` at the root of this repository. libopencm3 is not included:
clone it at the two commits given above.
