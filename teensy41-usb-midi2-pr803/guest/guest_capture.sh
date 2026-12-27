#!/usr/bin/env bash
# Run inside the Linux guest: capture the USB bus of the Teensy with usbmon
# while one sequence is executed.
#
#   ./guest_capture.sh [--send auto|ump|amidi] [--port hw:C,D,S] [--seconds N] \
#       idle|rc|rz|open|dump|arecord NAME
#
# Writes into the current directory: cap-NAME.pcap, info-NAME.txt and, for
# "dump", midi-NAME.ump (UMP words) or midi-NAME.hex (amidi text), for
# "arecord", rec-NAME.wav (N seconds, default 12).
# Existing files are never overwritten. Exit codes: 0 ok, 1 a command failed,
# packets were dropped or rc/rz did not re-attach the device, 2 usage,
# 3 the Teensy is not there after the sequence (capture kept), 4 empty capture.
set -euo pipefail

die() { echo "ERROR: $*" >&2; exit 1; }
usage() { sed -n '2,13p' "$0" >&2; exit 2; }

send=auto
port=
seconds=12
while [[ ${1:-} == --* ]]; do
	case $1 in
	--send) send=${2:-}; shift 2 ;;
	--port) port=${2:-}; shift 2 ;;
	--seconds) seconds=${2:-}; shift 2 ;;
	*) usage ;;
	esac
done
[[ $# -eq 2 ]] || usage
sequence=$1
name=$2
case $sequence in idle | rc | rz | open | dump | arecord) ;; *) usage ;; esac
[[ $seconds =~ ^[1-9][0-9]*$ ]] || usage
case $send in auto | ump | amidi) ;; *) usage ;; esac
[[ $name =~ ^[A-Za-z0-9._-]+$ ]] || die "NAME may hold letters, digits, . _ - only"

pcap=cap-$name.pcap
info=info-$name.txt
wav=rec-$name.wav
for f in "$pcap" "$info" "midi-$name.ump" "midi-$name.hex" "tcpdump-$name.log" "$wav"; do
	[[ ! -e $f ]] || die "$f exists, choose another NAME"
done
for tool in tcpdump amidi python3 timeout sudo; do
	command -v "$tool" >/dev/null || die "$tool not found"
done

# The one USB device with vendor id 16c0.
find_teensy() {
	local d found=()
	for d in /sys/bus/usb/devices/*; do
		[[ -r $d/idVendor ]] || continue
		if [[ $(<"$d/idVendor") == 16c0 ]]; then found+=("$d"); fi
	done
	[[ ${#found[@]} -eq 1 ]] || return 1
	echo "${found[0]}"
}

# ALSA card number of that device.
find_card() {
	local c found=()
	for c in "$1":*/sound/card*; do
		if [[ -e $c ]]; then found+=("${c##*/card}"); fi
	done
	[[ ${#found[@]} -eq 1 ]] || return 1
	echo "${found[0]}"
}

describe_device() {
	local d=$1 i
	echo "sysfs=$d bus=$(<"$d/busnum") dev=$(<"$d/devnum") idProduct=$(<"$d/idProduct") bcdDevice=$(<"$d/bcdDevice") speed=$(<"$d/speed")"
	for i in "$d":*; do
		[[ -r $i/bInterfaceNumber ]] || continue
		if [[ -r $i/bAlternateSetting ]]; then
			echo "  interface $(<"$i/bInterfaceNumber") class $(<"$i/bInterfaceClass") bAlternateSetting$(<"$i/bAlternateSetting")"
		else
			echo "  interface $(<"$i/bInterfaceNumber") bAlternateSetting not available"
		fi
	done
}

dev=$(find_teensy) || die "need exactly one device with idVendor 16c0"
bus=$(<"$dev/busnum")
card=$(find_card "$dev") || die "no single ALSA card for the Teensy (is snd_usb_audio loaded?)"
sudo -n test -e "/sys/kernel/debug/usb/usbmon/${bus}u" || die "usbmon for bus $bus not found"
ump=/dev/snd/umpC${card}D0

if [[ -z $port ]]; then
	# the legacy byte stream device is midiC<card>D<n>; UMP ones are umpC*
	legacy=()
	for f in /dev/snd/midiC"${card}"D*; do
		if [[ -e $f ]]; then legacy+=("${f##*D}"); fi
	done
	if [[ ${#legacy[@]} -eq 1 ]]; then port=hw:$card,${legacy[0]},0; fi
fi

devnum_before=$(<"$dev/devnum")

# How the command is sent and the dump read: decided here, never changed later.
[[ $send != ump || -e $ump ]] || die "--send ump: $ump does not exist"
how=$send
if [[ $how == auto ]]; then
	if [[ -e $ump ]]; then how=ump; else how=amidi; fi
fi

need_access() {
	[[ -e $1 ]] || die "$1 does not exist"
	[[ -r $1 && -w $1 ]] ||
		die "$1 is not readable and writable by $(id -un): run 'sudo usermod -aG audio bench', then open a new session"
}
port_device() {
	[[ $port =~ ^hw:([0-9]+),([0-9]+)(,[0-9]+)?$ ]] ||
		die "no usable legacy rawmidi port (${port:-none found}), give --port hw:C,D,S"
	echo "/dev/snd/midiC${BASH_REMATCH[1]}D${BASH_REMATCH[2]}"
}
case $sequence in
rc | rz | dump)
	if [[ $how == ump ]]; then
		need_access "$ump"
	else
		node=$(port_device)
		need_access "$node"
	fi
	;;
open)
	node=$(port_device)
	need_access "$node"
	;;
esac

# Audio: the card is found by its name; a type without audio is not an error.
pcm=
if [[ $sequence == arecord ]]; then
	audio_card=$(awk '/^ *[0-9]+ \[.*Teensy/ {print $1}' /proc/asound/cards)
	[[ $audio_card =~ ^[0-9]+$ ]] || die "no single card named Teensy in /proc/asound/cards"
	captures=()
	for f in /dev/snd/pcmC"${audio_card}"D*c; do
		if [[ -e $f ]]; then captures+=("$f"); fi
	done
	if [[ ${#captures[@]} -gt 0 ]]; then
		need_access "${captures[0]}"
		d=${captures[0]##*D}
		pcm=hw:$audio_card,${d%c}
	fi
fi

{
	echo "date: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
	echo "kernel: $(uname -r)"
	echo "sequence: $sequence"
	echo "--- before"
	describe_device "$dev"
	echo "midi2_enable: $(cat /sys/module/snd_usb_audio/parameters/midi2_enable 2>/dev/null || echo 'not available')"
	echo "midi2_ump_probe: $(cat /sys/module/snd_usb_audio/parameters/midi2_ump_probe 2>/dev/null || echo 'not available')"
	echo "--- ALSA card $card"
	cat /proc/asound/cards
	echo "--- amidi -l"
	amidi -l
	echo "--- /dev/snd"
	ls /dev/snd
	for f in /proc/asound/card"$card"/midi*; do
		[[ -e $f ]] || continue
		echo "--- $f"
		cat "$f"
	done
	echo "--- port used by amidi: ${port:-none}; UMP device: $([[ -e $ump ]] && echo "$ump" || echo none)"
} >"$info"

# not in /tmp: root may not overwrite another user's file in a sticky directory
pidfile=$(mktemp ./.tcpdump-pid.XXXXXX)
sudo_pid=
stop_tcpdump() {
	[[ -n $sudo_pid ]] || return 0
	local pid=$sudo_pid rc=0
	sudo_pid=
	sudo -n kill -INT "$(<"$pidfile")" || return 1
	wait "$pid" || rc=$?
	return "$rc"
}
cleanup() {
	local rc=$?
	stop_tcpdump || { echo "ERROR: tcpdump did not stop cleanly" >&2; rc=1; }
	rm -f "$pidfile"
	exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

sudo -n sh -c 'echo $$ >"$1"; exec tcpdump -i "usbmon$2" -s 0 -U -Z root -w "$3"' \
	sh "$pidfile" "$bus" "$pcap" 2>"tcpdump-$name.log" &
sudo_pid=$!
for _ in $(seq 50); do
	grep -q "listening on" "tcpdump-$name.log" && break
	kill -0 "$sudo_pid" 2>/dev/null || break
	sleep 0.1
done
grep -q "listening on" "tcpdump-$name.log" || {
	cat "tcpdump-$name.log" >&2
	die "tcpdump did not start"
}

# Sketch command 7D 7F 52 <b>: 43 = rc, 5A = rz.
send_command() {
	local b=$1
	echo "command 52 $b sent through $how" >>"$info"
	if [[ $how == ump ]]; then
		# one complete SysEx7 UMP, group 0: 30047D7F 52bb0000, CPU byte order
		python3 -I -c '
import os, struct, sys
fd = os.open(sys.argv[1], os.O_WRONLY)
data = struct.pack("=II", 0x30047D7F, (0x52 << 24) | (int(sys.argv[2], 16) << 16))
if os.write(fd, data) != len(data):
    sys.exit("short write")
os.close(fd)' "$ump" "$b"
	else
		amidi -p "$port" -S "F0 7D 7F 52 $b F7"
	fi
}

# timeout exits 124 when it had to stop the command, which is expected here.
run_for() {
	local seconds=$1 rc=0
	shift
	timeout -s INT "$seconds" "$@" || rc=$?
	[[ $rc -eq 124 ]] || die "exit $rc (expected to run for $seconds s): $*"
}

case $sequence in
idle) sleep 20 ;;
# two lines each: after "a && b" a failure of a would not stop the script
rc)
	send_command 43
	sleep 20
	;;
rz)
	send_command 5A
	sleep 20
	;;
open)
	run_for 5 amidi -p "$port" -d >/dev/null
	;;
dump)
	if [[ $how == ump ]]; then
		python3 -I -c '
import os, select, sys, time
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NONBLOCK)
end = time.monotonic() + float(sys.argv[3])
with open(sys.argv[2], "xb") as out:
    while time.monotonic() < end:
        if select.select([fd], [], [], 0.2)[0]:
            out.write(os.read(fd, 4096))
    if not out.tell():
        sys.exit("nothing received")' "$ump" "midi-$name.ump" 70
	else
		run_for 70 amidi -p "$port" -d >"midi-$name.hex"
		[[ -s midi-$name.hex ]] || die "nothing received"
	fi
	;;
arecord)
	if [[ -n $pcm ]]; then
		echo "arecord: $pcm, $seconds s" >>"$info"
		arecord -D "$pcm" -f S16_LE -r 44100 -c 2 -d "$seconds" -t wav "$wav"
		[[ -s $wav ]] || die "arecord wrote nothing"
	else
		echo "arecord: the Teensy has no audio capture interface, nothing recorded" | tee -a "$info"
		sleep "$seconds"
	fi
	;;
esac

stop_tcpdump || die "tcpdump exit status not 0, see tcpdump-$name.log"

gone=0
{
	echo "--- after"
	if after=$(find_teensy); then
		describe_device "$after"
	else
		echo "no single device with idVendor 16c0"
	fi
} >>"$info"
find_teensy >/dev/null || gone=1

size=$(stat -c %s "$pcap")
echo "pcap: $pcap $size bytes" | tee -a "$info"
cat "tcpdump-$name.log" >>"$info"
dropped=$(awk '/packets? dropped by kernel/ {print $1}' "tcpdump-$name.log")
[[ $dropped == 0 ]] || die "tcpdump: packets dropped by kernel: '${dropped:-not reported}', capture incomplete"
# 24 bytes is the pcap file header alone
if [[ $size -le 24 && ! ($sequence == arecord && -z $pcm) ]]; then
	echo "ERROR: empty capture (possible for idle if the driver had nothing pending)" >&2
	exit 4
fi
if [[ $gone -ne 0 ]]; then
	echo "ERROR: the Teensy is not in the guest after the sequence" >&2
	exit 3
fi
if [[ $sequence == rc || $sequence == rz ]]; then
	devnum_after=$(<"$(find_teensy)/devnum")
	echo "devnum before $devnum_before, after $devnum_after" | tee -a "$info"
	[[ $devnum_after != "$devnum_before" ]] ||
		die "devnum did not change: the guest saw no re-attach (command not received, or QEMU kept the device)"
fi
