// Deterministic test bench for AudioEffectFlange on a Teensy 4.1.
//
// No audio hardware is needed and the sketch drives no I/O pin. The three
// update() functions are called by hand, one block at a time.
//
// AudioMemory() would normally start an IntervalTimer calling update_all()
// when no I/O object has claimed the update. To prevent that, the sketch
// claims the update before AudioMemory() and then disables the audio
// software interrupt. The order matters. ENDCASE reports how many times the
// source ran, so a stray update would be visible in the capture.
//
// Send "RUN\n" on USB serial. The sketch prints:
//   BENCH flange 2 variant=.. sha=.. hw=.. block=.. fs=.. audio_irq=.. sinsum=..
//   CASE name=.. api=.. dlen=.. offset=.. depth=.. rate=.. blocks=.. canary=..
//        begin=.. voices=..          (one line)
//   D <16 output samples>
//   ENDCASE name=.. samples=.. updates=.. canary_ok=.. lost=..
//   END cases=.. tx_dropped=..

#include <Arduino.h>
#include <AudioStream.h>
#include <arm_math.h>
#include <stdarg.h>
#include <string.h>
#include "effect_flange.h"

static const int GUARD = 1024;
static const int LINE_MAX_LEN = 1536;
static const uint32_t TX_GIVE_UP_MS = 10000;

// One flat array: the delay line starts at storage + GUARD, so a read below
// the delay line is still inside the array and returns the sentinel value.
static int16_t storage[GUARD + LINE_MAX_LEN + GUARD];
static int16_t *const delayLine = storage + GUARD;

// Pseudo-random input in [-8192, 8191], reproduced by host/reference.py.
class NoiseSource : public AudioStream {
public:
  NoiseSource() : AudioStream(0, NULL) {}
  // Public access to the protected update scheduling functions.
  static bool claimUpdates() { return update_setup(); }
  static void stopUpdates() { update_stop(); }
  void seed(uint32_t s) { state = s; calls = 0; }
  virtual void update(void) {
    calls++;
    audio_block_t *block = allocate();
    if (!block) return;
    for (int i = 0; i < AUDIO_BLOCK_SAMPLES; i++) {
      state ^= state << 13;
      state ^= state >> 17;
      state ^= state << 5;
      block->data[i] = (int16_t)((int)((state >> 16) & 0x3fff) - 8192);
    }
    transmit(block);
    release(block);
  }
  volatile uint32_t calls = 0;
private:
  uint32_t state = 1;
};

class CaptureSink : public AudioStream {
public:
  CaptureSink() : AudioStream(1, queue) {}
  int16_t data[AUDIO_BLOCK_SAMPLES];
  bool full = false;
  virtual void update(void) {
    audio_block_t *block = receiveReadOnly(0);
    full = false;
    if (!block) return;
    memcpy(data, block->data, sizeof(data));
    release(block);
    full = true;
  }
private:
  audio_block_t *queue[1];
};

static NoiseSource source;
static AudioEffectFlange flange;
static CaptureSink sink;
static AudioConnection c1(source, 0, flange, 0);
static AudioConnection c2(flange, 0, sink, 0);
static bool updatesClaimed = false;

enum Api { VIA_BEGIN, VIA_VOICES };

struct TestCase {
  const char *name;
  Api api;
  int dlen;        // total samples passed to begin(); the effect uses dlen / 2
  int offset;
  int depth;
  float rate;      // LFO frequency in Hz
  int blocks;
  int16_t canary;  // value of every sample outside the active delay line
};

static const int16_t POS = 0x7000;
static const int16_t NEG = -0x7000;

// Must match CASES in host/reference.py.
static const TestCase CASES[] = {
  { "passthru",          VIA_BEGIN,   512,    0,   0,  0.0f,     32, POS },
  { "passthru_depth",    VIA_VOICES,  512,    0, 100, 17.0f,     32, POS },
  { "static",            VIA_BEGIN,   512,  100,  50,  0.0f,     32, POS },
  { "depth0",            VIA_BEGIN,   512,  100,   0, 17.0f,     32, POS },
  { "inbounds",          VIA_VOICES,  512,  128,  60, 17.0f,     32, POS },
  { "oob_begin",         VIA_BEGIN,   512,  200, 100, 17.0f,     32, POS },
  { "oob_begin_neg",     VIA_BEGIN,   512,  200, 100, 17.0f,     32, NEG },
  { "oob_voices",        VIA_VOICES,  512,  200, 100, 17.0f,     32, POS },
  { "oob_voices_neg",    VIA_VOICES,  512,  200, 100, 17.0f,     32, NEG },
  { "negdepth",          VIA_VOICES,  512,   20, -50, 17.0f,     32, POS },
  // examples/Effects/Flange settings, at 17 Hz and at the sketch's 0.5 Hz
  { "example_begin",     VIA_BEGIN,   768,  192, 192, 17.0f,     32, POS },
  { "example_voices",    VIA_VOICES,  768,  192, 192, 17.0f,     32, POS },
  { "example05_begin",   VIA_BEGIN,   768,  192, 192,  0.5f,    192, POS },
  { "example05_voices",  VIA_VOICES,  768,  192, 192,  0.5f,    192, POS },
  // the two settings suggested in gui/index.html
  { "doc_short_begin",   VIA_BEGIN,   256,  128,  64,  3.0f,     32, POS },
  { "doc_short_voices",  VIA_VOICES,  256,  128,  64,  3.0f,     32, POS },
  { "doc_long_begin",    VIA_BEGIN,  1536, 1152, 192,  0.0625f,  64, POS },
  { "doc_long_voices",   VIA_VOICES, 1536, 1152, 192,  0.0625f,  64, POS },
};
static const int NCASES = sizeof(CASES) / sizeof(CASES[0]);

// Serial output without silent loss: the core drops data after 120 ms when
// the host is slow, so retry until everything is accepted.
static uint32_t txDropped = 0;

static void emit(const char *fmt, ...) {
  char buf[200];
  va_list args;
  va_start(args, fmt);
  int len = vsnprintf(buf, sizeof(buf), fmt, args);
  va_end(args);
  if (len < 0 || len >= (int)sizeof(buf)) {
    txDropped++;
    return;
  }
  int sent = 0;
  uint32_t lastProgress = millis();
  while (sent < len) {
    size_t n = Serial.write((const uint8_t *)buf + sent, len - sent);
    if (n > 0) {
      sent += (int)n;
      lastProgress = millis();
    } else if (millis() - lastProgress > TX_GIVE_UP_MS) {
      txDropped++;
      return;
    }
    yield();
  }
}

// Fingerprint of the on-board sine, so the host can check its own copy.
static uint32_t sineSum(void) {
  uint32_t h = 2166136261u;  // FNV-1a over 16-bit words
  for (int32_t x = 0; x < 32768; x++) {
    h ^= (uint16_t)arm_sin_q15((q15_t)x);
    h *= 16777619u;
  }
  return h;
}

// Nothing outside the active delay line may have been written.
static bool canaryIntact(int used, int16_t canary) {
  for (int i = 0; i < GUARD + LINE_MAX_LEN + GUARD; i++) {
    if (i >= GUARD && i < GUARD + used) continue;
    if (storage[i] != canary) return false;
  }
  return true;
}

static void runCase(const TestCase &t) {
  const int used = t.dlen / 2;
  if (t.dlen > LINE_MAX_LEN || used <= 0) {
    emit("ERROR bad dlen in case %s\n", t.name);
    return;
  }
  for (int i = 0; i < GUARD + LINE_MAX_LEN + GUARD; i++) storage[i] = t.canary;
  for (int i = 0; i < used; i++) delayLine[i] = 0;

  bool beginOk;
  int voicesOk = -1;  // -1: voices() not called
  if (t.api == VIA_BEGIN) {
    beginOk = flange.begin(delayLine, t.dlen, t.offset, t.depth, t.rate);
  } else {
    beginOk = flange.begin(delayLine, t.dlen, FLANGE_DELAY_PASSTHRU, 0, 0.0f);
    voicesOk = flange.voices(t.offset, t.depth, t.rate);
  }
  source.seed(0x12345678u);

  emit("CASE name=%s api=%s dlen=%d offset=%d depth=%d rate=%.4f blocks=%d canary=%d begin=%d voices=%d\n",
       t.name, t.api == VIA_BEGIN ? "begin" : "voices", t.dlen, t.offset,
       t.depth, (double)t.rate, t.blocks, (int)t.canary, beginOk ? 1 : 0,
       voicesOk);
  int samples = 0;
  int lost = 0;
  for (int b = 0; b < t.blocks; b++) {
    source.update();
    flange.update();
    sink.update();
    if (!sink.full) {
      lost++;
      continue;
    }
    for (int i = 0; i + 16 <= AUDIO_BLOCK_SAMPLES; i += 16) {
      const int16_t *d = sink.data + i;
      emit("D %d %d %d %d %d %d %d %d %d %d %d %d %d %d %d %d\n",
           d[0], d[1], d[2], d[3], d[4], d[5], d[6], d[7],
           d[8], d[9], d[10], d[11], d[12], d[13], d[14], d[15]);
      samples += 16;
    }
  }
  emit("ENDCASE name=%s samples=%d updates=%lu canary_ok=%d lost=%d\n",
       t.name, samples, (unsigned long)source.calls,
       canaryIntact(used, t.canary) ? 1 : 0, lost);
}

static void runAll(void) {
#ifdef ARDUINO_TEENSY41
  const char *hw = "teensy41";
#else
  const char *hw = "hostsim";
#endif
  txDropped = 0;
  emit("BENCH flange 2 variant=%s sha=%s hw=%s block=%d fs=%.1f audio_irq=%d sinsum=%08lx\n",
       BENCH_VARIANT, BENCH_SHA, hw, AUDIO_BLOCK_SAMPLES,
       (double)AUDIO_SAMPLE_RATE_EXACT,
       (!updatesClaimed || NVIC_IS_ENABLED(IRQ_SOFTWARE)) ? 1 : 0,
       (unsigned long)sineSum());
  for (int i = 0; i < NCASES; i++) runCase(CASES[i]);
  emit("END cases=%d tx_dropped=%lu\n", NCASES, (unsigned long)txDropped);
  Serial.send_now();
}

void setup() {
  // Claim first, so that AudioMemory() creates no update timer; then switch
  // the audio interrupt off. USB interrupts stay enabled.
  updatesClaimed = NoiseSource::claimUpdates();
  AudioMemory(8);
  NoiseSource::stopUpdates();
  Serial.begin(115200);  // USB serial, the baud rate is ignored
}

void loop() {
  static char cmd[8];
  static unsigned len = 0;
  while (Serial.available() > 0) {
    char c = (char)Serial.read();
    if (c == '\r' || c == '\n') {
      cmd[len] = '\0';
      if (strcmp(cmd, "RUN") == 0) runAll();
      len = 0;
    } else if (len < sizeof(cmd) - 1) {
      cmd[len++] = c;
    } else {
      len = 0;
    }
  }
}
