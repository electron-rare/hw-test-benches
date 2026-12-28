#!/bin/sh
# One pass of the maintainer's hw_check.sh with stlink "testing", then: does the
# firmware run again without a reset? The core is read with OpenOCD (halt
# without reset, then resume) before the pass, and twice right after it, before
# anything else touches the board.
#
# Usage: sh board_pass.sh g031|f303 --write     ERASES AND REWRITES THE FLASH
# Without --write: prints this and stops, no board is accessed.
# Exactly one ST-LINK must be plugged in (campaign.py refuses otherwise).
# stlink-rc1/ and build-rc1/ of the layout of campaign.py are links to the
# "testing" clone and build here.
# Exit: 0 pass complete, flash and option bytes unchanged, firmware running
# after it; 3 the same but the firmware was not seen running; 1 a step failed;
# 2 refused before any write.
set -u
LC_ALL=C; export LC_ALL
here=$(cd "$(dirname "$0")" && pwd); cd "$here" || exit 2
board=${1:-}
[ "${2:-}" = --write ] || { sed -n '2,16p' "$0"; exit 2; }
case $board in
g031) cfg=target/stm32g0x.cfg; extra=--owner-accepts-option-byte-change chip=0x466 ;;
f303) cfg=target/stm32f3x.cfg; extra= chip=0x422 ;;
*) echo "unknown board"; exit 2 ;;
esac
version=$(STLINK_CHIPS_DIR=../stlink-testing/config/chips ../build-testing/bin/st-flash --version)
[ "$version" = v1.9.1-rc1-4-g72b852f2 ] || { echo "REFUSED: st-flash is $version"; exit 2; }
c() { python3 -I campaign.py "$@"; }
hide() { sed -E 's/[0-9A-Fa-f]{24}/<serial>/g'; }

out=$(c identify --board "$board") || { printf '%s\n' "$out" | hide; echo "REFUSED: identify"; exit 2; }
printf '%s\n' "$out" | hide
run=$(printf '%s\n' "$out" | sed -n 's#^run directory: .*/bench/\(runs/[^ ]*\)$#\1#p')
[ -n "$run" ] && [ -d "$run" ] || { echo "REFUSED: no run directory"; exit 2; }
echo "$version" > "$run/ST-FLASH-VERSION.txt"

# core NAME: prints and records mode, PC, MSP; returns 1 if they are not read
core() {
	openocd -f interface/stlink.cfg -f "$cfg" -c init -c "mdw 0xe000edf0" -c halt \
		-c "reg pc" -c "reg msp" -c "reg xPSR" -c resume -c shutdown > "$run/$1.raw" 2>&1
	code=$?
	hide < "$run/$1.raw" | sed "s#$HOME#<home>#g" > "$run/$1.log" && rm -f "$run/$1.raw"
	mode=$(sed -n 's/.*current mode: \(.*[^ ]\) *$/\1/p' "$run/$1.log" | head -1)
	pc=$(sed -n 's/^pc (\/32): //p' "$run/$1.log" | head -1)
	msp=$(sed -n 's/^msp (\/32): //p' "$run/$1.log" | head -1)
	dhcsr=$(sed -n 's/^0xe000edf0: \([0-9a-f]*\).*/\1/p' "$run/$1.log" | head -1)
	# runs: Thread mode, PC in the flash, MSP in the RAM, not halted when OpenOCD came
	state=bad
	case "$mode:$pc:$msp" in
	Thread:0x080*:0x2000*) [ -n "$dhcsr" ] && [ $(((0x$dhcsr >> 17) & 1)) = 0 ] && state=runs ;;
	esac
	printf '%s\tcode=%s\tstate=%s\tmode=%s\tpc=%s\tmsp=%s\tDHCSR_before_halt=%s\n' "$1" "$code" "$state" "$mode" "$pc" "$msp" "$dhcsr" | tee -a "$run/CORE.tsv"
	[ "$code" = 0 ] && [ -n "$mode" ] && [ -n "$msp" ]
}

rescue() {
	echo "saved flash: $run/before/flash.bin. If VERDICT.txt says the flash differs and the option bytes do not:"
	echo "  python3 -I campaign.py restore --board $board --run $run --file $run/before/flash.bin --confirm-chipid $chip"
}

core core-before || { echo "REFUSED: core not read"; exit 2; }
[ "$state" = runs ] || { echo "REFUSED: the firmware does not run before the pass"; exit 2; }
c snapshot --board "$board" --run "$run" --label before || { echo "REFUSED: snapshot"; exit 2; }
# shellcheck disable=SC2086
caffeinate -is python3 -I campaign.py hwcheck --board "$board" --run "$run" \
	--owner-confirmed-reprogrammable --no-tty-ok $extra
hw=$?
[ -d "$run/hwcheck" ] || { echo "REFUSED: hwcheck, nothing written"; exit 2; }
ok=1
core core-after-1 || ok=0; m1=$state
sleep 1
core core-after-2 || ok=0; m2=$state
c snapshot --board "$board" --run "$run" --label after || { echo "FAILED: snapshot after"; rescue; exit 1; }
c verify --board "$board" --run "$run"; v=$?
echo "hw_check=$hw verify=$v core after: $m1 / $m2   run: $run"
[ "$hw" = 0 ] && [ "$v" = 0 ] && [ "$ok" = 1 ] || { echo "FAILED: see above"; rescue; exit 1; }
[ "$m1" = runs ] && [ "$m2" = runs ] || { echo "not running at both reads after the pass, see CORE.tsv"; exit 3; }
echo "DONE: the firmware runs after the pass, no reset after the final write"
