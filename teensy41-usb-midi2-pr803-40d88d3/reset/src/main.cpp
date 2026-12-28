// Bench sketch for PaulStoffregen/cores PR #803 on a Teensy 4.1, with a
// trace of the control requests received on endpoint 0. Drives no pin.
// Built here on the unmodified core: no SETUP is recorded, only the two values
// read around the reset are used.
// Derived from ../bench/src/main.cpp: same commands, same MIDI behaviour.
// The additions are the calls to trace_event() and the trace dump.
//
// Unlike ../bench, nothing is sent on the sketch's own initiative while the
// alternate setting is 0: MIDI 1.0 packets queued then reach the host after it
// selects alternate 1 and can shift its UMP stream, which hides status
// messages from the host tool.
//
// Once per second it sends a note on/off on every group and reports its
// state as short SysEx messages, so that every USB type, with or without a
// CDC serial port, can be read over MIDI (the same text also goes to Serial).
// It echoes channel voice messages only; everything else is counted and
// logged back to the host, never answered.
//
// Two core functions are intercepted with the linker option --wrap (see
// scripts/use_pr_core.py): the words that the PR's UMP reader pulls from the
// endpoint, and the configuration handler. The SETUP packets and bus resets
// come from the hooks that usb-trace.diff adds to usb.c.
//
// The trace is replayed as status messages with ids 0x50..0x59, only after
// TRACE_QUIET_MS without any new trace record, so nothing of it is sent
// around a re-attach. The whole buffer is repeated every TRACE_REPEAT_MS
// while the bus stays quiet. A new record aborts the pass in progress.
//
// Status message, payload of one SysEx: 7D id part s2 s1 s0, where the
// three septets carry 16 bits and part 1 (high half) precedes part 0.
// Commands from the host: 7D 7F 52 43 re-enumerates the device with the
// firmware running; 7D 7F 52 5A does the same but first zeroes the
// alternate setting (control case for the measurement); 7D 7F 4C 47 opens
// a 2 s window in which received messages are logged and nothing is echoed.
#include <Arduino.h>
#include <usb_midi2.h>
#include "trace.h"

#if !defined(MIDI2_HAS_DESCRIPTORS)
#error "Build with one of the USB_MIDI2* USB types"
#endif

#if !defined(BENCH_ENV) || !defined(BENCH_CORE_SHA)
#error "BENCH_ENV and BENCH_CORE_SHA come from scripts/use_pr_core.py"
#endif

// Tells the arduino-cli build of this sketch from the PlatformIO one.
#ifdef ARDUINO_CLI_BUILD
#define BENCH_BUILDER " ard"
#else
#define BENCH_BUILDER ""
#endif

// Reported to the host and searched in the .hex by the report.
static const char build_id[] =
	"BENCHID|" BENCH_ENV "|" BENCH_CORE_SHA "|" __DATE__ " " __TIME__ " trace" BENCH_BUILDER;
static_assert(sizeof(build_id) <= 64, "build id does not fit ids 0x30..0x3F");

enum {
	ID_ALT = 0x01, ID_GROUPS = 0x02, ID_SENT = 0x03, ID_DROPPED = 0x04,
	ID_RECONNECTS = 0x06, ID_ALT_AT_RECONFIG = 0x07,
	ID_ALT_AFTER_CONFIG = 0x08, ID_ALT0_CALLS = 0x0C, ID_ALT0_NONZERO = 0x0D,
	ID_VEL_OK = 0x09, ID_VEL_BAD = 0x0A,
	ID_ARMS = 0x0B,
	ID_RX_TYPE = 0x10, // 0x10..0x1F, one counter per UMP message type
	ID_LOG_COUNT = 0x20, ID_LOG_WORD = 0x21, ID_RAW_WORD = 0x22,
	ID_BUILD = 0x30, // 0x30..0x3F, the build id, 4 characters each
	// one pass of the trace dump
	ID_TR_TOTAL = 0x50, ID_TR_LOST = 0x51, ID_TR_FIRST = 0x52, ID_TR_ALT = 0x53,
	ID_TR_SEQ = 0x54, ID_TR_TIME = 0x55, ID_TR_WORD1 = 0x56, ID_TR_WORD2 = 0x57,
	ID_TR_META = 0x58, ID_TR_END = 0x59
};

static const uint32_t TRACE_QUIET_MS = 30000;
static const uint32_t TRACE_REPEAT_MS = 10000;
static const uint32_t TRACE_PACE_US = 1000; // one record at most per period

extern "C" volatile uint8_t usb_configuration;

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

static volatile uint32_t configurations;
static volatile uint8_t alt_in_handler;
// The core resets the alternate setting in SET_CONFIGURATION with a second
// call, usb_midi2_configure(0), after usb_midi_configure(). Both values are
// taken in that one interrupt, for the first configuration after an attach.
static volatile uint8_t alt_after_config = 0xFF; // 0xFF: not measured
static volatile bool in_configuration, latched;
static uint32_t alt0_calls, alt0_nonzero;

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
	if (!latched) alt_in_handler = usb_midi2_alt_setting;
	in_configuration = true;
	configurations++;
}

// SET_INTERFACE also ends here, but reaches usb_midi_configure() from inside
// usb_midi.c, which --wrap does not intercept: in_configuration stays false.
extern "C" void __real_usb_midi2_configure(uint8_t setting);
extern "C" void __wrap_usb_midi2_configure(uint8_t setting)
{
	__real_usb_midi2_configure(setting);
	if (in_configuration && !latched) {
		alt_after_config = usb_midi2_alt_setting;
		latched = true;
	}
	in_configuration = false;
}

static void send_ump(const uint32_t *words, uint8_t count)
{
	if (usbMIDI2.write(words, count) == count) sent++;
	else dropped++;
}

static void send_status_half(uint8_t id, uint8_t part, uint16_t half)
{
	const uint8_t s2 = half >> 14, s1 = (half >> 7) & 0x7F, s0 = half & 0x7F;
	if (usbMIDI2.altSetting() != 1) return;
	// Message type 3, complete SysEx7 packet with 6 data bytes
	const uint32_t words[2] = {
		0x30060000UL | (0x7DUL << 8) | id,
		((uint32_t)part << 24) | ((uint32_t)s2 << 16) | ((uint32_t)s1 << 8) | s0
	};
	send_ump(words, 2);
}

static void send_status(uint8_t id, uint32_t value)
{
	send_status_half(id, 1, value >> 16);
	send_status_half(id, 0, value & 0xFFFF);
}

static void send_notes(void)
{
	if (usbMIDI2.altSetting() != 1) return;
	for (uint8_t g = 0; g < MIDI2_NUM_GROUPS; g++) {
		const uint8_t note = 60 + g;
		// Message type 4: MIDI 2.0 channel voice, channel 1
		const uint32_t head = 0x40000000UL | ((uint32_t)g << 24) | ((uint32_t)note << 8);
		const uint32_t on[2] = {head | 0x00900000UL, VELOCITY16 << 16};
		const uint32_t off[2] = {head | 0x00800000UL, 0};
		send_ump(on, 2);
		send_ump(off, 2);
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
	trace_event(TRACE_DETACH, 0);
	USB1_USBCMD &= ~USB_USBCMD_RS;
	delay(1000);
	if (zero_alt) usb_midi2_alt_setting = 0;
	const uint32_t before = configurations;
	alt_at_reconfig = 0xFF;
	alt_after_config = 0xFF;
	latched = false;
	trace_event(TRACE_ATTACH, zero_alt);
	USB1_USBCMD |= USB_USBCMD_RS;
	elapsedMillis waited;
	while (configurations == before) {
		if (waited > 10000) SCB_AIRCR = 0x05FA0004;
	}
	alt_at_reconfig = alt_in_handler;
	reconnects++;
}

static void report_log(void)
{
	while (raw_reported < raw_count) send_status(ID_RAW_WORD, raw_words[raw_reported++]);
}

// At alternate 0 the core must return 0 from both UMP functions. Counted only
// if the setting is still 0 afterwards. With nothing received, read() would
// return 0 in any case: only write() tells the two core versions apart.
static void check_alt0_io(void)
{
	if (!usb_configuration || usbMIDI2.altSetting() != 0) return;
	const uint32_t clock = 0x10F80000;
	uint32_t words[4];
	uint8_t count = 0;
	const int wrote = usbMIDI2.write(&clock, 1);
	const int got = usbMIDI2.read(words, &count);
	if (usbMIDI2.altSetting() != 0) return;
	alt0_calls += 2;
	alt0_nonzero += (wrote != 0) + (got != 0);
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
	send_status(ID_ALT_AFTER_CONFIG, alt_after_config);
	send_status(ID_ALT0_CALLS, alt0_calls);
	send_status(ID_ALT0_NONZERO, alt0_nonzero);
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

// Sends at most one step of a pass per call, never waits for the next one.
static void dump_trace(void)
{
	static uint32_t seen, next_seq, end_seq, first_seq;
	static bool active, done_once;
	static elapsedMillis quiet, since_pass;
	static elapsedMicros pace;

	const uint32_t total = trace_total();
	if (total != seen) {
		seen = total;
		quiet = 0;
		active = false;
		done_once = false;
		return;
	}
	if (!usb_configuration || usbMIDI2.altSetting() != 1 || quiet < TRACE_QUIET_MS) return;
	if (!active && done_once && since_pass < TRACE_REPEAT_MS) return;
	if (pace < TRACE_PACE_US) return;
	pace = 0;

	// The dump is not counted in "sent" and "dropped", which the host tool
	// of the bench compares; a lost dump message shows as a hole in the pass.
	const uint32_t saved_sent = sent, saved_dropped = dropped;
	if (!active) {
		active = true;
		end_seq = total;
		first_seq = total > TRACE_CAPACITY ? total - TRACE_CAPACITY : 0;
		next_seq = first_seq;
		send_status(ID_TR_TOTAL, end_seq);
		send_status(ID_TR_LOST, first_seq);
		send_status(ID_TR_FIRST, first_seq);
		send_status(ID_TR_ALT, usbMIDI2.altSetting());
	} else if (next_seq != end_seq) {
		trace_record_t r;
		if (trace_get(next_seq, &r)) {
			send_status(ID_TR_SEQ, next_seq);
			send_status(ID_TR_TIME, r.t);
			send_status(ID_TR_WORD1, r.word1);
			send_status(ID_TR_WORD2, r.word2);
			send_status(ID_TR_META, r.meta);
		}
		next_seq++;
	} else {
		send_status(ID_TR_END, end_seq - first_seq);
		active = false;
		done_once = true;
		since_pass = 0;
	}
	usbMIDI.send_now();
	sent = saved_sent;
	dropped = saved_dropped;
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
	if (pending_command) {
		const bool zero_alt = pending_command == 0x5A;
		pending_command = 0;
		reconnect(zero_alt);
		since_report = 0;
	}
	if (since_report >= 1000) {
		since_report = 0;
		check_alt0_io();
		send_notes();
		report_state();
		usbMIDI.send_now();
	}
	dump_trace();
}
