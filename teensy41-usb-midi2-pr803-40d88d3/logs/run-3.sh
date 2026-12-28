#!/bin/bash
# 40d88d3: reset on the unmodified core, then both APIs + 10 switches on four types
cd "$(dirname "$0")/.." || exit 2
flash() { # dir env
  X=$1/.pio/build/$2/firmware.hex; h=$(shasum -a 256 $X) || exit 1
  BENCH_UPLOAD_ENV=$2 pio run -d $1 -e $2 -t upload > logs/upload-$1-$2.log 2>&1 || { echo "$1 $2 upload FAILED"; exit 1; }
  [ "$h" = "$(shasum -a 256 $X)" ] || { echo "$1 $2 image changed"; exit 1; }; echo "$h"; sleep 10; }
flash reset midi2; mkdir -p reports/reset
for i in 1 2 3; do
  python3 -I host/usb_report.py --variant midi2 --hex $X --test reenum --outdir reports/reset > reports/reset/run-$i.out 2>&1; echo "reset $i exit=$?"
  grep -E '^(RESULT|FAIL|ERROR|re-enum)' reports/reset/run-$i.out | sed 's/^/    /'
done
for v in midi2_serial midi2_audio_serial midi2_x4 midi2_x16; do
  flash both $v; mkdir -p reports/both-$v
  for i in 1 2 3; do
    f=reports/both-$v/run-$i.out
    python3 -I host/usb_report.py --variant $v --hex $X --traffic --test flexdata --outdir reports/both-$v > $f 2>&1; r=$?
    echo "$v $i exit=$r midi1_words=$(grep -cE '643c9009|003c8008' $f) $(grep -oE '"(midi1_[a-z_0-9]+|vel_ok|vel_bad|dropped)": [0-9]+' $f | tr '\n' ' ')$(grep -oE 'read from the board: [0-9]+' $f)"
    grep -E '^(RESULT|FAIL|ERROR)' $f | grep -vE 'RESULT .*: observed' | sed 's/^/    /'
  done
  python3 -I host/transitions.py --variant $v --hex $X --count 10 --outdir reports/both-transitions-$v > logs/both-transitions-$v.log 2>&1; echo "$v transitions exit=$? $(grep '^{' logs/both-transitions-$v.log | tail -1)"
done
echo RUN-3-DONE
