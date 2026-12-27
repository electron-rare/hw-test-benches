set confirm off
set pagination off
target remote 127.0.0.1:4242
monitor halt
maintenance flush register-cache
printf "RECONNECT_PC_IN_IMAGE=%d\n", $pc >= 0x08000000 && $pc < 0x08000100
disconnect
printf "END=1\n"
