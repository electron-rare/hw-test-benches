/* STM32F070RBT6: 128 KiB flash, 16 KiB RAM. */
MEMORY
{
	rom (rx) : ORIGIN = 0x08000000, LENGTH = 128K
	ram (rwx) : ORIGIN = 0x20000000, LENGTH = 16K
}

/* Provides the .noinit section used for the cold start counter. */
INCLUDE cortex-m-generic.ld
