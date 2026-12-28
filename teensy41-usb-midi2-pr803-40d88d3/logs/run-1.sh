#!/bin/bash
# bench (traffic, flexdata, 10 switches), then race (10)
cd "$(dirname "$0")/.." || exit 2
flash() { X=$1/.pio/build/midi2/firmware.hex; h=$(shasum -a 256 $X)
  BENCH_UPLOAD_ENV=midi2 pio run -d $1 -e midi2 -t upload > logs/upload-$1.log 2>&1 || { echo "$1 upload FAILED"; exit 1; }
  [ "$h" = "$(shasum -a 256 $X)" ] || { echo "$1 image changed"; exit 1; }; echo "$h"; sleep 10; }
flash bench
python3 -I host/usb_report.py --variant midi2 --hex $X --traffic --test flexdata --outdir reports > reports/run-midi2-traffic.out 2>&1; echo "traffic exit=$?"
grep -E '^(RESULT|FAIL|verdict|ERROR)|wTotalLength on' reports/run-midi2-traffic.out
python3 -I host/transitions.py --variant midi2 --hex $X --count 10 --outdir reports/transitions-midi2; echo "transitions exit=$?"
flash race
python3 -I host/transitions.py --race --hex $X --count 10 --outdir reports/race; echo "race exit=$?"
echo RUN-1-DONE
