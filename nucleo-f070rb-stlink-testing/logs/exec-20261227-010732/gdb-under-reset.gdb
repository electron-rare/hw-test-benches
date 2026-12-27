set confirm off
set pagination off
target remote 127.0.0.1:4242
printf "VEC0=%#x\n", *(unsigned int *)0x08000000
info registers pc
disconnect
printf "END=1\n"
