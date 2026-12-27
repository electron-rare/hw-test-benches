#!/bin/sh
# Two more complete passes of the upstream hw_check.sh on the STM32F3DISCOVERY.
# Usage: sh f303_passes.sh RUN2      (RUN2: a run directory with a "before" snapshot)
# Stops at the first step that fails. Run from bench/, in a terminal, board left plugged in.
set -eu
run=$1
pass() {
	caffeinate -is python3 -I campaign.py hwcheck --board f303 --run "$1" --owner-confirmed-reprogrammable
	python3 -I campaign.py snapshot --board f303 --run "$1" --label after
	python3 -I campaign.py verify --board f303 --run "$1"
	echo "=== pass done: $1"
}
pass "$run"
out=$(python3 -I campaign.py identify --board f303)
printf '%s\n' "$out" | sed -E 's/[0-9A-F]{24}/<serial>/g'
run3=$(printf '%s\n' "$out" | sed -n 's#^run directory: .*/bench/\(runs/[^ ]*\)$#\1#p')
[ -n "$run3" ] || { echo "no run directory in the output of identify"; exit 2; }
python3 -I campaign.py snapshot --board f303 --run "$run3" --label before
pass "$run3"
echo "=== both passes done"
