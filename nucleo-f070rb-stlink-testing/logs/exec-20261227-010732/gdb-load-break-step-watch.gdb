set confirm off
set pagination off
target remote 127.0.0.1:4242
load
compare-sections
printf "VEC0=%#x\n", *(unsigned int *)0x08000000
break tick
continue
set $before = $pc
stepi
printf "STEPI_MOVED=%d\n", $pc != $before
step
delete
watch watched
continue
printf "WATCHED=%#x\nWATCH_PC_IN_TICK=%d\n", watched, $pc >= (unsigned long)&tick && $pc < (unsigned long)&Reset_Handler
continue
printf "WATCHED_AGAIN=%#x\nWATCH_AGAIN_PC_IN_TICK=%d\n", watched, $pc >= (unsigned long)&tick && $pc < (unsigned long)&Reset_Handler
delete
monitor reset
maintenance flush register-cache
printf "RESET_PC_OK=%d\n", $pc == (unsigned long)&Reset_Handler
set var magic = 0
set var loop_count = 0xF0000000
printf "MAGIC_CLEARED=%#x\nLOOP_SPOILED=%#x\n", magic, loop_count
break tick
continue
printf "MAGIC=%#x\nLOOP_AT_BREAK=%u\n", magic, loop_count
delete
set var loop_count = 0xF0000000
printf "LOOP_SPOILED_AGAIN=%#x\nPC_IN_TICK_BEFORE_JTAG_RESET=%d\n", loop_count, $pc >= (unsigned long)&tick && $pc < (unsigned long)&Reset_Handler
monitor jtag_reset
maintenance flush register-cache
printf "JTAG_RESET_SEEN=%d\n", loop_count < 0xF0000000 || ($pc >= (unsigned long)&Reset_Handler && $pc < (unsigned long)&main)
info registers pc
disconnect
printf "END=1\n"
