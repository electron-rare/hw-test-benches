#!/bin/bash
# In the guest: N sessions that only open the probe and connect to the target (init, shutdown),
# alternating the unmodified driver and the diagnostic build. Nothing is programmed.
# usage: guest-test.sh ROUNDS  -> one line per session, logs in ~/kp/logs
cd ~/kp && mkdir -p logs
lsusb 2>/dev/null | grep -i 04b4 || grep -l 04b4 /sys/bus/usb/devices/*/idVendor
for d in /sys/bus/usb/devices/*; do [ "$(cat $d/idVendor 2>/dev/null)" = 04b4 ] && echo "interfaces: $(ls -d $d/*:* 2>/dev/null | wc -l), bcdDevice $(cat $d/bcdDevice)"; done
for round in $(seq 1 "$1"); do for b in master diag; do for mode in noacq acq; do for i in 1 2 3; do
  extra=(); [ $mode = acq ] && extra=(-c "kitprog init_acquire_psoc")
  f=logs/r$round-$b-$mode-$i.log
  sudo timeout 40 build-$b-util/src/openocd -d3 -s master-util/tcl -f interface/kitprog.cfg "${extra[@]}" -f target/infineon/psoc5lp.cfg \
    -c "gdb port disabled; tcl port disabled; telnet port disabled" -c init -c shutdown > $f 2>&1; rc=$?
  echo "round$round $b $mode $i rc=$rc fw=$(grep -o -m1 -E 'KitProg v[0-9.]+' $f) dpidr=$(grep -c 'DPIDR 0x2ba01477' $f) where=$(grep -o -E '[a-z_]+\(\): Zero bytes transferred' $f | head -1 | cut -d'(' -f1) err=$(grep -m1 -o -E 'Error: [^/]{0,60}' $f)"
  sleep 3
done; done; done; done
