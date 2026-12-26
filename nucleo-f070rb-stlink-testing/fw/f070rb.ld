/* STM32F070RB: 128 KiB flash at 0x08000000, 16 KiB SRAM at 0x20000000.
 * Sizes as in stlink config/chips/F07x.chip (sram_size 0x4000) and the
 * device flash size register; the image itself needs well under 1 KiB. */

ENTRY(Reset_Handler)

MEMORY
{
    FLASH (rx)  : ORIGIN = 0x08000000, LENGTH = 128K
    RAM   (rwx) : ORIGIN = 0x20000000, LENGTH = 16K
}

_estack = ORIGIN(RAM) + LENGTH(RAM);

SECTIONS
{
    .isr_vector : { KEEP(*(.isr_vector)) } > FLASH
    .text       : { *(.text*) *(.rodata*) . = ALIGN(4); } > FLASH

    _sidata = LOADADDR(.data);
    .data : { . = ALIGN(4); _sdata = .; *(.data*) . = ALIGN(4); _edata = .; } > RAM AT > FLASH
    .bss  : { . = ALIGN(4); _sbss = .; *(.bss*) *(COMMON) . = ALIGN(4); _ebss = .; } > RAM

    /DISCARD/ : { *(.ARM.exidx*) *(.ARM.attributes*) *(.comment*) }
}
