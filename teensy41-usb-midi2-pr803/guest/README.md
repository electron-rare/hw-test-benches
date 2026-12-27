# usbmon witness for the board trace

usbmon in a Linux guest shows the control requests the guest submits, to be read
next to the trace of `../trace`, and what a Linux MIDI 2.0 host does after a software
re-attach. The tools give no verdict.

**This is not native Linux.** A Fedora Cloud 43 arm64 guest runs under QEMU on
the Mac and gets the Teensy through `usb-host`. What reaches the board goes
through the USB stack of macOS. Say so wherever a result is quoted.

## Published results

`runs-serial-1/`: the control requests of each capture (`setups-*.txt`) and,
for one `rc` and one `rz` re-attach, their pairing with the board trace
(`pair-*.txt`). `audio/judge-audio*.out`: judgments of two 12 s `arecord`
recordings of the `USB_MIDI2_AUDIO_SERIAL` type (script:
`../audio/host/audio_check.py wav`). The `.pcap` and `.wav` files are not
published; the device serial number is replaced in the text outputs.

## What the witness can show, and what it cannot

What QEMU does with a request (read in the disassembly of
`usb_host_handle_control` of the installed QEMU 11.1.3, not in its sources):

| Request of the guest | Reaches the board |
|---|---|
| `SET_ADDRESS` | never: only remembered |
| `SET_CONFIGURATION` | never, for a board with one configuration (`bNumConfigurations` 1, `usb_desc.c:131,154` of the PR): the board does not see the guest's |
| `SET_INTERFACE` | replayed as `libusb_set_interface_alt_setting`: a call to macOS, unknown whether it reaches the board once, twice or not at all |
| `CLEAR_FEATURE(halt)` | replayed as `libusb_clear_halt` |
| everything else, `GET_INTERFACE` included | sent as a control transfer |

It cannot show the wire, what macOS sends on its own, or what a native Linux
host would do. After a re-attach the device has a new address in the guest, and
may come back late or not at all.

`pair-rc1.txt` and `pair-rz1.txt` pair 8 requests each and leave 12 unpaired,
among them a SET_CONFIGURATION emulated by QEMU: the pairing was read by hand.

## Product ids

| Traced type | idVendor | idProduct | MIDI interface | `usb_desc.h` of the PR |
|---|---|---|---|---|
| `midi2_x16` | 0x16C0 | 0x0485 | 0 | lines 750, 751, 767 |
| `midi2_serial` | 0x16C0 | 0x0489 | 2 | lines 627, 628, 648 |

## Run

On the Mac, with the traced image already flashed and no MIDI software open:

    sudo ./run-teensy.sh 0x0485     # local QEMU launch script, not published
    scp guest_capture.sh bench@GUEST:

In the guest:

    sudo modprobe usbmon
    sudo modprobe snd_usb_audio midi2_enable=Y
    cat /sys/module/snd_usb_audio/parameters/midi2_enable
    ls -l /dev/snd; id

`modprobe` with a parameter has no effect if the module is already loaded.
Unloading it to load it again adds requests to the board's trace. If `/dev/snd`
is not open to `bench`: `sudo usermod -aG audio bench`, then a new session.

One capture per sequence, each with a new name:

    ./guest_capture.sh idle idle1
    ./guest_capture.sh open open1
    ./guest_capture.sh rc rc1
    ./guest_capture.sh dump dump-rc1    # right after, waits for the trace
    ./guest_capture.sh rz rz1
    ./guest_capture.sh dump dump-rz1
    ./guest_capture.sh arecord audio1   # audio types only; --seconds N

`rc` and `rz` fail if the device number did not change. Any packet dropped by
the kernel fails the capture. The sketch sends the trace after 30 s without a
new request, so `dump` listens for 70 s; it is silent unless the alternate
setting is 1. Read `info-NAME.txt` first.

Back on the Mac, in this directory, checking each exit code:

    scp 'bench@GUEST:cap-*' 'bench@GUEST:info-*' 'bench@GUEST:midi-*' .
    python3 -I midi_hex_to_listen.py midi-dump-rc1.ump > listen-rc1.txt   # or .hex
    python3 -I ../trace/host/trace_decode.py listen-rc1.txt > trace-rc1.txt
    python3 -I pcap_setups.py cap-rc1.pcap > setups-rc1.txt
    python3 -I pair_trace_pcap.py trace-rc1.txt setups-rc1.txt --attach K > pair-rc1.txt

`K` is the number of the re-attach that the capture covers ("attachments since
boot" of the trace taken right after it). The trace is cumulative and holds what
macOS sent too. `pair_trace_pcap.py` pairs requests by fields and order, lists
everything left alone on either side, and ends with "report only: no verdict".
Read it. A clock offset that spreads widely means the pairing is doubtful.

## Self-tests

    for s in pcap_setups pair_trace_pcap midi_hex_to_listen; do
      python3 -I $s.py --self-test || break
    done
