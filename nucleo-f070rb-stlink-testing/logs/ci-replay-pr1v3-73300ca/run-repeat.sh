#!/bin/bash
# Builds the tree at /w/src (Debug, gcc-13) and runs the gdb-server test REPEAT times, one ctest call
# each, to count how often it fails. Prints the failure lines of the first failing run.
set -uo pipefail
export DEBIAN_FRONTEND=noninteractive
mkdir -p /w/out
apt-get update -qq > /w/out/apt.log 2>&1 || { echo "APT_UPDATE_FAILED"; exit 2; }
apt-get install -y -qq --no-install-recommends make cmake pkg-config libusb-1.0-0-dev libgtk-4-dev libc6-dev gcc-13 \
  >> /w/out/apt.log 2>&1 || { echo "APT_INSTALL_FAILED"; tail -5 /w/out/apt.log; exit 2; }
export CC=gcc-13; mkdir /b && cd /b
cmake /w/src -G "Unix Makefiles" -DCMAKE_BUILD_TYPE=Debug > /w/out/configure.log 2>&1 || { echo "CONFIGURE_FAILED"; exit 2; }
cmake --build . --parallel 4 > /w/out/build.log 2>&1 || { echo "BUILD_FAILED"; exit 2; }
grep SigIgn /proc/self/status | sed 's/^/SHELL /'
pass=0; fail=0
for i in $(seq 1 "$REPEAT"); do
  if ctest --force-new-ctest-process -R gdb-server --output-on-failure > /w/out/run-$i.log 2>&1; then pass=$((pass+1)); rm /w/out/run-$i.log
  else fail=$((fail+1)); [ $fail -eq 1 ] && grep -E "FAILED|Failed|tests failed" /w/out/run-$i.log | head -8 | sed 's/^/FIRST_FAILURE /'; fi
done
grep -c "gdb-server" /w/out/configure.log /dev/null | head -1 > /dev/null
echo "REPEAT_RESULT runs=$REPEAT pass=$pass fail=$fail"
