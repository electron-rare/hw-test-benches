/*
 * Minimal bare-metal test image for an STM32F070RB, used to exercise
 * st-flash and st-util (load, breakpoints, watchpoints, single step).
 * It touches no peripheral and no pin: it only runs a counter loop in RAM.
 */

#include <stdint.h>

extern uint32_t _estack, _sidata, _sdata, _edata, _sbss, _ebss;

volatile uint32_t loop_count;  /* incremented on every pass */
volatile uint32_t watched;     /* written once every 1024 passes (watchpoint target) */
volatile uint32_t magic = 0x57AC0DE5u; /* in .data: checks the copy from flash */

int main(void);

__attribute__((noinline)) void tick(void) {
    loop_count++;
    if ((loop_count & 0x3FFu) == 0u) {
        watched = loop_count;
    }
}

void Reset_Handler(void) {
    uint32_t *src = &_sidata;
    for (uint32_t *dst = &_sdata; dst < &_edata;) {
        *dst++ = *src++;
    }
    for (uint32_t *dst = &_sbss; dst < &_ebss;) {
        *dst++ = 0u;
    }
    (void)main();
    for (;;) {
    }
}

void Default_Handler(void) {
    for (;;) {
    }
}

int main(void) {
    for (;;) {
        tick();
    }
}

/* Cortex-M0 core vectors only; no peripheral interrupt is ever enabled. */
__attribute__((section(".isr_vector"), used))
static void (*const vectors[16])(void) = {
    (void (*)(void))(&_estack),
    Reset_Handler,
    Default_Handler, /* NMI */
    Default_Handler, /* HardFault */
    0, 0, 0, 0, 0, 0, 0,
    Default_Handler, /* SVCall */
    0, 0,
    Default_Handler, /* PendSV */
    Default_Handler, /* SysTick */
};
