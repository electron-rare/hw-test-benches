# hw-test-benches

Test benches used to try other people's patches and release candidates on
real boards, with the captures they produced.

Each directory is one bench: what was tested, on which board, how to run it
again, the raw output and what it shows. A bench is frozen once its result has
been posted upstream.

| Directory | Tested | Board |
|---|---|---|
| `teensy41-audio-flange-pr508/` | PaulStoffregen/Audio PR 508, `effect_flange` before and after | Teensy 4.1 |
| `nucleo-f070rb-libopencm3-iwdg-pr1669/` | libopencm3 PR 1669, IWDG timeout before and after | NUCLEO-F070RB |
| `nucleo-f070rb-stlink-testing/` | stlink `testing` branch before v1.9.1, st-flash and st-util | NUCLEO-F070RB |
| `nucleo-f070rb-libopencm3-pll-pr1676/` | libopencm3 PR 1676, PLL shutdown before and after | NUCLEO-F070RB |
| `teensy41-usb-midi2-pr803/` | PaulStoffregen/cores PR 803, USB MIDI 2.0, five USB types | Teensy 4.1 |
| `teensy41-usb-midi2-pr803-6a7afe3/` | the same PR after its fixes, and a switch forced inside a MIDI 1.0 write | Teensy 4.1 |
| `teensy41-usb-midi2-pr803-40d88d3/` | the same PR, five USB types, `usbMIDI` and `usbMIDI2` called together | Teensy 4.1 |
| `cy8ckit-059-openocd-kitprog-fw221/` | OpenOCD changes 10618 and 10623, `kitprog` driver on KitProg firmware 2.21 | CY8CKIT-059 |
| `stlink-v1.9.1-rc1-hw-check/` | stlink v1.9.1-rc1, the maintainer's `hw_check.sh` and `dap_check.c` | STM32G0316-DISCO, STM32F3DISCOVERY, NUCLEO-F070RB |
| `stlink-testing-image-start-1541/` | stlink `testing` at 72b852f2, start of a written image after an erase | STM32G0316-DISCO, STM32F3DISCOVERY |

## Licence

MIT, see `LICENSE`. Files adapted from another project keep their own licence
and say so in their header; the text of Apache-2.0 is in `LICENSE-APACHE`.
