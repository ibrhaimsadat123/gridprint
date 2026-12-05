// GridPrint Station, ESP32 firmware v2.2 (interrupt timing, exact power cuts, harmonics, Wi-Fi setup hotspot,
// remote updates): measures the grid frequency every second, timestamps it (GPS or internet time) and uploads
// it to the GridPrint server.
//
// Wiring (see the wiring sheet):
//   PC817 pin 4 (collector) -> D27 (GPIO27)      PC817 pin 3 (emitter) -> GND
//   transformer B (row 11) -> GND: the voltage-sense loop needs it
//   optional GPS: PPS -> D26, TXD -> RX2 (GPIO16), RXD -> TX2 (GPIO17), GND -> GND, VCC -> 3V3
//   voltage sense (harmonics): transformer A -> 30k (3 x 10k) -> e32; e32 -> 1k -> GND; C1 1uF e32(-) -> f32(+);
//     f32 -> 10k -> 3V3 and 10k -> GND (centres the wave at 1.65 V); f32 -> D34 (GPIO34)
//   optional status LEDs: D25 -> 330 ohm -> LED A -> GND,  D33 -> 330 ohm -> LED B -> GND
//     LED A (Wi-Fi):  steady = connected and uploading, slow blink = searching for Wi-Fi,
//                     double blink = Wi-Fi works but the server cannot be reached
//     LED B (setup):  off = normal, slow blink = setup hotspot open, steady = a phone is on the hotspot,
//                     fast flicker = firmware update downloading or installing (do not unplug)
//     (the board's own blue LED still blinks once a second while the grid is seen)
//     During a power cut (station on battery) both stay dark apart from a short flash every ~5 s.
//
// One line per second, the same format on every station:
//   unix_time,frequency_hz,pulses,avg_pulse_width_us,status,d2_low_pct
// plus, after every power cut longer than 100 ms, one line with its exact start and end:
//   #OUT,unix_time_of_last_cycle_before,unix_time_of_first_cycle_after
// plus, every 10 s, the shape of the mains wave from D34:
//   #HAR,unix_time,thd_pct,h2_pct,h3_pct,h4_pct,h5_pct,h6_pct,h7_pct,wave_mv_rms
// THD counts harmonics 2 to 15; h2..h7 are % of the 50 Hz part; wave_mv_rms is the 50 Hz part at D34.
// d2_low_pct = % of the second the sense pin was LOW: ~40 to 50 healthy, ~100 stuck LOW
// (sensor output fault), ~0 stuck HIGH (no mains reaching the sensor).
//
// How it works
//  - Measuring runs on core 1 and never waits for the network; uploading runs on core 0. A queue
//    between them absorbs slow uploads.
//  - Offline (no Wi-Fi or server): readings go to 10-minute files in flash in a compact binary form
//    (about a third the size of the text) and upload by themselves later; the server turns them back
//    into the same lines.
//  - Time: GPS to the microsecond when wired and locked, otherwise internet time (NTP). With GPS the
//    frequency is also measured against true GPS seconds, removing the ESP32 crystal's own error.
//
// Setup hotspot (change Wi-Fi or rename the station from any phone, no app):
//    press BOOT (or Wi-Fi fails for 45 s at a new place): the station opens a Wi-Fi network called
//    "GridPrint-<station>", password "gridprint" + BLE_PIN from secrets.h (e.g. gridprint4821).
//    Join it and the setup page opens by itself (or browse to 192.168.4.1). The station keeps measuring
//    and uploading over its normal Wi-Fi the whole time. The hotspot closes 5 minutes after the last
//    phone leaves, or once Wi-Fi works again.
//
// Remote firmware updates: upload a new .bin on the explorer's Admin page. Each station learns about it
// in the reply to its next upload, downloads it over HTTPS (station token), checks its MD5, installs it in
// the spare program slot and restarts. The new version is on trial until it uploads readings again; if it
// crashes three times on start, or cannot reach the server for 10 minutes while Wi-Fi works, the station
// switches back to the previous version by itself and never retries that version.
//
// Arduino IDE: ESP32 board package 4.x, Board "ESP32 Dev Module". partitions.csv in this folder (when
// present) gives two program slots for remote updates; the file in the sketch folder takes priority over
// the Partition Scheme menu. A new partitions.csv must be installed over USB once.
// For a remote update: Sketch > Export Compiled Binary, then upload gridprint_station_esp32.ino.bin
// (not the "merged" or "bootloader" file) on the Admin page. Raise FW_VERSION below every time.
// If an upload stalls at "Connecting...", hold the BOOT button until it starts writing.

#include <WiFi.h>
#include <HTTPClient.h>
#include <WiFiClientSecure.h>
#include <LittleFS.h>
#include <time.h>
#include <sys/time.h>
#include "esp_timer.h"
#include "driver/gpio.h"
#include "soc/gpio_reg.h"
#include <Preferences.h>
#include <WebServer.h>
#include <DNSServer.h>
#include <Update.h>
#include "esp_ota_ops.h"

// Firmware version. Raise it for every build you upload remotely: the server reads it out of the .bin
// (the FW_TAG text below) and offers the file to every station running a different version.
#define FW_VERSION "2.2.1"
__attribute__((used)) const char FW_TAG[] = "GRIDPRINT_FW=" FW_VERSION ";";

// Wi-Fi name and password, server address, station name, token and BLE_PIN (the setup PIN; see secrets.example.h).
// secrets.h is in .gitignore so none of it reaches GitHub.
#include "secrets.h"

// ---------------------------------------------------------------- settings saved on the chip
// Wi-Fi details and station name: from secrets.h, unless new ones were saved on the setup page.
// The setup page hands them to the network task, which applies them (wifiMux guards the hand-over).
Preferences prefs;
String wifiSsid, wifiPass;
char stationId[33];
portMUX_TYPE wifiMux = portMUX_INITIALIZER_UNLOCKED;
char pendSsid[33], pendPass[65], pendName[33];
volatile bool wifiPending = false, namePending = false;

// ---------------------------------------------------------------- setup hotspot state
const int BOOT_BTN = 0;                // the board's BOOT button (LOW while pressed)
const uint32_t PORTAL_IDLE_MS = 300000;  // hotspot closes 5 minutes after the last phone leaves
const uint32_t PORTAL_WIFI_WAIT_MS = 45000; // Wi-Fi down this long -> hotspot opens by itself
volatile bool portalOn = false;        // setup hotspot running
volatile int portalPhones = 0;         // phones joined to the hotspot
volatile bool otaBusy = false;         // a firmware update is downloading or installing (LED B flickers)

const int SENSE_PIN = 27;              // PC817 collector; uses the ESP32's internal pull-up
const int PPS_PIN   = 26;              // GPS pulse-per-second (optional)
const int GPS_RX    = 16;              // ESP32 receives on RX2 from the GPS's TXD
const int GPS_TX    = 17;
const int LED_PIN   = 2;               // blue LED on the board: blinks each second while the grid is seen
const int LED_WIFI  = 25;              // status LED A (optional)
const int LED_BT    = 33;              // status LED B (optional): setup hotspot / firmware update
const int WAVE_PIN  = 34;              // mains wave through the voltage divider (harmonics)
const int HARM_EVERY_S = 10;           // one harmonics measurement every 10 s

const int PACKET_SECONDS = 5;          // readings per live upload
const int OFFLINE_BATCH  = 30;         // readings collected in RAM before each flash write when offline
const int CHUNK_READINGS = 600;        // readings per offline file (10 minutes)
const int QUEUE_LEN      = 120;        // readings the queue can hold while the network is busy (2 min)

struct Reading {
  int64_t endUs;                       // esp_timer time at the end of the measured second
  double  unixT;                       // real time of that moment, 0 if not known yet
  float   freq;
  uint16_t n, width;
  uint8_t status, d2;                  // status: 0 OK, 1 GLITCH, 2 OUTAGE
};
const char* STATUS_NAME[] = {"OK", "GLITCH", "OUTAGE"};
QueueHandle_t queue;
QueueHandle_t cutQueue;                // exact power cuts (unix start, unix end) for the network task
struct Cut { int64_t a, b; };     // timer microseconds; turned into unix time once the clock is set
struct Harm { int64_t us; float thd, h[6], mv; };   // h[0..5] = 2nd..7th harmonic, % of the 50 Hz part
// harmonic sums (defined up here because the Arduino IDE declares every function at the top of the sketch)
const int HMAX = 15;                   // harmonics 1 to 15
struct HarmSums { float re[HMAX + 1], im[HMAX + 1], wr[HMAX + 1], wi[HMAX + 1]; double sum; int n; };
QueueHandle_t harmQueue;
volatile float liveThd = -1;           // latest THD for the setup page (-1 = none yet)
volatile float liveFreq = 0; volatile uint8_t liveStatus = 2; volatile double liveUnix = 0;

// ---------------------------------------------------------------- measurement (interrupt)
portMUX_TYPE mux = portMUX_INITIALIZER_UNLOCKED;
volatile int64_t lastFall = 0, firstFall = 0, lastCycle = 0, lowStart = -1, lowSum = 0;
volatile uint32_t nFalls = 0, widthSum = 0, nWidths = 0;
// v2 part 2: exact power interruptions. Any gap of more than 100 ms between grid cycles is a cut; the
// interrupt records the last cycle before it and the first cycle after it, to the microsecond.
const int64_t CUT_GAP_US = 100000;
volatile int64_t cutA[8], cutB[8];
volatile uint8_t cutHead = 0, cutTail = 0;

// v2: both interrupts are registered as IRAM interrupts (see setup), so they still run, on time, while
// the chip writes to flash. Everything they touch is in RAM: esp_timer_get_time() is an IRAM function
// and the pin is read straight from the GPIO input register.
void IRAM_ATTR onSense(void*) {
  int64_t t = esp_timer_get_time();
  bool low = ((REG_READ(GPIO_IN_REG) >> SENSE_PIN) & 1) == 0;
  portENTER_CRITICAL_ISR(&mux);
  if (low) {                           // optocoupler switched on: a new grid cycle starts
    if (lowStart < 0) lowStart = t;
    if (t - lastFall > 15000) {        // ignore bounce (one cycle is about 20000 us)
      if (lastFall != 0 && t - lastFall > CUT_GAP_US) {   // power is back after a cut: log it
        uint8_t nx = (cutHead + 1) & 7;
        if (nx != cutTail) { cutA[cutHead] = lastFall; cutB[cutHead] = t; cutHead = nx; }
      }
      if (nFalls == 0) firstFall = t;
      lastCycle = t; nFalls++; lastFall = t;
    }
  } else {                             // pulse ended
    if (lowStart >= 0) { lowSum += t - lowStart; lowStart = -1; }
    if (lastFall != 0 && t - lastFall < 20000) { widthSum += (uint32_t)(t - lastFall); nWidths++; }
  }
  portEXIT_CRITICAL_ISR(&mux);
}

// ---------------------------------------------------------------- GPS time (optional)
volatile int64_t ppsUs = 0, ppsPrevUs = 0;   // esp_timer time of the latest and previous PPS edges
volatile int gpsSats = 0;              // satellites used, from GGA sentences
volatile uint32_t lastNmeaMs = 0;      // when the GPS last sent any valid sentence (0 = never)
volatile int64_t ppsPeriodNs = 0;      // ESP32 nanoseconds in one true GPS second (smoothed); 0 = not known
double ppsPeriodUsEma = 0;             // working value, only touched by gpsTask
int64_t gpsBaseUs = 0; uint32_t gpsBaseUnix = 0; int64_t gpsFixUs = -100000000;

void IRAM_ATTR onPps(void*) { ppsPrevUs = ppsUs; ppsUs = esp_timer_get_time(); }

bool clockSet() { return time(nullptr) > 1700000000; }

long daysFromCivil(int y, unsigned m, unsigned d) {
  y -= m <= 2;
  long era = (y >= 0 ? y : y - 399) / 400;
  unsigned yoe = (unsigned)(y - era * 400);
  unsigned doy = (153 * (m > 2 ? m - 3 : m + 9) + 2) / 5 + d - 1;
  unsigned doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
  return era * 146097 + (long)doe - 719468;
}

int two(const char* p) { return (p[0] - '0') * 10 + (p[1] - '0'); }

// $GNRMC,hhmmss.ss,A,lat,N,lon,E,speed,course,ddmmyy,...*CS   (A = valid fix)
bool checksumOk(const char* s) {
  const char* star = strchr(s, '*'); if (s[0] != '$' || !star || strlen(star) < 3) return false;
  uint8_t cs = 0; for (const char* p = s + 1; p < star; p++) cs ^= (uint8_t)*p;
  return cs == (uint8_t)strtol(star + 1, nullptr, 16);
}

// $GNGGA,time,lat,N,lon,E,quality,satellites,...   -> satellites in use
void parseGGA(const char* s) {
  if (strlen(s) < 20 || strncmp(s + 3, "GGA", 3) != 0 || !checksumOk(s)) return;
  const char* p = s; int field = 0;
  while (*p && field < 7) { if (*p == ',') field++; p++; }
  if (field == 7) gpsSats = atoi(p);
}

bool parseRMC(const char* s, uint32_t& unixOut) {
  if (s[0] != '$' || strlen(s) < 20 || strncmp(s + 3, "RMC", 3) != 0) return false;
  const char* star = strchr(s, '*'); if (!star || strlen(star) < 3) return false;
  uint8_t cs = 0; for (const char* p = s + 1; p < star; p++) cs ^= (uint8_t)*p;
  if (cs != (uint8_t)strtol(star + 1, nullptr, 16)) return false;
  const char* f[12]; int k = 0; f[k++] = s;
  for (const char* p = s; *p && p < star && k < 12; p++) if (*p == ',') f[k++] = p + 1;
  if (k < 10 || f[2][0] != 'A' || f[1][0] == ',' || f[9][0] == ',') return false;
  int hh = two(f[1]), mi = two(f[1] + 2), ss = two(f[1] + 4);
  int dd = two(f[9]), mo = two(f[9] + 2), yy = two(f[9] + 4) + 2000;
  if (hh > 23 || mi > 59 || ss > 60 || dd < 1 || dd > 31 || mo < 1 || mo > 12) return false;
  unixOut = (uint32_t)daysFromCivil(yy, mo, dd) * 86400UL + hh * 3600UL + mi * 60UL + ss;
  return true;
}

void gpsTask(void*) {
  char line[100]; int len = 0;
  int64_t seenPps = 0;
  for (;;) {
    // clock calibration: how many ESP32 microseconds fit in one true GPS second
    int64_t p1 = ppsUs, p0 = ppsPrevUs;
    if (p1 != seenPps && p0 != 0) {
      seenPps = p1;
      int64_t d = p1 - p0;
      if (d > 999800 && d < 1000200) {                 // within 200 ppm: a real consecutive pulse
        ppsPeriodUsEma = ppsPeriodUsEma > 0 ? ppsPeriodUsEma * 0.95 + d * 0.05 : (double)d;
        int64_t ns = (int64_t)(ppsPeriodUsEma * 1000.0);
        portENTER_CRITICAL(&mux); ppsPeriodNs = ns; portEXIT_CRITICAL(&mux);
      }
    }
    while (Serial2.available()) {
      char c = Serial2.read();
      if (c == '\n' || c == '\r') {
        line[len] = 0;
        uint32_t u;
        if (len > 6 && checksumOk(line)) lastNmeaMs = millis();
        if (len > 0) parseGGA(line);
        if (len > 0 && parseRMC(line, u)) {
          int64_t now = esp_timer_get_time(), p = ppsUs;
          if (p != 0 && now - p < 950000) {      // this sentence describes the second that PPS edge started
            portENTER_CRITICAL(&mux); gpsBaseUs = p; gpsBaseUnix = u; gpsFixUs = now; portEXIT_CRITICAL(&mux);
            if (!clockSet()) {                     // no internet time yet: set the clock from GPS
              int64_t off = now - p;
              struct timeval tv = { (time_t)(u + off / 1000000), (suseconds_t)(off % 1000000) };
              settimeofday(&tv, nullptr);
            }
          }
        }
        len = 0;
      } else if (len < (int)sizeof(line) - 1) line[len++] = c;
    }
    vTaskDelay(pdMS_TO_TICKS(20));
  }
}

bool gpsLocked() { return esp_timer_get_time() - gpsFixUs < 3000000; }

// real time of an esp_timer moment: GPS if locked, else NTP, else 0 (unknown yet)
double unixAt(int64_t us) {
  if (gpsLocked()) {
    portENTER_CRITICAL(&mux); int64_t bUs = gpsBaseUs; uint32_t bUnix = gpsBaseUnix; portEXIT_CRITICAL(&mux);
    return bUnix + (us - bUs) / 1e6;
  }
  if (!clockSet()) return 0;
  struct timeval tv; gettimeofday(&tv, nullptr);
  int64_t nowUs = esp_timer_get_time();
  return tv.tv_sec + tv.tv_usec / 1e6 - (nowUs - us) / 1e6;
}

// ---------------------------------------------------------------- one reading per second (core 1)
void measureHarmonics(float f);       // below: the 0.2 s mains-wave measurement every 10 s
static int harmCount = 0;
void measureTask(void*) {
  TickType_t wake = xTaskGetTickCount();
  int64_t prev = esp_timer_get_time();
  bool blink = false;
  for (;;) {
    vTaskDelayUntil(&wake, pdMS_TO_TICKS(1000));
    int64_t now = esp_timer_get_time();
    portENTER_CRITICAL(&mux);
    uint32_t n = nFalls, wS = widthSum, wN = nWidths;
    int64_t f0 = firstFall, f1 = lastCycle, low = lowSum;
    if (lowStart >= 0) { low += now - lowStart; lowStart = now; }   // still LOW: count it, carry on
    nFalls = 0; widthSum = 0; nWidths = 0; lowSum = 0;
    portEXIT_CRITICAL(&mux);
    if (gpio_get_level((gpio_num_t)SENSE_PIN) == 0 && low == 0) low = now - prev;   // stuck LOW all second

    Reading r;
    r.endUs = now;
    // Frequency = cycles / time between the first and last grid cycle of this second. Backup check (v1
    // fix, kept in v2 in case an interrupt is ever held back): the cycle count is checked against the
    // previous second, and if the span holds a few more whole cycles than were counted, they are added back.
    static double lastHz = 0;
    double hz = 0;
    if (n >= 2 && f1 > f0) {
      double span = (double)(f1 - f0);
      long counted = (long)n - 1;
      hz = counted * 1e6 / span;
      if (lastHz > 0) {
        double expect = span * lastHz / 1e6;          // cycles this span should hold
        long c = lround(expect);
        if (c > counted && c <= counted + 6 && fabs(expect - c) < 0.3) hz = c * 1e6 / span;
      }
      if (hz > 45 && hz < 55) lastHz = hz;
    }
    if (hz > 0 && gpsLocked()) {                       // measure against GPS seconds, not the ESP32's crystal
      portENTER_CRITICAL(&mux); int64_t perNs = ppsPeriodNs; portEXIT_CRITICAL(&mux);
      if (perNs > 0) hz *= perNs / 1e9;
    }
    r.freq = (float)hz;
    r.n = n;
    r.width = wN ? (uint16_t)(wS / wN) : 0;
    r.status = n <= 2 ? 2 : (n < 45 || n > 55) ? 1 : 0;
    long span = (long)(now - prev); prev = now;
    r.d2 = span > 0 ? (uint8_t)min(100L, (long)(low * 100 / span)) : 0;
    r.unixT = unixAt(now);
    liveFreq = r.freq; liveStatus = r.status; liveUnix = r.unixT;
    while (true) {                                     // exact power cuts the interrupt logged
      portENTER_CRITICAL(&mux);
      bool any = cutTail != cutHead; int64_t a = 0, b = 0;
      if (any) { a = cutA[cutTail]; b = cutB[cutTail]; cutTail = (cutTail + 1) & 7; }
      portEXIT_CRITICAL(&mux);
      if (!any) break;
      Cut c = { a, b };
      if (b > a) xQueueSend(cutQueue, &c, 0);   // kept even before the clock is set, like the readings
    }

    if (xQueueSend(queue, &r, 0) != pdTRUE) {          // full (network down for 15 min and flash busy):
      Reading old; xQueueReceive(queue, &old, 0);      // drop the oldest, keep the newest
      xQueueSend(queue, &r, 0);
    }
    blink = !blink;
    digitalWrite(LED_PIN, (r.status == 0 && blink) ? HIGH : LOW);
    Serial.printf("%.3f,%.4f,%u,%u,%s,%u%s\n", r.unixT, r.freq, r.n, r.width, STATUS_NAME[r.status], r.d2,
                  gpsLocked() ? "  gps" : (clockSet() ? "" : "  (no time yet)"));
    if (++harmCount >= HARM_EVERY_S && r.status == 0) { harmCount = 0; measureHarmonics(r.freq); }
  }
}

// ---------------------------------------------------------------- harmonics (inside the 1-second task)
// Every 10 s, right after that second's reading: sample D34 at 4 kHz on a fixed time grid for exactly 10 grid
// cycles (about 0.2 s, finished long before the next second) and measure the 50 Hz wave and harmonics 2 to 15
// at exact multiples of the frequency just measured (Hann window). If the chip pauses this core for a moment
// (Wi-Fi or flash work, ~0.7 ms now and then), the few grid points missed are filled in along a straight line
// between the samples either side; tested, that keeps THD within 0.1 %. A pause over 2.5 ms skips the
// measurement. Runs in this task (no task or buffer of its own) so Bluetooth keeps the memory.
// The divider's coupling capacitor C1 passes 50 Hz a little less than the harmonics (C1 with the ~6k
// around it is a gentle high-pass); that is undone below so THD is not overstated. Set C1_UF to its value.
const float C1_UF = 1.0f;
const float HP_HZ = 1.0f / (6.2831853f * 5970.0f * C1_UF * 1e-6f);

void harmAdd(HarmSums& S, int idx, float x, float f, float stepS, float T) {
  float t = idx * stepS;
  float w = 0.5f - 0.5f * cosf(6.2831853f * t / T);
  float c1 = cosf(6.2831853f * f * t), s1 = sinf(6.2831853f * f * t);
  float ck = c1, sk = s1;
  for (int k = 1; k <= HMAX; k++) {                  // cos/sin of k x angle by repeated rotation
    S.re[k] += w * x * ck; S.im[k] -= w * x * sk;
    S.wr[k] += w * ck;     S.wi[k] -= w * sk;
    float c2 = ck * c1 - sk * s1; sk = sk * c1 + ck * s1; ck = c2;
  }
  S.sum += x; S.n++;
}

void measureHarmonics(float f) {
  if (f < 45 || f > 55) return;
  const float T = 10.0f / f;                         // seconds, exactly 10 cycles
  const int64_t stepUs = 250;                        // 4 kHz grid
  const float stepS = stepUs * 1e-6f;
  const int N = (int)(T / stepS);
  HarmSums S; memset(&S, 0, sizeof(S));
  int vmin = 9999, vmax = 0, lastIdx = -1, filled = 0; float lastX = 0; int64_t maxLate = 0;
  int64_t t0 = esp_timer_get_time();
  for (int idx = 0; idx < N; ) {
    int64_t due = t0 + idx * stepUs, now;
    while ((now = esp_timer_get_time()) < due) {}
    int mv = analogReadMilliVolts(WAVE_PIN);
    float x = (float)(mv - 1650);                    // around the nominal centre (keeps the sums small)
    int cur = (int)((now - t0 + stepUs / 2) / stepUs); // grid point this sample really belongs to
    if (cur >= N) cur = N - 1;
    if (cur < idx) cur = idx;
    if (now - due > maxLate) maxLate = now - due;
    if (cur - idx > 10) return;                      // held up more than 2.5 ms: skip this measurement
    for (int j = idx; j < cur; j++) {                // grid points missed during a pause: straight line
      float x0 = lastIdx >= 0 ? lastX : x;
      float a = lastIdx >= 0 ? (float)(j - lastIdx) / (cur - lastIdx) : 1.0f;
      harmAdd(S, j, x0 + (x - x0) * a, f, stepS, T); filled++;
    }
    harmAdd(S, cur, x, f, stepS, T);
    lastIdx = cur; lastX = x; idx = cur + 1;
    if (mv < vmin) vmin = mv;
    if (mv > vmax) vmax = mv;
  }
  if (S.n < N / 2) return;
  float mean = (float)(S.sum / S.n);
  float a[HMAX + 1];
  for (int k = 1; k <= HMAX; k++) {
    float re = S.re[k] - mean * S.wr[k], im = S.im[k] - mean * S.wi[k];   // take out the 1.65 V centre
    if (k == 1) { S.re[1] = re; S.im[1] = im; }
    float fk = k * f;
    a[k] = sqrtf(re * re + im * im) * sqrtf(1 + (HP_HZ / fk) * (HP_HZ / fk));   // undo the high-pass
  }
  if (a[1] <= 0) return;
  float hs = 0;
  for (int k = 2; k <= HMAX; k++) hs += a[k] * a[k];
  Harm h;
  h.us = t0;
  h.thd = 100 * sqrtf(hs) / a[1];
  for (int k = 2; k <= 7; k++) h.h[k - 2] = 100 * a[k] / a[1];
  // Hann-weighted sum of a cos wave of amplitude A over N points is A*N/4, so A = 4|X|/N; rms = A/sqrt2 (pin level)
  h.mv = 4 * sqrtf(S.re[1] * S.re[1] + S.im[1] * S.im[1]) / N / 1.41421356f;
  Serial.printf("# harmonics: THD %.2f %% | H2 %.2f H3 %.2f H5 %.2f H7 %.2f %% | wave %.0f mV rms at D34, %.2f to %.2f V, centre %.2f V, %d samples, %d filled in\n",
                h.thd, h.h[0], h.h[1], h.h[3], h.h[5], h.mv, vmin / 1000.0, vmax / 1000.0, (mean + 1650) / 1000.0, S.n, filled);
  if (vmin < 150 || vmax > 3050) Serial.println("# harmonics: WARNING wave reaches the edge of the ADC range, reading clipped");
  if (h.mv < 50) {                                   // only noise on D34: nothing worth sending
    Serial.println("# harmonics: no mains wave on D34 (under 50 mV), not sent. Check C1 and the 3 x 10k chain");
    return;
  }
  liveThd = h.thd;
  xQueueSend(harmQueue, &h, 0);
}

// ---------------------------------------------------------------- storage
String chunkName = ""; int chunkReadings = 0;

String oldestFile() {
  File dir = LittleFS.open("/q");
  String best = ""; unsigned long bestN = 0xFFFFFFFF;
  if (!dir) return best;
  for (File f = dir.openNextFile(); f; f = dir.openNextFile()) {
    String nm = f.name(); int sl = nm.lastIndexOf('/'); if (sl >= 0) nm = nm.substring(sl + 1);
    unsigned long n = strtoul(nm.c_str(), nullptr, 10);
    if (n && n < bestN) { bestN = n; best = "/q/" + nm; }
    f.close();
  }
  return best;
}

int countFiles() {
  File dir = LittleFS.open("/q"); int c = 0;
  if (!dir) return 0;
  for (File f = dir.openNextFile(); f; f = dir.openNextFile()) { c++; f.close(); }
  return c;
}

void makeRoom() {
  while (LittleFS.totalBytes() - LittleFS.usedBytes() < 24000) {   // keep ~24 KB free, drop the oldest
    String oldest = oldestFile();
    if (oldest == "") return;
    if (oldest == chunkName) { chunkName = ""; chunkReadings = 0; }
    LittleFS.remove(oldest);
  }
}

// Offline files hold binary records instead of text (14 bytes per reading instead of ~40). The file starts
// with "GPB1"; the server recognises that and turns the records back into the usual lines.
//   'R' u32 sec, u16 ms, u24 freq x 10000, u16 pulse width us, u16 (pulses | status << 8 | d2 << 10 ... see below)
//   'O' u32 sec, u16 ms (start), u32 sec, u16 ms (end)                      exact power cut
//   'H' u32 sec, u16 ms, 7 x u16 (thd, h2..h7 in 0.01 %), u16 wave mV       harmonics
// All numbers little-endian. The packed u16 of 'R': bits 0-6 pulses (0-127), 7-8 status, 9-15 d2 (0-100).
static size_t putU(uint8_t* b, uint32_t v, int n) { for (int i = 0; i < n; i++) b[i] = (uint8_t)(v >> (8 * i)); return n; }
static size_t putTime(uint8_t* b, double t) {
  uint32_t sec = (uint32_t)t; uint32_t ms = (uint32_t)lround((t - sec) * 1000);
  if (ms >= 1000) { sec++; ms -= 1000; }
  putU(b, sec, 4); putU(b + 4, ms, 2); return 6;
}
static uint16_t pct100(double v) { v = v * 100 + 0.5; return v < 0 ? 0 : v > 65535 ? 65535 : (uint16_t)v; }

// turn one text line (the same lines that go to the server) into a record; 0 = not a known line
size_t encodeLine(const char* ln, uint8_t* b) {
  if (strncmp(ln, "#OUT,", 5) == 0) {
    char* e; double a = strtod(ln + 5, &e); if (*e != ',') return 0;
    double c = strtod(e + 1, nullptr);
    b[0] = 'O'; size_t k = 1; k += putTime(b + k, a); k += putTime(b + k, c); return k;
  }
  if (strncmp(ln, "#HAR,", 5) == 0) {
    double v[9]; const char* q = ln + 5;
    for (int i = 0; i < 9; i++) { char* e; v[i] = strtod(q, &e); if (e == q) return 0; q = (*e == ',') ? e + 1 : e; }
    b[0] = 'H'; size_t k = 1; k += putTime(b + k, v[0]);
    for (int i = 1; i <= 7; i++) k += putU(b + k, pct100(v[i]), 2);
    k += putU(b + k, v[8] < 0 ? 0 : v[8] > 65535 ? 65535 : (uint32_t)v[8], 2);
    return k;
  }
  // reading: t,freq,pulses,width,STATUS,d2
  char* e; double t = strtod(ln, &e); if (*e != ',' || t < 1e9) return 0;
  double f = strtod(e + 1, &e); if (*e != ',') return 0;
  long n = strtol(e + 1, &e, 10); if (*e != ',') return 0;
  long w = strtol(e + 1, &e, 10); if (*e != ',') return 0;
  const char* st = e + 1; int status = strncmp(st, "OK", 2) == 0 ? 0 : strncmp(st, "GLITCH", 6) == 0 ? 1 : 2;
  const char* c = strchr(st, ','); long d2 = c ? strtol(c + 1, nullptr, 10) : 0;
  uint32_t fx = f < 0 ? 0 : (uint32_t)lround(f * 10000); if (fx > 0xFFFFFF) fx = 0xFFFFFF;
  uint16_t packed = (uint16_t)((n > 127 ? 127 : n < 0 ? 0 : n) | (status << 7) | ((d2 > 100 ? 100 : d2 < 0 ? 0 : d2) << 9));
  b[0] = 'R'; size_t k = 1; k += putTime(b + k, t);
  k += putU(b + k, fx, 3); k += putU(b + k, (uint32_t)(w < 0 ? 0 : w > 65535 ? 65535 : w), 2); k += putU(b + k, packed, 2);
  return k;
}

void saveOffline(const String& data, int readings, uint32_t firstSec) {
  makeRoom();
  if (chunkName == "" || chunkReadings >= CHUNK_READINGS || !LittleFS.exists(chunkName)) {
    chunkName = "/q/" + String(firstSec) + ".bin"; chunkReadings = 0;
  }
  bool fresh = !LittleFS.exists(chunkName);
  File f = LittleFS.open(chunkName, FILE_APPEND);
  if (!f) return;
  if (fresh) f.write((const uint8_t*)"GPB1", 4);
  uint8_t rec[24]; char ln[112]; int start = 0, len = data.length();
  while (start < len) {
    int nl = data.indexOf('\n', start); if (nl < 0) nl = len;
    int m = nl - start; if (m > (int)sizeof(ln) - 1) m = sizeof(ln) - 1;
    memcpy(ln, data.c_str() + start, m); ln[m] = 0;
    size_t k = encodeLine(ln, rec);
    if (k) f.write(rec, k);
    start = nl + 1;
  }
  f.close();
  chunkReadings += readings;
}

// ---------------------------------------------------------------- network (core 0)
WiFiClientSecure tls;
HTTPClient http;
bool httpOpen = false, serverUp = false;
uint32_t nextRetryMs = 0, nextBacklogMs = 0, lastWifiTry = 0, lastOkMs = 0, sent = 0, saved = 0;

// ---------------------------------------------------------------- remote firmware updates
String otaVersion = "", otaMd5 = ""; size_t otaSize = 0;
uint32_t otaNextTry = 0;
bool fwTrial = false;                  // running a remotely installed version that has not proved itself yet
bool otaPossible = false;              // a spare program slot exists (partitions.csv installed)
uint32_t wifiUpMs = 0, wifiUpSince = 0;

String jsonField(const String& js, const char* key) {   // tiny reader for "key":"value" or "key":123
  String k = String("\"") + key + "\":";
  int i = js.indexOf(k); if (i < 0) return "";
  i += k.length();
  if (i < (int)js.length() && js[i] == '"') { int e = js.indexOf('"', i + 1); return e < 0 ? "" : js.substring(i + 1, e); }
  int e = i; while (e < (int)js.length() && (isDigit(js[e]))) e++;
  return js.substring(i, e);
}

void checkFirmwareOffer(const String& reply) {
  int f = reply.indexOf("\"fw\":{"); if (f < 0) return;
  String part = reply.substring(f);
  String v = jsonField(part, "v"), md5 = jsonField(part, "md5");
  size_t size = (size_t)jsonField(part, "size").toInt();
  if (v == "" || v == FW_VERSION || md5.length() != 32 || size < 100000) return;
  if (v == prefs.getString("ota_bad", "")) return;      // this version already failed here
  if (v != otaVersion) Serial.printf("# firmware %s offered by the server (%u bytes), this is %s\n", v.c_str(), (unsigned)size, FW_VERSION);
  otaVersion = v; otaMd5 = md5; otaSize = size;
}

void rollbackFirmware(const char* why) {
  const esp_partition_t* prev = esp_ota_get_next_update_partition(nullptr);   // the slot we were installed from
  Serial.printf("# firmware %s %s: going back to the previous version\n", FW_VERSION, why);
  prefs.putString("ota_bad", FW_VERSION);
  prefs.putUChar("ota_trial", 0);
  if (!prev || esp_ota_set_boot_partition(prev) != ESP_OK) Serial.println("# no previous version to go back to");
  delay(500);
  ESP.restart();
}

void doFirmwareUpdate();               // below, after the HTTPS helpers

bool ensureHttp() {
  if (httpOpen) return true;
  tls.setInsecure();                   // encrypted; certificate not pinned (same as isb-01)
  http.setReuse(true);                 // keep-alive: no new TLS handshake per packet
  http.setTimeout(8000);
  if (!http.begin(tls, SERVER_URL)) return false;
  httpOpen = true;
  return true;
}

void dropHttp() { http.end(); tls.stop(); httpOpen = false; }

// Download and install the offered version (network task; Bluetooth off; takes ~30 s). The 1-second readings
// carry on into the queue meanwhile; the cycle interrupts run from IRAM, so flash writes do not disturb them.
void doFirmwareUpdate() {
  if (!otaPossible || otaVersion == "" || WiFi.status() != WL_CONNECTED || (int32_t)(millis() - otaNextTry) < 0) return;
  otaNextTry = millis() + 3600000;     // if this attempt fails, try again in an hour
  const esp_partition_t* slot = esp_ota_get_next_update_partition(nullptr);
  if (!slot || otaSize > slot->size) { Serial.println("# firmware update: no room (install partitions.csv over USB once)"); return; }
  Serial.printf("# firmware update: downloading %s\n", otaVersion.c_str());
  dropHttp();
  otaBusy = true;
  String url = SERVER_URL; url.replace("/ingest", "/fw.bin");
  HTTPClient h;
  tls.setInsecure();
  h.setTimeout(20000);
  if (!h.begin(tls, url)) { Serial.println("# firmware update: could not connect"); otaBusy = false; return; }
  h.addHeader("X-Token", TOKEN); h.addHeader("X-Station", stationId); h.addHeader("X-FW", FW_VERSION);
  int code = h.GET();
  if (code != 200 || h.getSize() != (int)otaSize) {
    Serial.printf("# firmware update: download failed (%d, %d bytes)\n", code, h.getSize());
    h.end(); tls.stop(); otaBusy = false; return;
  }
  if (!Update.begin(otaSize, U_FLASH)) { Serial.printf("# firmware update: %s\n", Update.errorString()); h.end(); tls.stop(); otaBusy = false; return; }
  Update.setMD5(otaMd5.c_str());
  size_t got = Update.writeStream(*h.getStreamPtr());
  h.end(); tls.stop();
  if (got != otaSize || !Update.end(true)) {           // end() checks the MD5 and the image before switching
    Serial.printf("# firmware update failed after %u of %u bytes: %s\n", (unsigned)got, (unsigned)otaSize, Update.errorString());
    Update.abort(); otaBusy = false; return;
  }
  prefs.putUChar("ota_trial", 1); prefs.putUChar("ota_boots", 0);
  Serial.printf("# firmware %s installed, restarting into it (on trial until it uploads)\n", otaVersion.c_str());
  delay(1000);
  ESP.restart();
}

int post(Stream* s, size_t len, String* body) {
  if (!ensureHttp()) return -1;
  http.addHeader("Content-Type", "text/csv");
  http.addHeader("X-Station", stationId);
  http.addHeader("X-Token", TOKEN);
  http.addHeader("X-FW", FW_VERSION);
  int code = s ? http.sendRequest("POST", s, len) : http.POST(*body);
  if (code > 0) {                      // read the reply so the connection can be reused
    String reply = http.getString();
    if (code == 200) checkFirmwareOffer(reply);
  }
  if (code != 200) dropHttp();
  return code;
}

bool canTry() { return WiFi.status() == WL_CONNECTED && (serverUp || (int32_t)(millis() - nextRetryMs) >= 0); }

void sendPacket(String& packet, int count, uint32_t firstSec) {
  bool ok = false;
  if (canTry()) {
    int code = post(nullptr, 0, &packet);
    ok = code == 200;
    serverUp = ok;
    if (ok) {
      lastOkMs = millis(); sent += count;
      if (fwTrial && millis() > 60000) {               // the new version works: keep it
        fwTrial = false; prefs.putUChar("ota_trial", 0);
        Serial.printf("# firmware %s confirmed\n", FW_VERSION);
      }
    } else { nextRetryMs = millis() + 30000; Serial.printf("# upload failed (%d), saving to flash\n", code); }
  }
  if (!ok) { saveOffline(packet, count, firstSec); saved += count; }
}

void uploadBacklogFile() {
  String name = oldestFile();
  if (name == "") return;
  if (name == chunkName) { chunkName = ""; chunkReadings = 0; }   // close the file being filled
  File f = LittleFS.open(name, FILE_READ);
  if (!f) { LittleFS.remove(name); return; }
  size_t size = f.size();
  if (size == 0) { f.close(); LittleFS.remove(name); return; }
  int code = post(&f, size, nullptr);  // streamed from flash, not held in RAM
  f.close();
  if (code == 200) { LittleFS.remove(name); Serial.printf("# backlog %s uploaded\n", name.c_str()); }
  else { serverUp = false; nextRetryMs = millis() + 30000; }
}

void netTask(void*) {
  String packet; int count = 0; uint32_t firstSec = 0;
  packet.reserve(OFFLINE_BATCH * 48);  // one allocation up front
  uint32_t nextReport = millis() + 60000;
  uint32_t wifiDownSince = millis();
  uint32_t portalIdleSince = 0;
  for (;;) {
    // Watchdog: Wi-Fi down for 10 minutes and nobody on the setup hotspot -> restart (clears any stuck state)
    if (WiFi.status() == WL_CONNECTED) wifiDownSince = 0;
    else if (wifiDownSince == 0) wifiDownSince = millis();
    else if (millis() - wifiDownSince > 600000 && portalPhones == 0) {
      Serial.println("# WiFi down for 10 minutes, restarting");
      vTaskDelay(pdMS_TO_TICKS(500));
      ESP.restart();
    }
    // setup hotspot: BOOT pressed, or Wi-Fi failing for 45 s (new place, wrong password)
    bool button = digitalRead(BOOT_BTN) == LOW;
    if (!portalOn && (button || (wifiDownSince && millis() - wifiDownSince > PORTAL_WIFI_WAIT_MS))) {
      Serial.println(button ? "# BOOT pressed: setup hotspot on" : "# WiFi down for 45 s: setup hotspot on so a phone can fix it");
      startPortal();
      portalIdleSince = millis();
    }
    if (portalOn) {
      if (portalPhones > 0 || button) portalIdleSince = millis();
      bool wifiOk = WiFi.status() == WL_CONNECTED;
      // close when nobody has been on it for 5 minutes (2 minutes if Wi-Fi is working anyway)
      uint32_t idle = millis() - portalIdleSince;
      if (portalPhones == 0 && idle > (wifiOk ? 120000 : PORTAL_IDLE_MS)) stopPortal();
    }
    if (WiFi.status() != WL_CONNECTED) {
      if (httpOpen) dropHttp();
      // while a phone is on the hotspot, do not keep re-trying the old Wi-Fi: every try makes the radio
      // hop channels and the phone loses the setup page
      if (millis() - lastWifiTry > 20000 && portalPhones == 0) {
        lastWifiTry = millis();
        Serial.printf("# WiFi retry (status %d)\n", (int)WiFi.status());
        WiFi.disconnect(); WiFi.begin(wifiSsid.c_str(), wifiPass.c_str());
      }
    }
    if (wifiPending) {                   // new Wi-Fi details arrived from the setup page
      char cs[33], cp[65];
      portENTER_CRITICAL(&wifiMux); memcpy(cs, pendSsid, sizeof(cs)); memcpy(cp, pendPass, sizeof(cp)); wifiPending = false; portEXIT_CRITICAL(&wifiMux);
      String ns = cs, np = cp;                       // built outside the lock (no memory allocation inside it)
      wifiSsid = ns; wifiPass = np;
      prefs.putString("ssid", ns); prefs.putString("pass", np);
      if (httpOpen) dropHttp();
      WiFi.disconnect(); WiFi.begin(wifiSsid.c_str(), wifiPass.c_str()); lastWifiTry = millis();
      Serial.printf("# new Wi-Fi saved on the setup page: %s\n", wifiSsid.c_str());
    }
    if (namePending) {                   // new station name arrived from the setup page
      char nn[33];
      portENTER_CRITICAL(&wifiMux); memcpy(nn, pendName, sizeof(nn)); namePending = false; portEXIT_CRITICAL(&wifiMux);
      prefs.putString("station", nn);
      // unsent readings belong to the old name and place: drop them so they are not filed under the new one
      for (int pass = 0; pass < 4; pass++) {            // up to 4 x 32 files (more than the flash ever holds)
        File dir = LittleFS.open("/q"); String olds[32]; int k = 0;
        if (!dir) break;
        for (File f = dir.openNextFile(); f && k < 32; f = dir.openNextFile()) {
          String nm = f.name(); int sl = nm.lastIndexOf('/'); if (sl >= 0) nm = nm.substring(sl + 1);
          olds[k++] = "/q/" + nm; f.close();
        }
        dir.close();
        if (k == 0) break;
        for (int i = 0; i < k; i++) LittleFS.remove(olds[i]);
      }
      Serial.printf("# station renamed on the setup page: %s -> %s, restarting\n", stationId, nn);
      vTaskDelay(pdMS_TO_TICKS(2000));   // let the phone see the note
      ESP.restart();
    }
    if (WiFi.status() == WL_CONNECTED) { if (!wifiUpSince) wifiUpSince = millis(); }
    else if (wifiUpSince) { wifiUpMs += millis() - wifiUpSince; wifiUpSince = 0; }
    if (fwTrial && wifiUpMs + (wifiUpSince ? millis() - wifiUpSince : 0) > 600000) rollbackFirmware("could not reach the server for 10 minutes");
    if (!fwTrial && uxQueueMessagesWaiting(queue) < 20) doFirmwareUpdate();
    if ((int32_t)(millis() - nextReport) >= 0) {
      nextReport = millis() + 60000;
      Serial.printf("# %s | fw %s%s | wifi %s | server %s | setup hotspot %s | sent %u | saved %u | queue %u | flash files %d (%u KB free) | time %s | gps sats %d | crystal %+.1f ppm | heap %u/%u\n",
                    stationId, FW_VERSION, fwTrial ? " (trial)" : "", WiFi.status() == WL_CONNECTED ? "ok" : "down", serverUp ? "ok" : "down",
                    portalOn ? "on" : "off", sent, saved, (unsigned)uxQueueMessagesWaiting(queue), countFiles(),
                    (unsigned)((LittleFS.totalBytes() - LittleFS.usedBytes()) / 1024), gpsLocked() ? "GPS" : clockSet() ? "NTP" : "none", (int)gpsSats, ppsPeriodUsEma > 0 ? (ppsPeriodUsEma - 1e6) : 0.0,
                    (unsigned)ESP.getFreeHeap(), (unsigned)ESP.getMaxAllocHeap());
    }
    if (!clockSet() && !gpsLocked()) { vTaskDelay(pdMS_TO_TICKS(500)); continue; }   // wait for real time

    Cut cut;
    while (xQueueReceive(cutQueue, &cut, 0) == pdTRUE) {           // travels with the readings (and via flash)
      double a = unixAt(cut.a), b = unixAt(cut.b);
      Serial.printf("# power cut: %.3f s, from %.3f to %.3f\n", b - a, a, b);
      char cl[48];
      snprintf(cl, sizeof(cl), "#OUT,%.3f,%.3f\n", a, b);
      packet += cl;
    }
    Harm hm;
    while (xQueueReceive(harmQueue, &hm, 0) == pdTRUE) {
      char hl[96];
      snprintf(hl, sizeof(hl), "#HAR,%.3f,%.2f,%.2f,%.2f,%.2f,%.2f,%.2f,%.2f,%.0f\n", unixAt(hm.us), hm.thd,
               hm.h[0], hm.h[1], hm.h[2], hm.h[3], hm.h[4], hm.h[5], hm.mv);
      packet += hl;
    }
    Reading r;
    if (xQueueReceive(queue, &r, pdMS_TO_TICKS(300)) == pdTRUE) {
      double t = r.unixT > 0 ? r.unixT : unixAt(r.endUs);    // readings from before the clock was set
      char line[64];
      snprintf(line, sizeof(line), "%.3f,%.4f,%u,%u,%s,%u\n", t, r.freq, r.n, r.width, STATUS_NAME[r.status], r.d2);
      if (count == 0) firstSec = (uint32_t)t;
      packet += line; count++;
      // online: send every 5 s. Offline: collect 30 s before each flash write (fewer writes, less wear)
      if (count >= (canTry() ? PACKET_SECONDS : OFFLINE_BATCH)) { sendPacket(packet, count, firstSec); packet = ""; count = 0; }
    }
    // when the queue is nearly empty and the server is up, push one backlog file every 3 s
    if (serverUp && uxQueueMessagesWaiting(queue) < 3 && WiFi.status() == WL_CONNECTED &&
        (int32_t)(millis() - nextBacklogMs) >= 0) {
      nextBacklogMs = millis() + 3000;
      uploadBacklogFile();
    }
  }
}

// ---------------------------------------------------------------- setup hotspot (phone, no app)
// The station opens its own Wi-Fi network (keeping its normal Wi-Fi connection), answers every web address
// with its setup page (so phones show "sign in to network" and open it by themselves) and takes new Wi-Fi
// details or a new name. It runs in its own small task so the page stays responsive while uploads run.
WebServer web(80);
DNSServer dns;
String scanList;                       // <option> list of nearby networks, filled when the hotspot opens
char portalNote[64] = "";

const char* gpsText(char* buf, size_t n) {
  if (lastNmeaMs == 0 || millis() - lastNmeaMs > 5000) snprintf(buf, n, "no data (check wiring)");
  else if (gpsLocked()) snprintf(buf, n, "locked, %d sats", (int)gpsSats);
  else snprintf(buf, n, "searching, %d sats", (int)gpsSats);
  return buf;
}

String htmlEsc(const String& in) {
  String o; o.reserve(in.length() + 8);
  for (size_t i = 0; i < in.length(); i++) {
    char c = in[i];
    if (c == '&') o += "&amp;"; else if (c == '<') o += "&lt;"; else if (c == '>') o += "&gt;";
    else if (c == '"') o += "&quot;"; else o += c;
  }
  return o;
}

void scanNetworks() {
  int n = WiFi.scanNetworks(false, false);
  scanList = "";
  for (int i = 0; i < n && i < 20; i++) {
    String ss = WiFi.SSID(i); if (ss.length() == 0) continue;
    if (scanList.indexOf(">" + htmlEsc(ss) + " (") >= 0) continue;          // same name twice: keep the strongest
    scanList += "<option value=\"" + htmlEsc(ss) + "\"" + (ss == wifiSsid ? " selected" : "") + ">" + htmlEsc(ss) +
                " (" + String(WiFi.RSSI(i)) + " dBm)</option>";
  }
  WiFi.scanDelete();
}

String statusJson() {
  char g[32], b[360];
  double u = liveUnix; char t[12] = "no time";
  if (u > 0) { time_t pk = (time_t)u + 5 * 3600; struct tm tmv; gmtime_r(&pk, &tmv); strftime(t, sizeof(t), "%H:%M:%S", &tmv); }
  snprintf(b, sizeof(b),
           "{\"station\":\"%s\",\"time\":\"%s\",\"hz\":%.4f,\"status\":\"%s\",\"thd\":%.2f,\"wifi\":\"%s\",\"ssid\":\"%s\","
           "\"server\":%s,\"gps\":\"%s\",\"fw\":\"%s\",\"queue\":%u,\"files\":%d,\"note\":\"%s\"}",
           stationId, t, (double)liveFreq, STATUS_NAME[liveStatus], (double)liveThd,
           WiFi.status() == WL_CONNECTED ? "connected" : "not connected", htmlEsc(wifiSsid).c_str(),
           serverUp ? "true" : "false", gpsText(g, sizeof(g)), FW_VERSION, (unsigned)uxQueueMessagesWaiting(queue),
           countFiles(), portalNote);
  return String(b);
}

const char PORTAL_HTML[] PROGMEM = R"HTML(<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>GridPrint setup</title>
<style>
body{margin:0;font:16px/1.45 system-ui,-apple-system,sans-serif;background:#0b1220;color:#e8e6e0}
main{max-width:430px;margin:0 auto;padding:20px 18px 40px}
h1{font-size:20px;margin:0 0 2px;color:#f2a23a}.sub{color:#9aa3b5;font-size:14px}
.card{background:#131c30;border:1px solid #24304a;border-radius:12px;padding:14px 16px;margin:14px 0}
.kv{display:flex;justify-content:space-between;padding:5px 0;font-size:15px}.kv span{color:#9aa3b5}
label{display:block;font-size:14px;color:#9aa3b5;margin:12px 0 4px}
input,select{width:100%;box-sizing:border-box;font:inherit;padding:10px 12px;border-radius:8px;border:1px solid #33415f;background:#0b1220;color:#e8e6e0}
button{width:100%;margin-top:16px;font:inherit;font-weight:600;padding:12px;border:0;border-radius:8px;background:#f2a23a;color:#1b1203}
.note{margin-top:12px;color:#f2a23a;min-height:1.4em}a{color:#8fb8ff}
</style></head><body><main>
<h1>GridPrint setup</h1><div class="sub">Station <b id="st">%STATION%</b> &middot; firmware %FW%</div>
<div class="card">
<div class="kv"><span>Grid</span><b id="hz">-</b></div>
<div class="kv"><span>Wave distortion (THD)</span><b id="thd">-</b></div>
<div class="kv"><span>Wi-Fi</span><b id="wifi">-</b></div>
<div class="kv"><span>Server</span><b id="srv">-</b></div>
<div class="kv"><span>GPS</span><b id="gps">-</b></div>
<div class="kv"><span>Waiting to upload</span><b id="q">-</b></div>
</div>
<form class="card" method="post" action="/wifi">
<b>Wi-Fi</b>
<label for="ssid">Network</label><select id="ssid" name="ssid">%NETWORKS%<option value="">Other (type it below)</option></select>
<label for="other">Other network name</label><input id="other" name="other" maxlength="32" autocomplete="off" placeholder="Only if it is not in the list">
<label for="pass">Password</label><input id="pass" name="pass" type="password" maxlength="64" autocomplete="off">
<button type="submit">Save and connect</button>
<div class="sub" style="margin-top:8px"><a href="/rescan">Search for networks again</a></div>
</form>
<form class="card" method="post" action="/name" onsubmit="return confirm('Rename the station? It restarts, and readings not uploaded yet are dropped so they are not filed under the new name.')">
<b>Station name</b>
<label for="name">New name (letters, digits, - or _)</label><input id="name" name="name" maxlength="32" pattern="[A-Za-z0-9_-]{1,32}" placeholder="lhr-01" required>
<button type="submit">Rename and restart</button>
</form>
<div class="note" id="note">%NOTE%</div>
</main><script>
async function tick(){try{const r=await fetch('/status',{cache:'no-store'});const d=await r.json();
document.getElementById('st').textContent=d.station;
document.getElementById('hz').textContent=d.status==='OUTAGE'?'Power cut':d.hz.toFixed(4)+' Hz '+(d.status==='OK'?'':'('+d.status+')')+' at '+d.time;
document.getElementById('thd').textContent=d.thd<0?'not measured yet':d.thd.toFixed(2)+' %';
document.getElementById('wifi').textContent=d.wifi+(d.ssid?' ('+d.ssid+')':'');
document.getElementById('srv').textContent=d.server?'reachable':'not reachable';
document.getElementById('gps').textContent=d.gps;
document.getElementById('q').textContent=d.queue+' in memory, '+d.files+' files in flash';
if(d.note)document.getElementById('note').textContent=d.note;}catch(e){}}
tick();setInterval(tick,2000);
</script></body></html>)HTML";

void sendPage() {
  String pg = FPSTR(PORTAL_HTML);
  pg.replace("%STATION%", stationId); pg.replace("%FW%", FW_VERSION);
  pg.replace("%NETWORKS%", scanList); pg.replace("%NOTE%", portalNote);
  web.sendHeader("Cache-Control", "no-store");
  web.send(200, "text/html", pg);
}

void redirectHome() { web.sendHeader("Location", "http://192.168.4.1/", true); web.send(302, "text/plain", ""); }

void handleWifi() {
  String ns = web.arg("other"); ns.trim();
  if (ns.length() == 0) ns = web.arg("ssid");
  String np = web.arg("pass");
  if (ns.length() == 0 || ns.length() > 32 || np.length() > 64) { snprintf(portalNote, sizeof(portalNote), "Pick a network, or type its name."); redirectHome(); return; }
  char cs[33], cp[65];
  strncpy(cs, ns.c_str(), sizeof(cs)); cs[32] = 0;
  strncpy(cp, np.c_str(), sizeof(cp)); cp[64] = 0;
  portENTER_CRITICAL(&wifiMux);
  memcpy(pendSsid, cs, sizeof(cs)); memcpy(pendPass, cp, sizeof(cp));
  wifiPending = true;
  portEXIT_CRITICAL(&wifiMux);
  snprintf(portalNote, sizeof(portalNote), "Saved. Connecting to %.32s...", cs);
  redirectHome();
}

void handleName() {
  String nn = web.arg("name"); nn.trim();
  bool ok = nn.length() > 0 && nn.length() <= 32;
  for (size_t i = 0; ok && i < nn.length(); i++) { char ch = nn[i]; ok = isalnum((unsigned char)ch) || ch == '-' || ch == '_'; }
  if (!ok) { snprintf(portalNote, sizeof(portalNote), "Name: 1 to 32 letters, digits, - or _"); redirectHome(); return; }
  if (nn == String(stationId)) { snprintf(portalNote, sizeof(portalNote), "It is already called that."); redirectHome(); return; }
  char cn[33]; strncpy(cn, nn.c_str(), sizeof(cn)); cn[32] = 0;
  web.send(200, "text/html", String("<!doctype html><meta name=viewport content='width=device-width'><body style='font:18px system-ui;background:#0b1220;color:#e8e6e0;padding:24px'>"
           "Renamed to <b>") + cn + "</b>. The station restarts now; its hotspot comes back as GridPrint-" + cn + " if you press BOOT.</body>");
  delay(300);
  portENTER_CRITICAL(&wifiMux);
  memcpy(pendName, cn, sizeof(cn));
  namePending = true;
  portEXIT_CRITICAL(&wifiMux);
}

void portalTask(void*) {
  for (;;) {
    if (!portalOn) { vTaskDelay(pdMS_TO_TICKS(200)); continue; }
    dns.processNextRequest();
    web.handleClient();
    portalPhones = WiFi.softAPgetStationNum();
    if (wifiPending == false && portalNote[0] && WiFi.status() == WL_CONNECTED && strncmp(portalNote, "Saved", 5) == 0)
      snprintf(portalNote, sizeof(portalNote), "Connected to %.32s. You can leave this network.", wifiSsid.c_str());
    vTaskDelay(pdMS_TO_TICKS(5));
  }
}

void startPortal() {
  if (portalOn) return;
  String ssid = String("GridPrint-") + stationId;
  String pass = String("gridprint") + BLE_PIN;          // WPA2 needs 8+ characters
  WiFi.mode(WIFI_AP_STA);
  if (!WiFi.softAP(ssid.c_str(), pass.c_str())) { Serial.println("# setup hotspot failed to start"); WiFi.mode(WIFI_STA); return; }
  delay(200);
  scanNetworks();
  dns.setErrorReplyCode(DNSReplyCode::NoError);
  dns.start(53, "*", WiFi.softAPIP());                  // every name -> this station (phones open the page)
  static bool routes = false;
  if (!routes) {
    routes = true;
    web.on("/", HTTP_GET, sendPage);
    web.on("/status", HTTP_GET, []() { web.sendHeader("Cache-Control", "no-store"); web.send(200, "application/json", statusJson()); });
    web.on("/wifi", HTTP_POST, handleWifi);
    web.on("/name", HTTP_POST, handleName);
    web.on("/rescan", HTTP_GET, []() { scanNetworks(); redirectHome(); });
    web.onNotFound(redirectHome);                         // captive-portal checks (generate_204, hotspot-detect ...)
  }
  web.begin();
  portalNote[0] = 0;
  portalOn = true;
  Serial.printf("# setup hotspot on: join \"%s\" (password gridprint + your setup PIN), page at http://192.168.4.1\n", ssid.c_str());
}

void stopPortal() {
  if (!portalOn) return;
  portalOn = false;
  vTaskDelay(pdMS_TO_TICKS(50));                         // let the page task step out
  web.stop(); dns.stop();
  WiFi.softAPdisconnect(true);
  WiFi.mode(WIFI_STA);
  portalPhones = 0;
  Serial.println("# setup hotspot off");
}

// ---------------------------------------------------------------- status LEDs
void ledTask(void*) {
  uint32_t tick = 0;                                      // 100 ms steps
  for (;;) {
    vTaskDelay(pdMS_TO_TICKS(100));
    tick++;
    bool wifi = WiFi.status() == WL_CONNECTED;
    // grid outage = the station is running on its battery: LEDs dark except a short flash every
    // ~5 s, so they do not drain the cell (lit they draw a few mA, the ESP32 itself ~100 mA)
    if (liveStatus == 2) {
      bool flash = tick % 50 == 0;
      digitalWrite(LED_WIFI, (flash && wifi) ? HIGH : LOW);
      digitalWrite(LED_BT, (flash && (portalOn || otaBusy)) ? HIGH : LOW);
      continue;
    }
    // LED A: steady = uploading; slow blink = no Wi-Fi; double blink = Wi-Fi but no server for 60 s+
    bool serverDown = wifi && !serverUp && millis() - lastOkMs > 60000;
    uint32_t p = tick % 20;                               // 2 s pattern
    bool a = !wifi ? (tick % 10) < 5 : serverDown ? (p == 0 || p == 1 || p == 4 || p == 5) : true;
    digitalWrite(LED_WIFI, a ? HIGH : LOW);
    // LED B: fast flicker = firmware update; steady = phone on the hotspot; slow blink = hotspot open
    bool b = otaBusy ? (tick & 1) : !portalOn ? false : portalPhones > 0 ? true : (tick % 10) < 5;
    digitalWrite(LED_BT, b ? HIGH : LOW);
  }
}

// ---------------------------------------------------------------- start
void setup() {
  Serial.begin(115200);
  delay(300);
  prefs.begin("gridprint", false);
  String sid = prefs.getString("station", STATION_ID);   // saved on the setup page, else secrets.h
  strncpy(stationId, sid.c_str(), sizeof(stationId)); stationId[sizeof(stationId) - 1] = 0;
  Serial.printf("\n# GridPrint ESP32 station %s starting, %s\n", stationId, FW_TAG);
  {
    const esp_partition_t* run = esp_ota_get_running_partition();
    const esp_partition_t* spare = esp_ota_get_next_update_partition(nullptr);
    Serial.printf("# program %u KB in slot %s (%u KB) on %u MB flash; spare slot for updates: %s\n", (unsigned)(ESP.getSketchSize() / 1024),
                  run ? run->label : "?", run ? (unsigned)(run->size / 1024) : 0, (unsigned)(ESP.getFlashChipSize() >> 20),
                  spare ? spare->label : "none (remote updates off)");
    otaPossible = spare != nullptr;
  }
  if (prefs.getUChar("ota_trial", 0)) {                 // first starts of a remotely installed version
    uint8_t boots = prefs.getUChar("ota_boots", 0) + 1;
    prefs.putUChar("ota_boots", boots);
    if (boots > 3) rollbackFirmware("restarted 3 times without uploading");
    fwTrial = true;
    Serial.printf("# firmware %s on trial (start %u of 3)\n", FW_VERSION, boots);
  }
  pinMode(LED_PIN, OUTPUT);
  pinMode(LED_WIFI, OUTPUT);
  pinMode(LED_BT, OUTPUT);
  pinMode(SENSE_PIN, INPUT_PULLUP);    // internal pull-up: no resistor needed on this pin
  analogSetPinAttenuation(WAVE_PIN, ADC_11db);   // mains wave on D34: 0 to about 3.1 V
  pinMode(PPS_PIN, INPUT_PULLDOWN);    // stays LOW (no fake pulses) when no GPS is wired
  // pulse and PPS interrupts in IRAM: they keep running during flash writes, so every grid cycle is
  // timestamped when it happens (v1 delayed them during writes; that is what the cycle fix below covers)
  esp_err_t isr = gpio_install_isr_service(ESP_INTR_FLAG_IRAM);
  if (isr != ESP_OK) Serial.printf("# WARNING: IRAM interrupt service not available (%d), timing may slip during flash writes\n", (int)isr);
  gpio_set_intr_type((gpio_num_t)SENSE_PIN, GPIO_INTR_ANYEDGE);
  gpio_isr_handler_add((gpio_num_t)SENSE_PIN, onSense, nullptr);
  gpio_set_intr_type((gpio_num_t)PPS_PIN, GPIO_INTR_POSEDGE);
  gpio_isr_handler_add((gpio_num_t)PPS_PIN, onPps, nullptr);
  gpio_intr_enable((gpio_num_t)SENSE_PIN); gpio_intr_enable((gpio_num_t)PPS_PIN);
  Serial2.begin(9600, SERIAL_8N1, GPS_RX, GPS_TX);

  if (!LittleFS.begin(true)) Serial.println("# flash storage failed: offline buffer disabled");
  if (!LittleFS.exists("/q")) LittleFS.mkdir("/q");

  wifiSsid = prefs.getString("ssid", WIFI_SSID);       // saved on the setup page, else secrets.h
  wifiPass = prefs.getString("pass", WIFI_PASS);

  // Queues and tasks first, so measuring and uploading always get their memory.
  // Each one is checked: a task that fails to start is printed instead of silently missing.
  queue = xQueueCreate(QUEUE_LEN, sizeof(Reading));
  cutQueue = xQueueCreate(8, sizeof(Cut));
  harmQueue = xQueueCreate(6, sizeof(Harm));
  if (!queue || !cutQueue || !harmQueue) Serial.println("# ERROR: no memory for the reading queues");
  if (xTaskCreatePinnedToCore(measureTask, "measure", 4608, nullptr, 3, nullptr, 1) != pdPASS) Serial.println("# ERROR: measure task did not start");
  if (xTaskCreatePinnedToCore(gpsTask, "gps", 3072, nullptr, 2, nullptr, 1) != pdPASS) Serial.println("# ERROR: gps task did not start");
  if (xTaskCreatePinnedToCore(netTask, "net", 8192, nullptr, 1, nullptr, 0) != pdPASS) Serial.println("# ERROR: network task did not start");
  if (xTaskCreatePinnedToCore(portalTask, "setup", 4096, nullptr, 1, nullptr, 0) != pdPASS) Serial.println("# ERROR: setup hotspot task did not start");
  if (xTaskCreatePinnedToCore(ledTask, "leds", 2048, nullptr, 1, nullptr, 0) != pdPASS) Serial.println("# ERROR: LED task did not start");
  Serial.printf("# memory after tasks: %u free, largest block %u\n", (unsigned)ESP.getFreeHeap(), (unsigned)ESP.getMaxAllocHeap());

  pinMode(BOOT_BTN, INPUT_PULLUP);     // BOOT opens the setup hotspot (see netTask)
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.onEvent([](WiFiEvent_t e, WiFiEventInfo_t info) {   // print Wi-Fi changes so problems are visible
    if (e == ARDUINO_EVENT_WIFI_STA_GOT_IP) Serial.printf("# WiFi connected, IP %s\n", WiFi.localIP().toString().c_str());
    else if (e == ARDUINO_EVENT_WIFI_STA_DISCONNECTED) Serial.printf("# WiFi disconnected, reason %d\n", info.wifi_sta_disconnected.reason);
  });
  WiFi.begin(wifiSsid.c_str(), wifiPass.c_str());
  lastWifiTry = millis();
  configTime(0, 0, "pool.ntp.org", "time.google.com", "time.nist.gov");   // UTC

  Serial.println("seconds_unix,frequency_hz,pulses,avg_pulse_width_us,status,d2_low_pct");
}

void loop() { vTaskDelay(pdMS_TO_TICKS(1000)); }   // all work happens in the tasks
