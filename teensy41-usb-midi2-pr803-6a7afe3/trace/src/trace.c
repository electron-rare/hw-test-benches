#include <Arduino.h>
#include <usb_midi2.h>
#include "trace.h"

_Static_assert((TRACE_CAPACITY & (TRACE_CAPACITY - 1)) == 0, "capacity");

static trace_record_t ring[TRACE_CAPACITY];
static volatile uint32_t total;

extern volatile uint8_t usb_configuration; // usb.c

// Callers: the USB interrupt, or loop() with interrupts masked.
static void put(uint32_t kind, uint32_t word1, uint32_t word2)
{
	const uint32_t n = total;
	trace_record_t *r = &ring[n & (TRACE_CAPACITY - 1)];
	r->t = micros();
	r->word1 = word1;
	r->word2 = word2;
	r->meta = kind | ((uint32_t)usb_midi2_alt_setting << 8)
		| ((uint32_t)usb_configuration << 16);
	total = n + 1;
}

// Before the core handles the packet: alt setting and configuration are
// those in force when it arrived.
void bench_trace_setup(uint32_t word1, uint32_t word2)
{
	put(TRACE_SETUP, word1, word2);
}

void bench_trace_bus_reset(void)
{
	put(TRACE_BUS_RESET, 0, 0);
}

void trace_event(uint32_t kind, uint32_t word2)
{
	__disable_irq();
	put(kind, 0, word2);
	__enable_irq();
}

uint32_t trace_total(void)
{
	return total;
}

int trace_get(uint32_t seq, trace_record_t *out)
{
	int ok = 0;
	__disable_irq();
	const uint32_t age = total - seq; // 1 for the newest record
	if (age >= 1 && age <= TRACE_CAPACITY) {
		*out = ring[seq & (TRACE_CAPACITY - 1)];
		ok = 1;
	}
	__enable_irq();
	return ok;
}
