# st-util on a NUCLEO-F070RB · PR #1540

With the probe behind `st-server`, all six SIGINT runs on
[29846b8](https://github.com/stlink-org/stlink/pull/1539) were still waiting
for stdin after three seconds. Sending one byte let `st-util` exit.
On [de22c6b](https://github.com/stlink-org/stlink/pull/1540), it exited
without input in all 24 semihosting runs.

[46 cycles (CSV)](cycles.csv) · [Seven run summaries](SUMMARY.txt) ·
[SYS_READ](../../repro_sys_read.py) · [SYS_READC](../../repro_semihost_stdin.py) ·
[detach and SIGINT](../../repro_sigint.py)

## What was measured

27 December 2026, macOS arm64, NUCLEO-F070RB with the on-board ST-LINK/V2-1
(V2J49S36), chip ID `0x448`. Both tools ran on the same Mac. In local mode
`st-util` opened the probe. In remote mode it connected to `st-server` on
the loopback interface.

The figures count exits without input. Each cell covers three attempts.

| st-util | Signal | SYS_READ local | SYS_READ remote | SYS_READC local | SYS_READC remote |
|---|---|---:|---:|---:|---:|
| `29846b8` | SIGINT | 3/3 | 0/3 | 3/3 | 0/3 |
| `de22c6b` | SIGINT | 3/3 | 3/3 | 3/3 | 3/3 |
| `de22c6b` | SIGTERM | 3/3 | 3/3 | 3/3 | 3/3 |

The scripts keep the write end of an empty pipe open. They send the signal
to `st-util` one second after the semihosting call appears in its log.
If the process still waits three seconds later, they write a single `A`.
`EXITED_AFTER_INPUT` includes that wait in `signal_to_exit_s`.
On `de22c6b` the observed times were 0.12–0.18 s locally and 0.12–0.30 s
remotely. These runs exercise a signal during a blocking read. They do
not exercise `O_NONBLOCK` or the instant before the read.

Ten additional `detach-early` cycles on `de22c6b` checked probe availability.
GDB reported `Remote doesn't know how to detach` and returned 1 each time.
The script sent SIGINT to `st-util` immediately after GDB returned.
`st-info --probe` found the probe and target after all 46 cycles.

The CSV records the result and exit status of `st-util`. SIGINT gives 1,
SIGTERM gives 0. The `probe` column records the separate probe check.
`cycle` starts at 01 for each run in `SUMMARY.txt`. The ten detach rows
have no timing measurement. The summaries retain the original result
lines, grouped by revision, operation, signal and run directory.

## Reproducing the runs

Use a dedicated test board. GDB resets and halts the core. The two
semihosting scripts write three Thumb instructions to SRAM at `0x20002000`
and change registers. For `SYS_READ`, R1 points to a block at `0x20002010`
with fd 0, buffer `0x20002020` and length 1. No flash programming is involved.

Build each revision of [stlink](https://github.com/stlink-org/stlink)
with Git metadata, CMake and libusb. Use a separate source directory for
each revision. These are the commits in the
[fork](https://github.com/electron-rare/stlink/tree/fix/st-util-semihosting-stdin-signal-v2).

| Directory | Commit | Recorded st-util version |
|---|---|---|
| `pr1` | `29846b8fcdff3c01425af7b9e7fbff5a698a8d71` | `v1.9.0-95-g29846b8` |
| `pr2` | `de22c6b44a8793405b0076686c29996b3f914890` | `v1.9.0-97-gde22c6b` |

Run from the [bench directory](../../). Set `PR1` and `PR2` to the two
absolute source paths. The scripts use Python 3 and the standard library.
They look for `arm-none-eabi-gdb` under
`~/.platformio/packages/toolchain-gccarmnoneeabi/bin/`. Adjust the `GDB`
constant in a local copy if needed. Keep ports 4242 and 4500 free.
Run one test at a time with only the target probe attached.

```sh
set -eu
: "${PR1:?Set PR1 to the 29846b8 checkout}"
: "${PR2:?Set PR2 to the de22c6b checkout}"
out=$(mktemp -d)
echo "$out"
for src in "$PR1" "$PR2"
do
    cmake -S "$src" -B "$src/build" -DCMAKE_BUILD_TYPE=Debug
    cmake --build "$src/build" --parallel 4
done

for script in repro_semihost_stdin.py repro_sys_read.py
do
    python3 -I "$script" --log-dir "$out/pr1-$script" \
        --stlink-bin "$PR1/build/bin" --chips-dir "$PR1/config/chips" \
        --modes local,remote --signal INT --repeat 3 \
        --expect-remote EXITED_AFTER_INPUT
done

for script in repro_semihost_stdin.py repro_sys_read.py
do
    for sig in INT TERM
    do
        python3 -I "$script" --log-dir "$out/pr2-$script-$sig" \
            --stlink-bin "$PR2/build/bin" --chips-dir "$PR2/config/chips" \
            --modes local,remote --signal "$sig" --repeat 3
    done
done
python3 -I repro_sigint.py --log-dir "$out/detach" \
    --stlink-bin "$PR2/build/bin" --chips-dir "$PR2/config/chips" \
    --variants detach-early --signal INT --repeat 10
```
