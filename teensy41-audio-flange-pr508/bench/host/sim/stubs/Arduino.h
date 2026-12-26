// Host stand-in, only what src/main.cpp and effect_flange.cpp use.
#pragma once
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
typedef bool boolean;
void host_interrupt_point();  // defined in AudioStream.h
struct HostSerial {
  const char *input = "RUN\n";
  void begin(long) {}
  int available() { return (int)strlen(input); }
  int read() { return *input ? *input++ : -1; }
  // Accepts at most 61 bytes at a time, and nothing one call in seven, like a
  // slow host, to exercise the retry loop of the sketch.
  size_t write(const uint8_t *data, size_t size) {
    static unsigned calls = 0;
    host_interrupt_point();
    if (++calls % 7 == 0) return 0;
    return fwrite(data, 1, size < 61 ? size : 61, stdout);
  }
  void print(const char *s) { fputs(s, stdout); }
  void print(int v) { printf("%d", v); }
  void print(double v, int d = 2) { printf("%.*f", d, v); }
  void println(const char *s) { puts(s); }
  void println(int v) { printf("%d\n", v); }
  void send_now() {}
};
inline HostSerial Serial;
inline uint32_t millis() { return (uint32_t)(clock() * 1000 / CLOCKS_PER_SEC); }
inline void yield() {}
