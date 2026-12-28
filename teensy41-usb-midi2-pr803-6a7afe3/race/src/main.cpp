// Bench sketch for PaulStoffregen/cores PR #803 on a Teensy 4.1.
// Drives no pin.
//
// Once per second it sends a note on/off on every group and reports its
// state as short SysEx messages, so that every USB type, with or without a
// CDC serial port, can be read over MIDI (the same text also goes to Serial).
// It echoes channel voice messages only; everything else is counted and
// logged back to the host, never answered.
//
// Two core functions are intercepted with the linker option --wrap (see
// scripts/use_pr_core.py), without touching the core: the words that the
// PR's UMP reader pulls from the endpoint, and the configuration handler.
//
// Status message, payload of one SysEx: 7D id part s2 s1 s0, where the
// three septets carry 16 bits and part 1 (high half) precedes part 0.
// Commands from the host: 7D 7F 52 43 re-enumerates the device with the
// firmware running; 7D 7F 52 5A does the same but first zeroes the
// alternate setting (control case for the measurement); 7D 7F 4C 47 opens
// a 2 s window in which received messages are logged and nothing is echoed.
//
// Variant for one question: what happens to MIDI 1.0 words when the host
// selects alternate 1 while usb_midi_write_packed() is filling a buffer?
// That instant lasts well under a microsecond, so it is stretched, without
// touching the core: near its end, with tx_noautoflush still set, the core
// calls usb_start_sof_interrupts(), wrapped here to wait for the switch.
// Nothing is sent at alternate 0 but three MIDI 1.0 notes, RACE_DELAY_MS after
// the host has come back to it.
//   command 52 43 (rc): the wait is inside the third write (the race)
//   command 52 5A (rz): same words, the wait is after the third write (control)
// macOS sends SET_INTERFACE 1 twice (less than 1 ms apart when a program uses
// MIDI, 5 to 9 ms apart just after the attach), and the second one
// discards whatever the first one let through. So the wait ends SETTLE_MS after
// the last request: the result is what a host sending it once would see.
// Two readings of ENDPTSTAT tell, without the host, whether the endpoint holds
// a primed transfer: at the end of the wait before the switch, and during the
// PEEK_US that follow it, before the sketch sends any UMP.
// The alternate setting is never forced by this sketch.
#include <Arduino.h>
#include <usb_midi2.h>

#if !defined(MIDI2_HAS_DESCRIPTORS)
#error "Build with one of the USB_MIDI2* USB types"
#endif

#if !defined(BENCH_ENV) || !defined(BENCH_CORE_SHA)
#error "BENCH_ENV and BENCH_CORE_SHA come from scripts/use_pr_core.py"
#endif

// Reported to the host and searched in the .hex by the report.
static const char build_id[] =
	"BENCHID|" BENCH_ENV "|" BENCH_CORE_SHA "|" __DATE__ " " __TIME__ " race";
static_assert(sizeof(build_id) <= 64, "build id does not fit ids 0x30..0x3F");

enum {
	ID_ALT = 0x01, ID_GROUPS = 0x02, ID_SENT = 0x03, ID_DROPPED = 0x04,
	ID_RECONNECTS = 0x06, ID_ALT_AT_RECONFIG = 0x07,
	ID_PRIMED = 0x05, // before the switch | after it << 8 | requests << 16
	ID_RACE = 0x0E,
	ID_LATER = 0x0F, // configuration or interface requests after the wait
	ID_VEL_OK = 0x09, ID_VEL_BAD = 0x0A,
	ID_ARMS = 0x0B,
	ID_RX_TYPE = 0x10, // 0x10..0x1F, one counter per UMP message type
	ID_LOG_COUNT = 0x20, ID_LOG_WORD = 0x21, ID_RAW_WORD = 0x22,
	ID_BUILD = 0x30 // 0x30..0x3F, the build id, 4 characters each
};

// Not a multiple of 512, so that a path through 7 bits shows up.
static const uint32_t VELOCITY16 = 0xC123;
static const uint8_t HOST_TEST_NOTE = 36;

static uint32_t sent, dropped, vel_ok, vel_bad, reconnects;
static uint32_t rx_by_type[16];
static uint32_t alt_at_reconfig = 0xFF; // 0xFF: not measured
static uint32_t arms, log_budget;
static elapsedMillis since_arm;
static uint8_t pending_command;

static uint32_t raw_words[128];
static uint32_t raw_count, raw_reported;

extern "C" volatile uint8_t usb_configuration;
static volatile uint32_t configurations;
static volatile uint8_t alt_in_handler;

static const uint32_t RACE_DELAY_MS = 5000, RACE_TIMEOUT_MS = 60000;
enum { RACE_NONE = 0, RACE_INSIDE = 1, RACE_AFTER = 2, RACE_TIMEOUT = 3, RACE_LATE = 4 };
static const uint32_t SETTLE_MS = 20, PEEK_US = 400;
static uint32_t race_result, race_wanted, primed, requests_at_end;
static elapsedMillis at_zero;
static volatile uint32_t requests, last_request;
static const uint32_t TX_PRIMED = 1u << (MIDI_TX_ENDPOINT + 16);

// Every SET_CONFIGURATION and SET_INTERFACE of the MIDI interface ends here.
extern "C" void __real_usb_midi2_configure(uint8_t setting);
extern "C" void __wrap_usb_midi2_configure(uint8_t setting)
{
	__real_usb_midi2_configure(setting);
	last_request = millis();
	requests++;
}

// Word 13 of an endpoint_t (usb.c) is last_transfer: zeroed by the reset, set
// by the first transfer queued after it, and left set when that one completes.
extern "C" uint32_t endpoint_queue_head[];
static bool queued_since_reset(void)
{
	return ((volatile uint32_t *)endpoint_queue_head)[(MIDI_TX_ENDPOINT * 2 + 1) * 16 + 13] != 0;
}

// Was a transfer handed to the endpoint since the reset, or during PEEK_US?
static bool peek(void)
{
	bool seen = false;
	const uint32_t begin = micros();
	while (micros() - begin < PEEK_US) seen |= (USB1_ENDPTSTATUS & TX_PRIMED) != 0;
	return seen || queued_since_reset();
}
static volatile bool in_third_write;

// Returns once the host has selected alternate 1.
static void wait_for_switch(uint32_t outcome)
{
	if (usb_midi2_alt_setting != 0) {
		race_result = RACE_LATE; // the switch came before the wait
		return;
	}
	const uint32_t begin = millis(), requests_before = requests;
	delayMicroseconds(1000); // several SOF: a buffer free to go has gone
	bool before = false;
	while (usb_midi2_alt_setting == 0) {
		const bool now = (USB1_ENDPTSTATUS & TX_PRIMED) != 0;
		if (usb_midi2_alt_setting == 0) before = now; // read before the reset
		if (millis() - begin > RACE_TIMEOUT_MS) {
			race_result = RACE_TIMEOUT;
			return;
		}
	}
	while (millis() - last_request < SETTLE_MS) ;
	requests_at_end = requests;
	primed = before | (requests_at_end - requests_before) << 16;
	race_result = usb_midi2_alt_setting == 1 ? outcome : (uint32_t)RACE_LATE;
}

extern "C" void __real_usb_start_sof_interrupts(int interface);
extern "C" void __wrap_usb_start_sof_interrupts(int interface)
{
	__real_usb_start_sof_interrupts(interface);
	uint32_t ipsr;
	asm volatile("mrs %0, ipsr" : "=r" (ipsr));
	if (ipsr == 0 && in_third_write) {
		in_third_write = false;
		wait_for_switch(RACE_INSIDE);
	}
}

static bool armed(void)
{
	return arms && since_arm < 2000;
}

extern "C" uint32_t __real_usb_midi_read_message(void);
extern "C" uint32_t __wrap_usb_midi_read_message(void)
{
	const uint32_t word = __real_usb_midi_read_message();
	if (armed() && raw_count < 128) raw_words[raw_count++] = word;
	return word;
}

// Called by the core from its SET_CONFIGURATION handler, in the USB
// interrupt, so no later SET_INTERFACE can have been processed yet.
extern "C" void __real_usb_midi_configure(void);
extern "C" void __wrap_usb_midi_configure(void)
{
	__real_usb_midi_configure();
	alt_in_handler = usb_midi2_alt_setting;
	configurations++;
}

static void send_ump(const uint32_t *words, uint8_t count)
{
	if (usbMIDI2.write(words, count) == count) sent++;
	else dropped++;
}

static void send_status_half(uint8_t id, uint8_t part, uint16_t half)
{
	const uint8_t s2 = half >> 14, s1 = (half >> 7) & 0x7F, s0 = half & 0x7F;
	if (usbMIDI2.altSetting() == 1) {
		// Message type 3, complete SysEx7 packet with 6 data bytes
		const uint32_t words[2] = {
			0x30060000UL | (0x7DUL << 8) | id,
			((uint32_t)part << 24) | ((uint32_t)s2 << 16) | ((uint32_t)s1 << 8) | s0
		};
		send_ump(words, 2);
	} else {
		// silent: only the race may queue anything at alternate 0
	}
}

static void send_status(uint8_t id, uint32_t value)
{
	send_status_half(id, 1, value >> 16);
	send_status_half(id, 0, value & 0xFFFF);
}

static void send_notes(void)
{
	for (uint8_t g = 0; g < MIDI2_NUM_GROUPS; g++) {
		const uint8_t note = 60 + g;
		if (usbMIDI2.altSetting() == 1) {
			// Message type 4: MIDI 2.0 channel voice, channel 1
			const uint32_t head = 0x40000000UL | ((uint32_t)g << 24) | ((uint32_t)note << 8);
			const uint32_t on[2] = {head | 0x00900000UL, VELOCITY16 << 16};
			const uint32_t off[2] = {head | 0x00800000UL, 0};
			send_ump(on, 2);
			send_ump(off, 2);
		} else {
			// silent, see above
		}
	}
}

static void take_command(uint8_t a, uint8_t b)
{
	if (a == 0x52 && (b == 0x43 || b == 0x5A)) pending_command = b;
	if (a == 0x4C && b == 0x47) {
		arms++;
		since_arm = 0;
		log_budget = 64;
		raw_count = raw_reported = 0;
	}
}

static void handle_ump(const uint32_t *words, uint8_t count)
{
	const uint8_t type = words[0] >> 28;
	rx_by_type[type]++;

	Serial.printf("rx ump n=%u", count);
	for (uint8_t i = 0; i < count; i++) Serial.printf(" %08lX", (unsigned long)words[i]);
	Serial.println();

	if (type == 3 && count == 2 && (words[0] & 0x00FFFFFFUL) == 0x047D7FUL) {
		// the command words themselves are not part of the log
		raw_count = raw_count >= 2 ? raw_count - 2 : 0;
		take_command(words[1] >> 24, (words[1] >> 16) & 0xFF);
		return;
	}
	if (armed() && log_budget) {
		log_budget--;
		send_status(ID_LOG_COUNT, count);
		for (uint8_t i = 0; i < count; i++) send_status(ID_LOG_WORD, words[i]);
	}
	if (type == 4 && count == 2 && ((words[0] >> 16) & 0xF0) == 0x90
			&& ((words[0] >> 8) & 0x7F) == HOST_TEST_NOTE) {
		if ((words[1] >> 16) == VELOCITY16) vel_ok++;
		else vel_bad++;
	}
	// Channel voice only. Discovery, MIDI-CI, SysEx and the rest are the
	// host's business: echoing them would hand it back its own requests.
	if (!armed() && (type == 2 || type == 4)) send_ump(words, count);
}

static void handle_midi1(void)
{
	const uint8_t type = usbMIDI.getType();
	Serial.printf("rx midi1 type=%02X cable=%u\n", type, usbMIDI.getCable());
	if (type == usbMIDI.SystemExclusive) {
		rx_by_type[3]++;
		const uint8_t *p = usbMIDI.getSysExArray();
		if (usbMIDI.getSysExArrayLength() == 6 && p[1] == 0x7D && p[2] == 0x7F) {
			take_command(p[3], p[4]);
		}
	} else if (type >= 0xF0) {
		rx_by_type[1]++;
	} else {
		rx_by_type[2]++;
		if (type == usbMIDI.NoteOn) {
			usbMIDI.sendNoteOn(usbMIDI.getData1(), usbMIDI.getData2(),
				usbMIDI.getChannel(), usbMIDI.getCable());
			sent++;
		} else if (type == usbMIDI.NoteOff) {
			usbMIDI.sendNoteOff(usbMIDI.getData1(), usbMIDI.getData2(),
				usbMIDI.getChannel(), usbMIDI.getCable());
			sent++;
		}
	}
}

static void read_input(void)
{
	// Bounded so that a busy host cannot starve the status report.
	for (int i = 0; i < 64; i++) {
		if (usbMIDI2.altSetting() == 1) {
			uint32_t words[4];
			uint8_t count = 0;
			if (!usbMIDI2.read(words, &count)) return;
			handle_ump(words, count);
		} else {
			if (!usbMIDI.read()) return;
			handle_midi1();
		}
	}
}

// Detach and re-attach the device while the firmware keeps running, and
// keep the alternate setting latched when the host configures it again.
// USB1_USBCMD / USB_USBCMD_RS are the run/stop bit the core itself sets in
// usb_init() (usb.c, imxrt.h).  If the host does not configure the device
// within 10 s, reboot (SCB_AIRCR, as in startup.c).
static void reconnect(bool zero_alt)
{
	usbMIDI.send_now();
	delay(100);
	USB1_USBCMD &= ~USB_USBCMD_RS;
	delay(1000);
	race_wanted = zero_alt ? RACE_AFTER : RACE_INSIDE;
	race_result = RACE_NONE;
	primed = 0;
	const uint32_t before = configurations;
	alt_at_reconfig = 0xFF;
	USB1_USBCMD |= USB_USBCMD_RS;
	elapsedMillis waited;
	while (configurations == before) {
		if (waited > 10000) SCB_AIRCR = 0x05FA0004;
	}
	alt_at_reconfig = alt_in_handler;
	at_zero = 0; // whatever loop() last saw was before the detach
	reconnects++;
}

static void race(void)
{
	if (!race_wanted) return;
	if (!usb_configuration || usbMIDI2.altSetting() != 0) {
		at_zero = 0;
		return;
	}
	if (at_zero < RACE_DELAY_MS) return;
	const uint32_t wanted = race_wanted;
	race_wanted = 0;
	usbMIDI.sendNoteOn(60, 100, 1);
	usbMIDI.sendNoteOn(60, 100, 1);
	in_third_write = wanted == RACE_INSIDE;
	usbMIDI.sendNoteOn(60, 100, 1);
	in_third_write = false;
	if (wanted == RACE_AFTER) wait_for_switch(RACE_AFTER);
	if (race_result == wanted) primed |= (uint32_t)peek() << 8;
}

static void report_log(void)
{
	while (raw_reported < raw_count) send_status(ID_RAW_WORD, raw_words[raw_reported++]);
}

static void report_state(void)
{
	const uint32_t alt = usbMIDI2.altSetting();
	send_status(ID_ALT, alt);
	send_status(ID_GROUPS, MIDI2_NUM_GROUPS);
	send_status(ID_SENT, sent);
	send_status(ID_DROPPED, dropped);
	send_status(ID_RECONNECTS, reconnects);
	send_status(ID_ALT_AT_RECONFIG, alt_at_reconfig);
	send_status(ID_PRIMED, primed);
	send_status(ID_RACE, race_result);
	send_status(ID_LATER, requests - requests_at_end);
	send_status(ID_VEL_OK, vel_ok);
	send_status(ID_VEL_BAD, vel_bad);
	send_status(ID_ARMS, arms);
	for (uint8_t i = 0; i * 4 < sizeof(build_id); i++) {
		uint32_t word = 0;
		for (uint8_t j = 0; j < 4; j++) {
			const size_t at = i * 4 + j;
			word = (word << 8) | (at < sizeof(build_id) ? (uint8_t)build_id[at] : 0);
		}
		send_status(ID_BUILD + i, word);
	}
	Serial.println(build_id);
	for (uint8_t t = 0; t < 16; t++) {
		if (rx_by_type[t]) send_status(ID_RX_TYPE + t, rx_by_type[t]);
	}
	Serial.printf("alive t=%lu alt=%lu groups=%u sent=%lu dropped=%lu reconnects=%lu alt_at_reconfig=%lu vel_ok=%lu vel_bad=%lu\n",
		(unsigned long)millis(), (unsigned long)alt, MIDI2_NUM_GROUPS,
		(unsigned long)sent, (unsigned long)dropped, (unsigned long)reconnects,
		(unsigned long)alt_at_reconfig, (unsigned long)vel_ok, (unsigned long)vel_bad);
}

void setup()
{
	Serial.begin(115200);
#if defined(PROBE_USBMIDI2_SYMBOL)
	// Takes the address of the object, which forces the linker to find it.
	usb_midi2_class *volatile probe = &usbMIDI2;
	(void)probe;
#endif
}

void loop()
{
	static elapsedMillis since_report;

	read_input();
	report_log();
	race();
	if (pending_command) {
		const bool zero_alt = pending_command == 0x5A;
		pending_command = 0;
		reconnect(zero_alt);
		since_report = 0;
	}
	if (since_report >= 1000) {
		since_report = 0;
		send_notes();
		report_state();
		usbMIDI.send_now();
	}
}
