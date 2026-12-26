// Host stand-in for the Teensy AudioStream: one output, one block at a time,
// with the same update scheduling rules as cores/teensy4/AudioStream.cpp:
// AudioMemory() starts an update timer unless update_setup() was called first,
// and the timer only reaches the objects while the interrupt is enabled.
// With SIM_AUDIO_ISR set in the environment, an update is fired now and then
// during serial output whatever the sketch did (known bad case).
#pragma once
#include <Arduino.h>
#include <stdlib.h>
#define AUDIO_BLOCK_SAMPLES 128
#define AUDIO_SAMPLE_RATE_EXACT 44100.0f
#define IRQ_SOFTWARE 0
struct audio_block_t { int refs; int16_t data[AUDIO_BLOCK_SAMPLES]; };
class AudioStream;
struct HostAudio {
  AudioStream *first = NULL;
  bool scheduled = false;
  bool irq_enabled = false;
  bool timer = false;
};
inline HostAudio host_audio;
#define NVIC_IS_ENABLED(n) (host_audio.irq_enabled)
class AudioStream {
public:
  AudioStream(unsigned char, audio_block_t **q) : queue(q) {
    if (q) q[0] = NULL;
    AudioStream **p = &host_audio.first;
    while (*p) p = &(*p)->next;
    *p = this;
  }
  virtual void update(void) = 0;
  AudioStream *dest = NULL;
  AudioStream *next = NULL;
  static void initialize_memory() {
    if (!host_audio.scheduled) {
      host_audio.timer = true;
      update_setup();
    }
  }
protected:
  static bool update_setup() {
    if (host_audio.scheduled) return false;
    host_audio.scheduled = host_audio.irq_enabled = true;
    return true;
  }
  static void update_stop() { host_audio.scheduled = host_audio.irq_enabled = false; }
  static audio_block_t *allocate() { return new audio_block_t{1, {0}}; }
  static void release(audio_block_t *b) { if (--b->refs == 0) delete b; }
  void transmit(audio_block_t *b, unsigned char = 0) {
    if (dest && !dest->queue[0]) { dest->queue[0] = b; b->refs++; }
  }
  audio_block_t *take() { audio_block_t *b = queue[0]; queue[0] = NULL; return b; }
  audio_block_t *receiveReadOnly(unsigned = 0) { return take(); }
  audio_block_t *receiveWritable(unsigned = 0) { return take(); }
private:
  audio_block_t **queue;
};
inline void host_interrupt_point() {
  static unsigned calls = 0;
  if (++calls % 500) return;
  if ((host_audio.timer && host_audio.irq_enabled) || getenv("SIM_AUDIO_ISR"))
    for (AudioStream *p = host_audio.first; p; p = p->next) p->update();
}
struct AudioConnection {
  AudioConnection(AudioStream &s, int, AudioStream &d, int) { s.dest = &d; }
};
#define AudioMemory(n) ((void)(n), AudioStream::initialize_memory())
