#!/bin/bash
# both APIs read together: known-bad control on 6a7afe3, then 40d88d3
cd "$(dirname "$0")/.." || exit 2
until grep -q RUN-1-DONE logs/run-1.log; do pgrep -f logs/run-1.sh >/dev/null || { echo "run-1 died"; exit 1; }; sleep 3; done
flash() { X=$1/.pio/build/midi2/firmware.hex; h=$(shasum -a 256 $X)
  BENCH_UPLOAD_ENV=midi2 pio run -d $1 -e midi2 -t upload > logs/upload-$2.log 2>&1 || { echo "$2 upload FAILED"; exit 1; }
  [ "$h" = "$(shasum -a 256 $X)" ] || { echo "$2 image changed"; exit 1; }; echo "$h"; sleep 10; }
rep() { # host dir, name, number
  python3 -I $1/usb_report.py --variant midi2 --hex $X --traffic --test flexdata --outdir reports/$2 > logs/$2-$3.out 2>&1; r=$?
  cp logs/$2-$3.out reports/$2/run-$3.out
  echo "$2 $3 exit=$r midi1_words=$(grep -cE '643c9009|003c8008' reports/$2/run-$3.out) $(grep -oE '"(midi1_[a-z_0-9]+|vel_ok|dropped)": [0-9]+' reports/$2/run-$3.out | tr '\n' ' ')"
  grep -E '^(RESULT|FAIL|ERROR)' reports/$2/run-$3.out | sed 's/^/    /'; }
flash control-6a7afe3/both control
for i in 1 2 3; do rep control-6a7afe3/host both-control-6a7afe3 $i; done
flash both both
for i in 1 2 3 4 5; do rep host both-40d88d3 $i; done
python3 -I host/transitions.py --variant midi2 --hex $X --count 5 --outdir reports/both-transitions; echo "transitions exit=$?"
echo RUN-2-DONE
