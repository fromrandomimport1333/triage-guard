// ECG acquisition for ESP32 + AD8232. Sends 25 samples (100 ms at 250 Hz) per line over Serial.
// Protocol (see src/ecg_sim/hardware.py):  E,<seq>,<dev_ms>,<lead_off>,<n>,<s1>,...,<sn>*<CRC8 hex>\n
// Wiring: AD8232 OUTPUT -> GPIO34 (ADC1, safe with Wi-Fi), LO+ -> GPIO32, LO- -> GPIO33, 3.3V, GND.
// SAFETY: hobby-grade, NOT a medical device. Power the laptop from its battery (unplugged) while electrodes
// touch a person. Only use with the volunteer's consent.

#include <Arduino.h>

// BEGIN-PROTOCOL (plain C: the test suite compiles and runs exactly this block against the Python code)
#include <stdint.h>
#include <stdio.h>
#include <stddef.h>

static uint8_t crc8(const uint8_t *d, size_t n) {
  uint8_t c = 0;
  for (size_t i = 0; i < n; i++) {
    c ^= d[i];
    for (int b = 0; b < 8; b++) c = (c & 0x80) ? (uint8_t)((c << 1) ^ 0x07) : (uint8_t)(c << 1);
  }
  return c;
}

// Writes the full line including '\n' into out; returns its length.
static int format_line(char *out, size_t cap, uint16_t seq, uint32_t dev_ms, int lead_off,
                       const uint16_t *s, int n) {
  int len = snprintf(out, cap, "E,%u,%lu,%d,%d", (unsigned)seq, (unsigned long)dev_ms, lead_off ? 1 : 0, n);
  for (int i = 0; i < n; i++) len += snprintf(out + len, cap - len, ",%u", (unsigned)s[i]);
  uint8_t c = crc8((const uint8_t *)out, (size_t)len);
  len += snprintf(out + len, cap - len, "*%02X\n", (unsigned)c);
  return len;
}
// END-PROTOCOL

const int PIN_ECG = 34, PIN_LO_PLUS = 32, PIN_LO_MINUS = 33;
const int FS = 250, BATCH = 25;
uint16_t seqNo = 0, buf[BATCH];
int idx = 0;
uint32_t nextUs;

void setup() {
  Serial.begin(115200);
  pinMode(PIN_LO_PLUS, INPUT);
  pinMode(PIN_LO_MINUS, INPUT);
  analogReadResolution(12);
  nextUs = micros();
}

void loop() {
  if ((int32_t)(micros() - nextUs) < 0) return;      // fixed 250 Hz sampling grid, no drift
  nextUs += 1000000UL / FS;
  buf[idx++] = analogRead(PIN_ECG);
  if (idx == BATCH) {
    int lo = digitalRead(PIN_LO_PLUS) || digitalRead(PIN_LO_MINUS);   // either electrode off
    char line[320];
    int n = format_line(line, sizeof(line), seqNo++, millis(), lo, buf, BATCH);
    Serial.write((const uint8_t *)line, n);
    idx = 0;
  }
}
