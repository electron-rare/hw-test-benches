/* STM32F070RBT6: 128 KiB flash, 16 KiB RAM. */
MEMORY
{
	rom (rx) : ORIGIN = 0x08000000, LENGTH = 128K
	ram (rwx) : ORIGIN = 0x20000000, LENGTH = 16K
}

/* Provides the .noinit section used to carry results across IWDG resets. */
INCLUDE cortex-m-generic.ld
