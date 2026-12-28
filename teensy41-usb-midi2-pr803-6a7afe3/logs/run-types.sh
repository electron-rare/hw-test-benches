#!/bin/bash
# Ordinary sketch, four other USB types: flash, traffic + flexdata, 10 switches.
cd "$(dirname "$0")/.." || exit 2
H=host
for v in midi2_serial midi2_audio_serial midi2_x4 midi2_x16; do
  X=bench/.pio/build/$v/firmware.hex; before=$(shasum -a 256 $X)
  BENCH_UPLOAD_ENV=$v pio run -d bench -e $v -t upload > logs/upload-$v.log 2>&1 || { echo "$v upload FAILED"; exit 1; }
  [ "$before" = "$(shasum -a 256 $X)" ] || { echo "$v image changed"; exit 1; }
  sleep 10
  python3 -I $H/usb_report.py --variant $v --hex $X --traffic --test flexdata --outdir reports/types > logs/traffic-$v.out 2>&1; r=$?
  cp logs/traffic-$v.out reports/types/run-$v-traffic.out
  python3 -I $H/transitions.py --variant $v --hex $X --count 10 --outdir reports/transitions-$v > logs/transitions-$v.log 2>&1; t=$?
  echo "$v traffic_exit=$r transitions_exit=$t $(grep '^{' logs/transitions-$v.log | tail -1)"
done
echo ALL-DONE
