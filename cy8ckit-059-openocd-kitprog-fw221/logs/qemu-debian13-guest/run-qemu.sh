#!/bin/zsh
# Debian 13 arm64 guest with the CY8CKIT-059 KitProg (04b4:f139) handed over by usb-host.
# SSH to the guest: port 2222 on 127.0.0.1 only. Serial console in serial.log.
cd ${0:A:h}
exec qemu-system-aarch64 -machine virt -accel hvf -cpu host -smp 4 -m 3072 -display none \
  -drive if=pflash,format=raw,readonly=on,file=/opt/homebrew/share/qemu/edk2-aarch64-code.fd \
  -drive if=pflash,format=raw,file=vars.fd \
  -drive if=virtio,format=qcow2,file=disk.qcow2 -drive if=virtio,format=raw,readonly=on,file=seed.iso \
  -nic user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:2222-:22 \
  -device qemu-xhci -device usb-host,vendorid=0x04b4,productid=0xf139 \
  -serial file:serial.log -pidfile qemu.pid "$@"
