// RAM ring buffer of USB control events. Written from the USB interrupt
// (hooks added by usb-trace.diff) and from loop() for detach and attach.
#pragma once
#include <stdint.h>

#define TRACE_CAPACITY 4096 // records; a power of two

enum { TRACE_SETUP = 1, TRACE_BUS_RESET = 2, TRACE_DETACH = 3, TRACE_ATTACH = 4 };

typedef struct {
	uint32_t t;     // micros()
	uint32_t word1; // SETUP: bmRequestType, bRequest, wValue
	uint32_t word2; // SETUP: wIndex, wLength. ATTACH: 1 if alt was zeroed
	uint32_t meta;  // kind | alt setting << 8 | usb_configuration << 16
} trace_record_t;

#ifdef __cplusplus
extern "C" {
#endif
void bench_trace_setup(uint32_t word1, uint32_t word2);
void bench_trace_bus_reset(void);
// From loop() only: masks interrupts around the write.
void trace_event(uint32_t kind, uint32_t word2);
// Records written since boot, those overwritten included.
uint32_t trace_total(void);
// 1 and *out filled if record number seq is still in the buffer.
int trace_get(uint32_t seq, trace_record_t *out);
#ifdef __cplusplus
}
#endif
