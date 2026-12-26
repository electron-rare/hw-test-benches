#!/bin/sh
# Run the bench sketch and both real effect_flange.cpp on the host, then
# compare with reference.py. Writes binaries and captures into sim/out.
# The captures say hw=hostsim: this is not a substitute for the board.
# Last step: a run with an injected audio interrupt must be rejected.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../.." && pwd)
out="$here/out"
mkdir -p "$out"
for v in base pr; do
  c++ -std=c++17 -O1 -g -fsanitize=address,undefined -fno-sanitize-recover=all \
    -I"$here/stubs" -I"$root/Audio-$v" \
    -DBENCH_VARIANT="\"$v\"" -DBENCH_SHA="\"host-$v\"" \
    "$root/bench/src/main.cpp" "$root/Audio-$v/effect_flange.cpp" \
    "$here/host_main.cpp" -o "$out/$v"
  "$out/$v" > "$out/$v.txt"
  SIM_AUDIO_ISR=1 "$out/$v" > "$out/$v-isr.txt"
done
compare() {
  python3 -I "$here/../reference.py" --base "$1" --pr "$2" \
    --base-sha host-base --pr-sha host-pr --allow-hostsim
}
compare "$out/base.txt" "$out/pr.txt"
if compare "$out/base-isr.txt" "$out/pr-isr.txt" > "$out/isr-report.txt"; then
  echo "ERROR: captures with an injected interrupt were accepted" >&2
  exit 1
fi
echo "injected interrupt: rejected, as expected; first failures:"
grep -m 4 FAIL "$out/isr-report.txt" | cut -c1-190
