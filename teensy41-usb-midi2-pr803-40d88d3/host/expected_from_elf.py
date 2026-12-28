#!/usr/bin/env python3
"""Extract the USB descriptors of each built variant from its firmware.elf.

The result (expected/<env>.json) is what the host must read back.
"""
import json
import struct
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENVS = ("midi2", "midi2_serial", "midi2_audio_serial", "midi2_x4", "midi2_x16")
WANTED = {
    "device_descriptor": "device",
    "usb_config_descriptor_480": "config480",
    "usb_config_descriptor_12": "config12",
    "midi2_gtb_descriptor": "gtb",
}


def symbols(path):
    data = path.read_bytes()
    if data[:6] != b"\x7fELF\x01\x01":
        raise ValueError("%s: not a little-endian ELF32" % path.name)
    shoff = struct.unpack_from("<I", data, 32)[0]
    entsize, num = struct.unpack_from("<HH", data, 46)
    sec = [struct.unpack_from("<10I", data, shoff + i * entsize) for i in range(num)]
    out = {}
    for s in sec:
        if s[1] != 2:  # SHT_SYMTAB
            continue
        strtab = sec[s[6]]
        for off in range(s[4], s[4] + s[5], 16):
            name_off, value, size, _info, _other, shndx = struct.unpack_from("<IIIBBH", data, off)
            start = strtab[4] + name_off
            name = data[start:data.index(b"\0", start)].decode()
            if name in WANTED and 0 < shndx < num and size:
                home = sec[shndx]
                at = home[4] + value - home[3]
                out[WANTED[name]] = data[at:at + size].hex()
    return out


def main():
    (HERE / "expected").mkdir(exist_ok=True)
    for env in ENVS:
        found = symbols(HERE.parent / "bench/.pio/build" / env / "firmware.elf")
        missing = set(WANTED.values()) - set(found)
        if missing:
            print("%s: missing symbols %s" % (env, sorted(missing)))
            return 1
        (HERE / "expected" / (env + ".json")).write_text(json.dumps(found, indent=1) + "\n")
        print("%s: ok" % env)
    return 0


if __name__ == "__main__":
    sys.exit(main())
