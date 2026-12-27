// USB audio bench for PaulStoffregen/cores PR #803 on a Teensy 4.1, built for
// USB_MIDI2_AUDIO_SERIAL and, as a control, for the stock
// USB_MIDI_AUDIO_SERIAL. Both report PID 0x048A: the AUDID line tells which
// one is running.
//
// Pins driven: the two MQS outputs only, both claimed by
// AudioOutputMQS::begin(): pin 12 (left) and pin 10 (right). No other pin
// is configured or written by this sketch.
//
// Host to board: the received audio is measured and copied to MQS.
// Board to host: one sine per channel, 440 Hz left and 880 Hz right.
// One "AUD" line per second on Serial reports the interval just ended.
#include <Arduino.h>
#include <Audio.h>

#if !defined(AUDIO_INTERFACE)
#error "Build with a USB type that has an audio interface"
#endif

#if !defined(BENCH_ENV) || !defined(BENCH_CORE_SHA)
#error "BENCH_ENV and BENCH_CORE_SHA come from scripts/use_pr_core.py"
#endif

// Defined in usb_audio.cpp, not declared in usb_audio.h.
extern volatile uint32_t usb_audio_underrun_count;
extern volatile uint32_t usb_audio_overrun_count;

static const float TX_LEFT_HZ = 440.0f;
static const float TX_RIGHT_HZ = 880.0f;
static const float TX_AMPLITUDE = 0.5f; // of full scale
// Below this RMS no frequency is reported.
static const float SILENCE_RMS = 0.001f;

// Counts the audio updates and those that brought a block, which tells a
// silent stream (blocks of zeros) from no stream (no block at all).
class BlockCounter : public AudioStream
{
public:
	BlockCounter(void) : AudioStream(1, queue), updates(0), blocks(0) {}
	virtual void update(void)
	{
		updates++;
		audio_block_t *block = receiveReadOnly();
		if (!block) return;
		blocks++;
		release(block);
	}
	// Returns and clears both counters.
	void take(uint32_t &n_updates, uint32_t &n_blocks)
	{
		__disable_irq();
		n_updates = updates;
		n_blocks = blocks;
		updates = 0;
		blocks = 0;
		__enable_irq();
	}
private:
	audio_block_t *queue[1];
	volatile uint32_t updates;
	volatile uint32_t blocks;
};

// Objects are updated in the order of their construction: sources first.
static AudioInputUSB usb_in;
static AudioSynthWaveformSine sine_left;
static AudioSynthWaveformSine sine_right;
static BlockCounter count_left;
static BlockCounter count_right;
static AudioAnalyzePeak peak_left;
static AudioAnalyzePeak peak_right;
static AudioAnalyzeRMS rms_left;
static AudioAnalyzeRMS rms_right;
static AudioAnalyzeNoteFrequency freq_left;
static AudioAnalyzeNoteFrequency freq_right;
static AudioOutputUSB usb_out;
static AudioOutputMQS mqs_out; // its DMA interrupt clocks the audio updates

static AudioConnection c1(usb_in, 0, count_left, 0);
static AudioConnection c2(usb_in, 1, count_right, 0);
static AudioConnection c3(usb_in, 0, peak_left, 0);
static AudioConnection c4(usb_in, 1, peak_right, 0);
static AudioConnection c5(usb_in, 0, rms_left, 0);
static AudioConnection c6(usb_in, 1, rms_right, 0);
static AudioConnection c7(usb_in, 0, freq_left, 0);
static AudioConnection c8(usb_in, 1, freq_right, 0);
static AudioConnection c9(usb_in, 0, mqs_out, 0);
static AudioConnection c10(usb_in, 1, mqs_out, 1);
static AudioConnection c11(sine_left, 0, usb_out, 0);
static AudioConnection c12(sine_right, 0, usb_out, 1);

struct Level {
	float peak;
	float rms;
	float hz; // 0: none detected
};

// Reads (and so resets) the analyzers of one channel. read() of the library
// analyzers is only meaningful after available().
static Level measure(AudioAnalyzePeak &peak, AudioAnalyzeRMS &rms,
	AudioAnalyzeNoteFrequency &freq, uint32_t blocks)
{
	Level level = {0.0f, 0.0f, 0.0f};
	if (peak.available()) level.peak = peak.read();
	if (rms.available()) level.rms = rms.read();
	if (freq.available()) level.hz = freq.read();
	if (!blocks) level.peak = level.rms = 0.0f;
	if (level.rms < SILENCE_RMS) level.hz = 0.0f;
	return level;
}

static void print_identity(void)
{
	Serial.printf("AUDID env=%s core=%s built=\"%s %s\" fs=%.0f txL_hz=%.0f txR_hz=%.0f tx_amp=%.2f\n",
		BENCH_ENV, BENCH_CORE_SHA, __DATE__, __TIME__, AUDIO_SAMPLE_RATE_EXACT,
		TX_LEFT_HZ, TX_RIGHT_HZ, TX_AMPLITUDE);
}

// The core counters only grow, until usb_audio_configure() zeroes them.
static uint32_t since_last(uint32_t now, uint32_t &last)
{
	const uint32_t delta = now >= last ? now - last : now;
	last = now;
	return delta;
}

static void report(void)
{
	static uint32_t last_underruns, last_overruns;
	uint32_t updates_left, blocks_left, updates_right, blocks_right;

	count_left.take(updates_left, blocks_left);
	count_right.take(updates_right, blocks_right);
	const Level left = measure(peak_left, rms_left, freq_left, blocks_left);
	const Level right = measure(peak_right, rms_right, freq_right, blocks_right);
	const uint32_t underruns = since_last(usb_audio_underrun_count, last_underruns);
	const uint32_t overruns = since_last(usb_audio_overrun_count, last_overruns);

	Serial.printf("AUD t=%lu rx_alt=%u tx_alt=%u graph_updates=%lu usb_in_updates=%lu rxR_blocks=%lu",
		(unsigned long)millis(), usb_audio_receive_setting, usb_audio_transmit_setting,
		(unsigned long)updates_left, (unsigned long)blocks_left,
		(unsigned long)blocks_right);
	Serial.printf(" rxL_peak=%.4f rxL_rms=%.4f rxL_hz=%.1f rxR_peak=%.4f rxR_rms=%.4f rxR_hz=%.1f",
		left.peak, left.rms, left.hz, right.peak, right.rms, right.hz);
	// underruns also grows while the host is not streaming.
	Serial.printf(" underruns=%lu overruns=%lu usb_vol=%.3f mem_max=%u\n",
		(unsigned long)underruns, (unsigned long)overruns, usb_in.volume(),
		AudioMemoryUsageMax());
}

void setup()
{
	Serial.begin(115200);
	// Each frequency analyzer holds up to 24 blocks.
	AudioMemory(120);
	freq_left.begin(0.15f);
	freq_right.begin(0.15f);
	sine_left.frequency(TX_LEFT_HZ);
	sine_left.amplitude(TX_AMPLITUDE);
	sine_right.frequency(TX_RIGHT_HZ);
	sine_right.amplitude(TX_AMPLITUDE);
}

void loop()
{
	static elapsedMillis since_report;
	static uint32_t reports;

	if (since_report >= 1000) {
		since_report -= 1000;
		// Repeated, since the host may open the port long after boot.
		if (reports++ % 5 == 0) print_identity();
		report();
	}
}
