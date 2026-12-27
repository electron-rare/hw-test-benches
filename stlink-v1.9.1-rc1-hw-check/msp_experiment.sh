#!/bin/sh
# Core state of the STM32G031 (STM32G0316-DISCO) after "st-flash write", read
# with OpenOCD (halt without reset, then resume).
#
# Variants, each run in two series (second series in reverse order):
#   A   v1.9.1-rc1: erase, write            (the end of hw_check.sh)
#   G   v1.9.1-rc1: write again, no erase   (known good: same command, the
#                                            flash holds the image at the reset)
#   D   v1.9.1-rc1: erase, --hot-plug write (no software reset before writing)
#   B   v1.9.1-rc1: erase, write --reset    (only if A ended in a fault: the
#                                            core is then halted during the
#                                            NRST pulse)
#   C   v1.9.0:     erase, write
# v1.9.0 does not reset the core before writing, v1.9.1-rc1 does: C shows
# whether the same symptom is visible, not that the cause is the same.
# In series 1, variant A also reads the core between erase and write.
#
# The image written is the one saved from this board before the campaign; its
# SHA-256 is checked before anything is erased. No command writes option
# bytes; they are read after every variant and the script stops, writing
# nothing more, if they changed.
#
# Usage: sh msp_experiment.sh       (from bench/, board plugged in, no other probe)
# Do not unplug the board while it runs.
# Exit: 0 all steps ran, board restored and running; 1 a step failed (the last
# lines say what the flash holds); 2 refused before any erase.
set -u
LC_ALL=C; export LC_ALL
here=$(cd "$(dirname "$0")" && pwd)
work=$(dirname "$here")
rc_bin=$work/build-rc1/bin
old_bin=$work/build-190/bin
rc_chips=$work/stlink-rc1/config/chips
old_chips=$work/stlink-190/config/chips
image=$here/runs/g031-20261227T195229Z/before/flash.bin
image_sha=54bc4bdd19f411d612644551c7720846208c6f29d2ef280614115b8ff308cd94
options_sha=be08f97bfcf6b28226c3f188bde7b1094b7aed8fd91e10b349cd8f9e61dc0ea1
out=$here/runs/g031-msp-$(date -u +%Y%m%dT%H%M%SZ)
steps=$out/STEPS.tsv
serial=NOSERIALYET
erased=0
failing=0
core_mode=; core_msp=

sha() { shasum -a 256 "$1" | cut -d' ' -f1; }

scrub() { sed -e "s/$serial/<serial>/g" -e "s#$work#<work>#g" -e "s#$HOME#<home>#g"; }

# run NAME CHIPS_DIR COMMAND... : log to $out/NAME.log, record and return the exit code
run() {
	r_name=$1; r_chips=$2; shift 2
	STLINK_CHIPS_DIR=$r_chips "$@" > "$out/$r_name.raw" 2>&1
	r_code=$?
	if scrub < "$out/$r_name.raw" > "$out/$r_name.log"; then
		rm -f "$out/$r_name.raw"
	else
		echo "scrub failed for $r_name: raw log kept, do not publish it"
	fi
	printf '%s\t%s\t%s\t%s\t%s\n' "$(date -u +%H:%M:%SZ)" "$r_name" "$r_code" \
		"$(echo "$r_chips" | scrub)" "$(echo "$*" | scrub)" >> "$steps"
	echo "[$r_name] exit code $r_code"
	return $r_code
}

note() { echo "$1"; echo "$1" >> "$out/RESULT.txt"; }

# fail REASON : if the flash may be erased, try once to write the saved image back
fail() {
	trap '' INT TERM HUP PIPE
	[ "$failing" = 1 ] && { note "FAILED again during recovery: $1"; exit 1; }
	failing=1
	note "FAILED: $1"
	if [ "$erased" = 1 ]; then
		# option bytes first: if they changed, nothing more is written
		if run "recovery-read-options" "$rc_chips" "$rc_bin/st-flash" --hot-plug read "$out/recovery-options.bin" 0x1fff7800 128; then
			if [ "$(sha "$out/recovery-options.bin")" != "$options_sha" ]; then
				note "STOP: option bytes changed. Nothing more is written; the flash may be empty or partly written. Do not press B1."
				exit 1
			fi
		else
			note "option bytes could not be read before the recovery write"
		fi
		note "the flash may be empty: writing the saved image back, once"
		if run "recovery-write" "$rc_chips" "$rc_bin/st-flash" --debug write "$image" 0x08000000 &&
		   run "recovery-read" "$rc_chips" "$rc_bin/st-flash" --hot-plug read "$out/recovery-flash.bin" 0x08000000 0x8000 &&
		   [ "$(sha "$out/recovery-flash.bin")" = "$image_sha" ]; then
			note "RECOVERY: the flash holds the saved image again. Unplug and plug the board back."
		else
			note "RECOVERY FAILED: the flash does not hold the saved image. To write it back:"
			echo "  STLINK_CHIPS_DIR=$rc_chips $rc_bin/st-flash write $image 0x08000000"
			echo "  then unplug and plug the board back."
			echo "  STLINK_CHIPS_DIR=<work>/stlink-rc1/config/chips <work>/build-rc1/bin/st-flash write <work>/bench/runs/g031-20261227T195229Z/before/flash.bin 0x08000000" >> "$out/RESULT.txt"
		fi
	else
		note "nothing was erased by this script since its last check of the flash"
	fi
	exit 1
}

trap 'fail "interrupted by a signal"' INT TERM HUP PIPE

# core NAME must|may : DHCSR and FLASH_ACR, halt without reset, registers, resume.
# "may": a failure of OpenOCD is recorded and the script goes on.
core() {
	c_name=$1; c_need=$2
	core_mode=; core_msp=
	if ! run "$c_name" "$rc_chips" openocd -f interface/stlink.cfg -f target/stm32g0x.cfg \
		-c init -c "mdw 0xe000edf0" -c halt -c "reg pc" -c "reg msp" -c "reg xPSR" \
		-c "mdw 0x40022020" -c "mdw 0x40022000" -c resume -c shutdown; then
		printf '%s\topenocd failed\n' "$c_name" | tee -a "$out/CORE.tsv"
		[ "$c_need" = may ] && return 0
		fail "openocd $c_name"
	fi
	c_log=$out/$c_name.log
	core_mode=$(sed -n 's/.*current mode: \(.*[^ ]\) *$/\1/p' "$c_log" | head -1)
	c_pc=$(sed -n 's/^pc (\/32): //p' "$c_log" | head -1)
	core_msp=$(sed -n 's/^msp (\/32): //p' "$c_log" | head -1)
	c_psr=$(sed -n 's/^xPSR (\/32): //p' "$c_log" | head -1)
	c_dhcsr=$(sed -n 's/^0xe000edf0: \([0-9a-f]*\).*/\1/p' "$c_log" | head -1)
	c_optr=$(sed -n 's/^0x40022020: \([0-9a-f]*\).*/\1/p' "$c_log" | head -1)
	c_acr=$(sed -n 's/^0x40022000: \([0-9a-f]*\).*/\1/p' "$c_log" | head -1)
	printf '%s\tmode=%s\tpc=%s\tmsp=%s\txPSR=%s\tDHCSR_before_halt=%s\tFLASH_OPTR=%s\tFLASH_ACR=%s\n' \
		"$c_name" "$core_mode" "$c_pc" "$core_msp" "$c_psr" "$c_dhcsr" "$c_optr" "$c_acr" | tee -a "$out/CORE.tsv"
	if [ -z "$core_mode" ] || [ -z "$core_msp" ] || [ -z "$c_pc" ] || [ -z "$c_optr" ]; then
		[ "$c_need" = may ] && return 0
		fail "openocd $c_name: mode, PC, MSP or FLASH_OPTR missing in the log"
	fi
	return 0
}

healthy() { [ "$core_mode" = Thread ] && case $core_msp in 0x2000*) true ;; *) false ;; esac; }

# check NAME : flash and option bytes read back with the rc1 st-flash
check() {
	k_name=$1
	run "$k_name-read-flash" "$rc_chips" "$rc_bin/st-flash" --hot-plug read "$out/$k_name-flash.bin" 0x08000000 0x8000 || fail "$k_name read flash"
	run "$k_name-read-options" "$rc_chips" "$rc_bin/st-flash" --hot-plug read "$out/$k_name-options.bin" 0x1fff7800 128 || fail "$k_name read options"
	k_f=$(sha "$out/$k_name-flash.bin"); k_o=$(sha "$out/$k_name-options.bin")
	printf '%s\tflash=%s\toptions=%s\n' "$k_name" "$k_f" "$k_o" >> "$out/SHA.tsv"
	if [ "$k_o" != "$options_sha" ]; then
		trap '' INT TERM HUP PIPE
		if [ "$k_f" = "$image_sha" ]; then k_state="identical to the saved image"; else k_state="DIFFERENT from the saved image"; fi
		note "STOP: option bytes changed after $k_name ($k_o). Flash: $k_state. Nothing more is written. Do not press B1."
		exit 1
	fi
	[ "$k_f" = "$image_sha" ] || fail "$k_name: flash differs from the saved image ($k_f)"
	erased=0
	echo "[$k_name] flash and option bytes identical to the saved ones"
}

# after_write NAME : two reads of the core one second apart, then the check
# Leaves in $core_mode: "Handler HardFault" only if both reads say so, "Thread"
# only if both say so, else "mixed".
after_write() {
	core "$1-core-1" must; a_mode=$core_mode
	sleep 1
	core "$1-core-2" must
	[ "$core_mode" = "$a_mode" ] || a_mode=mixed
	check "$1"
	core_mode=$a_mode
}

# variant NAME BIN CHIPS ERASE(yes|no) READ_AFTER_ERASE(yes|no) WRITE_OPTIONS...
variant() {
	v_name=$1; v_bin=$2; v_chips=$3; v_erase=$4; v_mid=$5; shift 5
	if [ "$v_erase" = yes ]; then
		erased=1
		run "$v_name-erase" "$v_chips" "$v_bin/st-flash" --debug erase || fail "$v_name erase"
		[ "$v_mid" = yes ] && core "$v_name-core-after-erase" may
	fi
	erased=1
	run "$v_name-write" "$v_chips" "$v_bin/st-flash" --debug "$@" write "$image" 0x08000000 || fail "$v_name write"
	after_write "$v_name"
}

var_a() { variant "$1-A-rc1" "$rc_bin" "$rc_chips" yes "$2"; [ -n "$a_result" ] || a_result=$core_mode; }
var_g() { variant "$1-G-rc1-rewrite" "$rc_bin" "$rc_chips" no no; }
var_d() { variant "$1-D-rc1-hotplug" "$rc_bin" "$rc_chips" yes no --hot-plug; }
var_c() { variant "$1-C-v190" "$old_bin" "$old_chips" yes no; }
var_b() {
	# decided on the result of A in series 1 (A comes after B in series 2)
	case $a_result in
	*HardFault*) variant "$1-B-rc1-reset" "$rc_bin" "$rc_chips" yes no --reset ;;
	*) note "$1-B skipped: A did not end in HardFault ('$a_result'), the core would run during the NRST pulse" ;;
	esac
}

# -- refusals, before anything is erased -------------------------------------
for tool in "$rc_bin/st-flash" "$rc_bin/st-info" "$old_bin/st-flash"; do
	[ -x "$tool" ] || { echo "REFUSED: missing $tool"; exit 2; }
done
command -v openocd > /dev/null || { echo "REFUSED: openocd not found"; exit 2; }
[ -f "$image" ] && [ "$(sha "$image")" = "$image_sha" ] || { echo "REFUSED: saved image missing or changed"; exit 2; }
[ "$(STLINK_CHIPS_DIR=$rc_chips "$rc_bin/st-flash" --version)" = "v1.9.1-rc1" ] || { echo "REFUSED: build-rc1 is not v1.9.1-rc1"; exit 2; }
[ "$(STLINK_CHIPS_DIR=$old_chips "$old_bin/st-flash" --version)" = "v1.9.0" ] || { echo "REFUSED: build-190 is not v1.9.0"; exit 2; }
if pgrep -x openocd > /dev/null || pgrep -f 'st-util|st-flash|st-info|st-server|st-trace|STM32CubeProgrammer' > /dev/null; then
	echo "REFUSED: another openocd, st-* tool or STM32CubeProgrammer is running"; exit 2
fi
mkdir -p "$out" || exit 2
probe=$(STLINK_CHIPS_DIR=$rc_chips "$rc_bin/st-info" --probe --hot-plug 2>&1)
probe_code=$?
found=$(printf '%s\n' "$probe" | sed -n 's/^ *serial:[[:space:]]*\([0-9A-Fa-f]\{8,\}\)$/\1/p' | head -1)
[ -n "$found" ] || { echo "REFUSED: no ST-LINK serial in the st-info output (code $probe_code)"; rmdir "$out"; exit 2; }
serial=$found
printf '%s\n' "$probe" | scrub > "$out/probe.log"
printf '%s\tprobe\t%s\t-\tst-info --probe --hot-plug\n' "$(date -u +%H:%M:%SZ)" "$probe_code" >> "$steps"
[ "$probe_code" -eq 0 ] || { echo "REFUSED: st-info --probe failed"; exit 2; }
grep -q 'Found 1 stlink programmers' "$out/probe.log" || { echo "REFUSED: not exactly one ST-LINK"; exit 2; }
grep -Eq 'chipid:[[:space:]]+0x0?466' "$out/probe.log" || { echo "REFUSED: chip id is not 0x466 (not the G031)"; exit 2; }
{ "$rc_bin/st-flash" --version; "$old_bin/st-flash" --version; openocd --version 2>&1 | head -1; } > "$out/VERSIONS.txt" 2>&1

# starting state: saved image, saved option bytes, core running in Thread mode
run "start-read-flash" "$rc_chips" "$rc_bin/st-flash" --hot-plug read "$out/start-flash.bin" 0x08000000 0x8000 || { echo "REFUSED: cannot read the flash"; exit 2; }
run "start-read-options" "$rc_chips" "$rc_bin/st-flash" --hot-plug read "$out/start-options.bin" 0x1fff7800 128 || { echo "REFUSED: cannot read the option bytes"; exit 2; }
[ "$(sha "$out/start-flash.bin")" = "$image_sha" ] || { echo "REFUSED: the flash does not hold the saved image"; exit 2; }
[ "$(sha "$out/start-options.bin")" = "$options_sha" ] || { echo "REFUSED: option bytes differ from the saved ones"; exit 2; }
core "start-core" may
healthy || { sleep 1; core "start-core-retry" may; }
healthy || { echo "REFUSED: the core is not in Thread mode with a RAM stack before the test (mode '$core_mode', MSP '$core_msp')"; exit 2; }

# -- series 1 ------------------------------------------------------------------
a_result=
var_a s1 yes
var_g s1
var_d s1
var_b s1
var_c s1
# -- series 2, reverse order, no read between erase and write -------------------
var_c s2
var_b s2
var_d s2
var_a s2 no
var_g s2

# -- leave the board running its firmware: plain write, no --reset --------------
erased=1
run "final-write" "$rc_chips" "$rc_bin/st-flash" --debug write "$image" 0x08000000 || fail "final write"
core "final-core" must
healthy || { sleep 1; core "final-core-retry" must; }
f_mode=$core_mode; f_msp=$core_msp
check "final"
core_mode=$f_mode; core_msp=$f_msp
trap - INT TERM HUP PIPE
cat "$out/CORE.tsv"
echo "run directory: $(echo "$out" | scrub)"
if healthy; then
	note "DONE: all steps ran; flash and option bytes identical to the saved ones; core in Thread mode"
	exit 0
fi
note "DONE WITH A FAULT: flash and option bytes are right, but the core is not in Thread mode (mode '$core_mode', MSP '$core_msp'). Unplug and plug the board back."
exit 1
