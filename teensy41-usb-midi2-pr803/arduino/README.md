# Same bench, built the Arduino way

The runs in `../host/reports` were built with PlatformIO. These were built with
`arduino-cli` 1.6.1 and the Teensy package 1.62.0 from PJRC's index
(`https://www.pjrc.com/teensy/package_teensy_index.json`), installed in a
directory of their own:

- `cores/teensy4` of the package replaced by `teensy4` of the PR at `de46013`;
  no other file of the 1.62.0 core differs from the PR;
- the USB Type menu entries from the `boards.local.txt` that the PR description
  links to (not copied here);
- board `teensy:avr:teensy41` with `usb=midi2`, `midi2serial`,
  `midi2serialaudio`, `midi2x4`, `midi2x16`;
- the sketch of `../bench/src/main.cpp`, with `BENCH_ENV`, `BENCH_CORE_SHA` and
  the two `--wrap` linker options given as build properties.

Result, Teensy 4.1, macOS, 2026-12-27:

- all five build without warnings (`build-logs/`);
- each `.hex` holds the same device, configuration and Group Terminal Block
  descriptors as the PlatformIO build of the same variant;
- on the board, all five give what the PlatformIO runs gave: notes in both
  directions, the type 0xD packet split in two, alternate setting 1 still set
  after re-enumeration, 3 of 3 (`reports/`).

`reports/before-midi2.out` and the first lines of `reports/upload-midi2.log`
belong to the upload that worked. A first attempt, without `teensy_reboot`,
waited for the board and wrote nothing.

Not done this way: the Arduino IDE itself (only its command line), the link
probe for `usbMIDI2`, the `wTotalLength` check.
