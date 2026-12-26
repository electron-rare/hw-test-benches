set confirm off
set pagination off
target remote 127.0.0.1:4242
detach
disconnect
printf "END=1\n"
