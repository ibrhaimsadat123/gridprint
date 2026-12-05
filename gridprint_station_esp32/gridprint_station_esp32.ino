// GridPrint Station, ESP32 firmware v2.0 (interrupt timing, exact power cuts, harmonics): measures the grid frequency every second, timestamps it
// (GPS or internet time) and uploads it to the GridPrint server.
//
// Wiring (see the wiring sheet):
//   PC817 pin 4 (collector) -> D27 (GPIO27)      PC817 pin 3 (emitter) -> GND
//   optional GPS: PPS -> D26, TXD -> RX2 (GPIO16), RXD -> TX2 (GPIO17), GND -> GND, VCC -> 3V3
//   voltage sense (harmonics): transformer A -> 30k (3 x 10k) -> e32; e32 -> 1k -> GND; C1 1uF e32(-) -> f32(+);
//     f32 -> 10k -> 3V3 and 10k -> GND (centres the wave at 1.65 V); f32 -> D34 (GPIO34)
//   optional status LEDs: D25 -> 330 ohm -> LED A (Wi-Fi) -> GND,  D33 -> 330 ohm -> LED B (Bluetooth) -> GND
//     LED A: steady = Wi-Fi connected, blinking = searching for Wi-Fi
//     LED B: off = Bluetooth off, blinking = Bluetooth on (waiting for a phone), steady = phone connected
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
//    between them absorbs slow uploads (5 minutes of readings).
//  - Offline (no Wi-Fi or server): readings go to 10-minute files in flash (about 10 hours fit)
//    and upload by themselves later.
//  - Time: GPS to the microsecond when wired and locked, otherwise internet time (NTP). With GPS the
//    frequency is also measured against true GPS seconds, removing the ESP32 crystal's own error.
//
// Bluetooth phone link (app such as nRF Connect; the station shows up as "GridPrint-<station>"):
//    live line every second (frequency, GPS, Wi-Fi, server), change the Wi-Fi, rename the station.
//    Writes need BLE_PIN from secrets.h. Bluetooth and HTTPS uploads do not both fit in this chip's
//    memory, so Bluetooth only runs when it is needed:
//      - Wi-Fi down for 45 s (new place, wrong password): on until Wi-Fi works and the phone leaves;
//      - BOOT button pressed: on for 30 s, and for as long as a phone stays connected.
//    While it runs, readings go to flash and upload afterwards, unless the phone page at
//    /gridprint/phone is open: then the phone uploads them live over its own internet.
//
// Arduino IDE: ESP32 board package 4.x (new <BLE.h> API), Board "ESP32 Dev Module",
// Partition Scheme "Huge APP (3MB No OTA/1MB SPIFFS)" (the program is too big for the default).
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
#include <BLE.h>                       // ESP32 core 4.x BLE library (new API)

// Wi-Fi name and password, server address, station name, token and BLE_PIN (see secrets.example.h).
// secrets.h is in .gitignore so none of it reaches GitHub.
#include "secrets.h"

// ---------------------------------------------------------------- settings saved on the chip
// Wi-Fi details and station name: from secrets.h, unless new ones were saved over Bluetooth.
// Bluetooth writes hand them to the network task, which applies them (wifiMux guards the hand-over).
Preferences prefs;
String wifiSsid, wifiPass;
char stationId[33];
portMUX_TYPE wifiMux = portMUX_INITIALIZER_UNLOCKED;
char pendSsid[33], pendPass[65], pendName[33];
volatile bool wifiPending = false, namePending = false;

// ---------------------------------------------------------------- Bluetooth state
BLEServer bleServer;
volatile bool bleReady = false;        // true while Bluetooth is running
const int BOOT_BTN = 0;                // the board's BOOT button (LOW while pressed)
const uint32_t BLE_BUTTON_MS = 30000;  // how long BOOT keeps Bluetooth on if no phone connects
const uint32_t BLE_WIFI_WAIT_MS = 45000; // Wi-Fi down this long -> Bluetooth on
uint32_t bleKeepUntil = 0;             // end of the BOOT window (0 = none)
void startBluetooth();

const int SENSE_PIN = 27;              // PC817 collector; uses the ESP32's internal pull-up
const int PPS_PIN   = 26;              // GPS pulse-per-second (optional)
const int GPS_RX    = 16;              // ESP32 receives on RX2 from the GPS's TXD
const int GPS_TX    = 17;
const int LED_PIN   = 2;               // blue LED on the board: blinks each second while the grid is seen
const int LED_WIFI  = 25;              // status LED A (optional)
const int LED_BT    = 33;              // status LED B (optional)
const int WAVE_PIN  = 34;              // mains wave through the voltage divider (harmonics)
const int HARM_EVERY_S = 10;           // one harmonics measurement every 10 s

const int PACKET_SECONDS = 5;          // readings per live upload
const int OFFLINE_BATCH  = 30;         // readings collected in RAM before each flash write when offline
const int CHUNK_READINGS = 600;        // readings per offline file (10 minutes)
const int QUEUE_LEN      = 120;        // readings the queue can hold while the network is busy (2 min;
                                       // kept small so Bluetooth + Wi-Fi fit in memory together)

struct Reading {
  int64_t endUs;                       // esp_timer time at the end of the measured second
  double  unixT;                       // real time of that moment, 0 if not known yet
  float   freq;
  uint16_t n, width;
  uint8_t status, d2;                  // status: 0 OK, 1 GLITCH, 2 OUTAGE
  uint8_t relayed;                     // 1 = handed to the phone, which uploads it (not saved here)
};
const char* STATUS_NAME[] = {"OK", "GLITCH", "OUTAGE"};
QueueHandle_t queue;
QueueHandle_t cutQueue;                // exact power cuts (unix start, unix end) for the network task
struct Cut { int64_t a, b; };     // timer microseconds; turned into unix time once the clock is set
struct Harm { int64_t us; float thd, h[6], mv; };   // h[0..5] = 2nd..7th harmonic, % of the 50 Hz part
QueueHandle_t harmQueue;
TaskHandle_t harmHandle = nullptr;     // woken by the 1-second task every 10 s, right after it has run
QueueHandle_t relayQueue;              // readings for the phone relay (Bluetooth DATA characteristic)
volatile bool relayOn = false;         // a phone is subscribed to DATA and uploads for us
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
    r.relayed = (relayOn && r.unixT > 0 && xQueueSend(relayQueue, &r, 0) == pdTRUE) ? 1 : 0;

    if (xQueueSend(queue, &r, 0) != pdTRUE) {          // full (network down for 15 min and flash busy):
      Reading old; xQueueReceive(queue, &old, 0);      // drop the oldest, keep the newest
      xQueueSend(queue, &r, 0);
    }
    blink = !blink;
    digitalWrite(LED_PIN, (r.status == 0 && blink) ? HIGH : LOW);
    Serial.printf("%.3f,%.4f,%u,%u,%s,%u%s\n", r.unixT, r.freq, r.n, r.width, STATUS_NAME[r.status], r.d2,
                  gpsLocked() ? "  gps" : (clockSet() ? "" : "  (no time yet)"));
    static int harmCount = 0;
    if (harmHandle && ++harmCount >= HARM_EVERY_S) { harmCount = 0; xTaskNotifyGive(harmHandle); }
  }
}

// ---------------------------------------------------------------- harmonics (core 1, lowest priority)
// Every 10 s, right after the 1-second reading: sample D34 at 4 kHz for exactly 10 grid cycles (about 0.2 s)
// and fit the wave with a 1.65 V centre plus sine waves at 1x to 15x the frequency measured that second
// (a least-squares fit). Unlike a plain FFT, the fit uses each sample's real time, so short pauses (the
// chip freezes this core for ~0.7 ms now and then while Wi-Fi or flash work) do not bend the result.
// Nothing is stored: the fit's sums are built as the samples come in (2 KB), and solved at the end.
// The divider's coupling capacitor C1 passes 50 Hz a little less than the harmonics (C1 with the ~6k
// around it is a gentle high-pass); that is undone below so THD is not overstated. Set C1_UF to its value.
const float C1_UF = 1.0f;
const float HP_HZ = 1.0f / (6.2831853f * 5970.0f * C1_UF * 1e-6f);
const int HMAX = 15;
const int NB = 2 * HMAX + 1;                     // centre + cos/sin for each harmonic
static float harmN[NB * (NB + 1) / 2];           // packed upper triangle of the fit's normal equations
inline int tri(int i, int j) { return i * NB - i * (i - 1) / 2 + (j - i); }   // i <= j

bool cholSolve(float* A, float* x) {             // A (packed, overwritten) * x = b (b in x on entry)
  for (int j = 0; j < NB; j++) {
    float d = A[tri(j, j)];
    for (int k = 0; k < j; k++) d -= A[tri(k, j)] * A[tri(k, j)];
    if (d <= 0) return false;
    d = sqrtf(d); A[tri(j, j)] = d;
    for (int i = j + 1; i < NB; i++) {
      float v = A[tri(j, i)];
      for (int k = 0; k < j; k++) v -= A[tri(k, j)] * A[tri(k, i)];
      A[tri(j, i)] = v / d;
    }
  }
  for (int i = 0; i < NB; i++) {                 // forward: L y = b  (L = upper^T)
    float v = x[i];
    for (int k = 0; k < i; k++) v -= A[tri(k, i)] * x[k];
    x[i] = v / A[tri(i, i)];
  }
  for (int i = NB - 1; i >= 0; i--) {            // back: U x = y
    float v = x[i];
    for (int k = i + 1; k < NB; k++) v -= A[tri(i, k)] * x[k];
    x[i] = v / A[tri(i, i)];
  }
  return true;
}

void harmTask(void*) {
  analogSetPinAttenuation(WAVE_PIN, ADC_11db);         // 0 to about 3.1 V
  for (;;) {
    ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
    float f = liveFreq;
    if (liveStatus != 0 || f < 45 || f > 55) continue;  // no clean grid this second: skip
    const float T = 10.0f / f;                         // seconds, exactly 10 cycles
    const int64_t stepUs = 250;                        // 4 kHz
    float rhs[NB] = {0}, bv[NB];
    for (int i = 0; i < NB * (NB + 1) / 2; i++) harmN[i] = 0;
    int64_t maxStep = 0;
    double sum = 0; int n = 0, vmin = 9999, vmax = 0;
    int64_t t0 = esp_timer_get_time(), prevUs = t0, next = t0;
    for (;;) {
      int64_t now;
      while ((now = esp_timer_get_time()) < next) {}
      int mv = analogReadMilliVolts(WAVE_PIN);
      float t = (now - t0) * 1e-6f;
      if (t >= T) break;
      if (n > 0 && now - prevUs > maxStep) maxStep = now - prevUs;
      prevUs = now;
      float x = (float)(mv - 1650);                    // around the nominal centre (keeps the sums small)
      float c1 = cosf(6.2831853f * f * t), s1 = sinf(6.2831853f * f * t);
      float ck = c1, sk = s1;
      bv[0] = 1;
      for (int k = 1; k <= HMAX; k++) {                // cos/sin of k x angle by repeated rotation
        bv[2 * k - 1] = ck; bv[2 * k] = sk;
        float c2 = ck * c1 - sk * s1; sk = sk * c1 + ck * s1; ck = c2;
      }
      float* p = harmN;
      for (int i = 0; i < NB; i++) {
        float bi = bv[i];
        rhs[i] += bi * x;
        for (int j = i; j < NB; j++) *p++ += bi * bv[j];
      }
      sum += x; n++;
      if (mv < vmin) vmin = mv;
      if (mv > vmax) vmax = mv;
      next += stepUs;
      if (next < now) next = now + stepUs;             // fell behind (core held up): carry on from here
    }
    if (n < 400) continue;
    if (maxStep > 5000) { Serial.printf("# harmonics: skipped, sampling was held up %lld us\n", (long long)maxStep); continue; }
    if (!cholSolve(harmN, rhs)) { Serial.println("# harmonics: skipped, fit failed"); continue; }
    float a[HMAX + 1];
    for (int k = 1; k <= HMAX; k++) {
      float fk = k * f;
      a[k] = sqrtf(rhs[2 * k - 1] * rhs[2 * k - 1] + rhs[2 * k] * rhs[2 * k]) * sqrtf(1 + (HP_HZ / fk) * (HP_HZ / fk));   // undo the high-pass
    }
    if (a[1] <= 0) continue;
    float hs = 0;
    for (int k = 2; k <= HMAX; k++) hs += a[k] * a[k];
    Harm h;
    h.us = t0;
    h.thd = 100 * sqrtf(hs) / a[1];
    for (int k = 2; k <= 7; k++) h.h[k - 2] = 100 * a[k] / a[1];
    h.mv = sqrtf(rhs[1] * rhs[1] + rhs[2] * rhs[2]) / 1.41421356f;   // 50 Hz part at the pin, rms
    Serial.printf("# harmonics: THD %.2f %% | H2 %.2f H3 %.2f H5 %.2f H7 %.2f %% | wave %.0f mV rms at D34, %.2f to %.2f V, centre %.2f V, %d samples, longest pause %lld us\n",
                  h.thd, h.h[0], h.h[1], h.h[3], h.h[5], h.mv, vmin / 1000.0, vmax / 1000.0, (sum / n + 1650) / 1000.0, n, (long long)maxStep);
    if (vmin < 150 || vmax > 3050) Serial.println("# harmonics: WARNING wave reaches the edge of the ADC range, reading clipped");
    if (h.mv < 50) {                                   // only noise on D34: nothing worth sending
      Serial.println("# harmonics: no mains wave on D34 (under 50 mV), not sent. Check C1 and the 3 x 10k chain");
      continue;
    }
    xQueueSend(harmQueue, &h, 0);
  }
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
  while (LittleFS.totalBytes() - LittleFS.usedBytes() < 60000) {   // keep ~60 KB free, drop the oldest
    String oldest = oldestFile();
    if (oldest == "") return;
    if (oldest == chunkName) { chunkName = ""; chunkReadings = 0; }
    LittleFS.remove(oldest);
  }
}

void saveOffline(const String& data, int readings, uint32_t firstSec) {
  makeRoom();
  if (chunkName == "" || chunkReadings >= CHUNK_READINGS || !LittleFS.exists(chunkName)) {
    chunkName = "/q/" + String(firstSec) + ".csv"; chunkReadings = 0;
  }
  File f = LittleFS.open(chunkName, FILE_APPEND);
  if (f) { f.print(data); f.close(); }
  chunkReadings += readings;
}

// ---------------------------------------------------------------- network (core 0)
WiFiClientSecure tls;
HTTPClient http;
bool httpOpen = false, serverUp = false;
uint32_t nextRetryMs = 0, nextBacklogMs = 0, lastWifiTry = 0, lastOkMs = 0, sent = 0, saved = 0, relayed = 0;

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

int post(Stream* s, size_t len, String* body) {
  if (!ensureHttp()) return -1;
  http.addHeader("Content-Type", "text/csv");
  http.addHeader("X-Station", stationId);
  http.addHeader("X-Token", TOKEN);
  int code = s ? http.sendRequest("POST", s, len) : http.POST(*body);
  if (code > 0) http.getString();      // read the reply so the connection can be reused
  if (code != 200) dropHttp();
  return code;
}

// while Bluetooth is on there is no memory for HTTPS: readings go to flash and upload afterwards
bool canTry() { return !bleReady && WiFi.status() == WL_CONNECTED && (serverUp || (int32_t)(millis() - nextRetryMs) >= 0); }

void sendPacket(String& packet, int count, uint32_t firstSec) {
  bool ok = false;
  if (canTry()) {
    int code = post(nullptr, 0, &packet);
    ok = code == 200;
    serverUp = ok;
    if (ok) { lastOkMs = millis(); sent += count; }
    else { nextRetryMs = millis() + 30000; Serial.printf("# upload failed (%d), saving to flash\n", code); }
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
  packet.reserve(OFFLINE_BATCH * 48);  // one allocation up front (memory is tight while Bluetooth runs)
  uint32_t nextReport = millis() + 60000;
  uint32_t wifiDownSince = millis();
  uint32_t bleNextTry = 0;
  for (;;) {
    // Watchdog: Wi-Fi down for 10 minutes and no phone connected -> restart (clears any stuck state)
    if (WiFi.status() == WL_CONNECTED) wifiDownSince = 0;
    else if (wifiDownSince == 0) wifiDownSince = millis();
    else if (millis() - wifiDownSince > 600000 && !(bleReady && bleServer.getConnectedCount() > 0)) {
      Serial.println("# WiFi down for 10 minutes, restarting");
      vTaskDelay(pdMS_TO_TICKS(500));
      ESP.restart();
    }
    bool phone = bleReady && bleServer.getConnectedCount() > 0;
    bool button = digitalRead(BOOT_BTN) == LOW;
    if (button) bleKeepUntil = millis() + BLE_BUTTON_MS;
    if (!bleReady && (int32_t)(millis() - bleNextTry) >= 0 && (button || (wifiDownSince && millis() - wifiDownSince > BLE_WIFI_WAIT_MS))) {
      Serial.println(button ? "# BOOT pressed: Bluetooth on (30 s, longer while a phone is connected)" : "# WiFi down for 45 s: Bluetooth on so a phone can fix it");
      if (httpOpen) dropHttp();                         // free the HTTPS memory first
      startBluetooth();
      if (!bleReady) {                                  // still not enough memory: pause Wi-Fi while it starts
        WiFi.disconnect(true); WiFi.mode(WIFI_OFF); vTaskDelay(pdMS_TO_TICKS(500));
        startBluetooth();
        WiFi.mode(WIFI_STA); WiFi.begin(wifiSsid.c_str(), wifiPass.c_str()); lastWifiTry = millis();
      }
      if (!bleReady) { bleKeepUntil = 0; bleNextTry = millis() + 300000; Serial.println("# Bluetooth could not start, next try in 5 minutes"); }
    }
    bool lowMem = bleReady && ESP.getFreeHeap() < 6000;   // memory nearly gone: Bluetooth off before anything crashes
    if (lowMem) { Serial.printf("# memory low (%u free): Bluetooth off\n", (unsigned)ESP.getFreeHeap()); bleNextTry = millis() + 300000; }
    if (bleReady && (lowMem || (WiFi.status() == WL_CONNECTED && !phone && (bleKeepUntil == 0 || (int32_t)(millis() - bleKeepUntil) >= 0)))) {
      bleReady = false; bleKeepUntil = 0; relayOn = false;
      vTaskDelay(pdMS_TO_TICKS(1500));                  // let the Bluetooth task finish its current line
      BLE.end(false);
      Serial.printf("# Bluetooth off, uploads resume (memory %u free)\n", (unsigned)ESP.getFreeHeap());
    }
    if (WiFi.status() != WL_CONNECTED) {
      if (httpOpen) dropHttp();
      if (millis() - lastWifiTry > 20000) {
        lastWifiTry = millis();
        Serial.printf("# WiFi retry (status %d)\n", (int)WiFi.status());
        WiFi.disconnect(); WiFi.begin(wifiSsid.c_str(), wifiPass.c_str());
      }
    }
    if (wifiPending) {                   // new Wi-Fi details arrived over Bluetooth
      char cs[33], cp[65];
      portENTER_CRITICAL(&wifiMux); memcpy(cs, pendSsid, sizeof(cs)); memcpy(cp, pendPass, sizeof(cp)); wifiPending = false; portEXIT_CRITICAL(&wifiMux);
      String ns = cs, np = cp;                       // built outside the lock (no memory allocation inside it)
      wifiSsid = ns; wifiPass = np;
      prefs.putString("ssid", ns); prefs.putString("pass", np);
      if (httpOpen) dropHttp();
      WiFi.disconnect(); WiFi.begin(wifiSsid.c_str(), wifiPass.c_str()); lastWifiTry = millis();
      Serial.printf("# new Wi-Fi saved over Bluetooth: %s\n", wifiSsid.c_str());
    }
    if (namePending) {                   // new station name arrived over Bluetooth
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
      Serial.printf("# station renamed over Bluetooth: %s -> %s, restarting\n", stationId, nn);
      vTaskDelay(pdMS_TO_TICKS(2000));   // let the phone see the note
      ESP.restart();
    }
    if ((int32_t)(millis() - nextReport) >= 0) {
      nextReport = millis() + 60000;
      Serial.printf("# %s | wifi %s | server %s | sent %u | saved %u | via phone %u | queue %u | flash files %d | time %s | gps sats %d | crystal %+.1f ppm | heap %u/%u\n",
                    stationId, WiFi.status() == WL_CONNECTED ? "ok" : "down", serverUp ? "ok" : "down",
                    sent, saved, relayed, (unsigned)uxQueueMessagesWaiting(queue), countFiles(),
                    gpsLocked() ? "GPS" : clockSet() ? "NTP" : "none", (int)gpsSats, ppsPeriodUsEma > 0 ? (ppsPeriodUsEma - 1e6) : 0.0,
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
      if (r.relayed && !canTry()) { relayed++; continue; }   // the phone uploaded this one
      double t = r.unixT > 0 ? r.unixT : unixAt(r.endUs);    // readings from before the clock was set
      char line[64];
      snprintf(line, sizeof(line), "%.3f,%.4f,%u,%u,%s,%u\n", t, r.freq, r.n, r.width, STATUS_NAME[r.status], r.d2);
      if (count == 0) firstSec = (uint32_t)t;
      packet += line; count++;
      // online: send every 5 s. Offline: collect 30 s before each flash write (fewer writes, less wear)
      if (count >= (canTry() ? PACKET_SECONDS : OFFLINE_BATCH)) { sendPacket(packet, count, firstSec); packet = ""; count = 0; }
    }
    // when the queue is nearly empty and the server is up, push one backlog file every 3 s
    if (serverUp && !bleReady && uxQueueMessagesWaiting(queue) < 3 && WiFi.status() == WL_CONNECTED &&
        (int32_t)(millis() - nextBacklogMs) >= 0) {
      nextBacklogMs = millis() + 3000;
      uploadBacklogFile();
    }
  }
}

// ---------------------------------------------------------------- Bluetooth (phone link)
// One service, three characteristics:
//   LIVE (read + notify): one line of text every second
//   WIFI (write):         "PIN:network name:password"  (the password may contain ':', the name may not)
//   NAME (write):         "PIN:newname"  e.g. 4821:lhr-01 (saved, then the board restarts with it)
//   DATA (notify):        every reading as "unix,freq,pulses,width,status,d2". A phone page that
//                         subscribes (GridPrint site, /gridprint/phone) uploads them over the phone's
//                         internet, so they are not saved here; unsubscribe -> saving resumes.
static const BLEUUID BLE_SERVICE("8d2f1000-6c1e-4b52-9a4e-1f3c5b7d9e01");
static const BLEUUID BLE_LIVE   ("8d2f1001-6c1e-4b52-9a4e-1f3c5b7d9e01");   // read + notify, one line per second
static const BLEUUID BLE_WIFI   ("8d2f1002-6c1e-4b52-9a4e-1f3c5b7d9e01");   // write "PIN:wifiname:password"
static const BLEUUID BLE_NAME   ("8d2f1003-6c1e-4b52-9a4e-1f3c5b7d9e01");   // write "PIN:newname", e.g. 4821:lhr-01
static const BLEUUID BLE_DATA   ("8d2f1004-6c1e-4b52-9a4e-1f3c5b7d9e01");   // notify: each reading as a CSV line
BLECharacteristic bleData;
BLECharacteristic bleLive;             // empty until startBluetooth() runs
char bleNote[48] = ""; uint32_t bleNoteUntil = 0;

void setNote(const char* msg) { strncpy(bleNote, msg, sizeof(bleNote) - 1); bleNote[sizeof(bleNote) - 1] = 0; bleNoteUntil = millis() + 30000; }

void onWifiWrite(BLECharacteristic& c) {
  String v = c.getStringValue();
  c.setValue((const uint8_t*)"", 0);               // never keep the password around
  v.trim();
  int a = v.indexOf(':'), b = a >= 0 ? v.indexOf(':', a + 1) : -1;
  if (a < 0 || b < 0) { setNote("format is PIN:name:password"); return; }
  if (v.substring(0, a) != String(BLE_PIN)) { setNote("wrong PIN"); return; }
  String ns = v.substring(a + 1, b), np = v.substring(b + 1);
  if (ns.length() == 0 || ns.length() > 32 || np.length() > 64) { setNote("name or password too long"); return; }
  char cs[33], cp[65];
  strncpy(cs, ns.c_str(), sizeof(cs)); cs[32] = 0;
  strncpy(cp, np.c_str(), sizeof(cp)); cp[64] = 0;
  portENTER_CRITICAL(&wifiMux);
  memcpy(pendSsid, cs, sizeof(cs)); memcpy(pendPass, cp, sizeof(cp));
  wifiPending = true;
  portEXIT_CRITICAL(&wifiMux);
  setNote("saved, connecting");
}

void onNameWrite(BLECharacteristic& c) {
  String v = c.getStringValue();
  c.setValue((const uint8_t*)"", 0);
  v.trim();
  int a = v.indexOf(':');
  if (a < 0) { setNote("format is PIN:newname"); return; }
  if (v.substring(0, a) != String(BLE_PIN)) { setNote("wrong PIN"); return; }
  String nn = v.substring(a + 1);
  nn.trim();
  if (nn.length() == 0 || nn.length() > 32) { setNote("name must be 1 to 32 characters"); return; }
  for (size_t i = 0; i < nn.length(); i++) {
    char ch = nn[i];
    if (!isalnum((unsigned char)ch) && ch != '-' && ch != '_') { setNote("name: letters, digits, - or _ only"); return; }
  }
  if (nn == String(stationId)) { setNote("already named that"); return; }
  char cn[33];
  strncpy(cn, nn.c_str(), sizeof(cn)); cn[32] = 0;
  portENTER_CRITICAL(&wifiMux);
  memcpy(pendName, cn, sizeof(cn));
  namePending = true;
  portEXIT_CRITICAL(&wifiMux);
  setNote("renamed, restarting");
}

const char* gpsText(char* buf, size_t n) {
  if (lastNmeaMs == 0 || millis() - lastNmeaMs > 5000) snprintf(buf, n, "no data (check wiring)");
  else if (gpsLocked()) snprintf(buf, n, "locked, %d sats", (int)gpsSats);
  else snprintf(buf, n, "searching, %d sats", (int)gpsSats);
  return buf;
}

void bleTask(void*) {
  char line[180], g[32], t[12];
  Reading rr; char csv[64];
  for (;;) {
    vTaskDelay(pdMS_TO_TICKS(1000));
    if (!bleReady) { xQueueReset(relayQueue); continue; }
    while (xQueueReceive(relayQueue, &rr, 0) == pdTRUE) {          // readings for the phone relay
      int k = snprintf(csv, sizeof(csv), "%.3f,%.4f,%u,%u,%s,%u", rr.unixT, rr.freq, rr.n, rr.width, STATUS_NAME[rr.status], rr.d2);
      bleData.setValue((const uint8_t*)csv, k);
      bleData.notify();
    }
    double u = liveUnix;
    if (u > 0) { time_t pk = (time_t)u + 5 * 3600; struct tm tmv; gmtime_r(&pk, &tmv); strftime(t, sizeof(t), "%H:%M:%S", &tmv); }
    else strcpy(t, "no time");
    snprintf(line, sizeof(line), "%s %s PKT | %.4f Hz %s | GPS %s | WiFi %s | server %s | queue %u%s%s",
             stationId, t, (double)liveFreq, STATUS_NAME[liveStatus], gpsText(g, sizeof(g)),
             WiFi.status() == WL_CONNECTED ? "ok" : "down", serverUp ? "ok" : "down",
             (unsigned)uxQueueMessagesWaiting(queue),
             (int32_t)(bleNoteUntil - millis()) > 0 ? " | " : "", (int32_t)(bleNoteUntil - millis()) > 0 ? bleNote : "");
    bleLive.setValue((const uint8_t*)line, strlen(line));
    if (bleLive.getSubscribedCount() > 0) bleLive.notify();
  }
}

void startBluetooth() {
  String name = String("GridPrint-") + stationId;
  BTStatus st = BLE.begin(name);
  if (!st) { Serial.printf("# Bluetooth failed to start: %s\n", st.toString()); return; }
  BLE.setMTU(185);                                      // room for the whole live line
  BLEServer srv = BLE.createServer();
  bleServer = srv;
  if (!srv) { Serial.println("# Bluetooth: could not create server"); return; }
  srv.advertiseOnDisconnect(true);                      // phone leaves -> visible again
  srv.onConnect([](BLEServer&, const BLEConnInfo&) { Serial.println("# Bluetooth: phone connected"); });
  srv.onDisconnect([](BLEServer&, const BLEConnInfo&, uint8_t reason) {
    relayOn = false;
    Serial.printf("# Bluetooth: phone disconnected (0x%02X)\n", reason);
  });
  BLEService svc = srv.createService(BLE_SERVICE);
  bleLive = svc.createCharacteristic(BLE_LIVE, BLEProperty::Read | BLEProperty::Notify, BLEPermission::ReadOpen);
  BLECharacteristic wifiChar = svc.createCharacteristic(BLE_WIFI, BLEProperty::Write, BLEPermission::WriteOpen);
  wifiChar.onWrite([](BLECharacteristic& c, const BLEConnInfo&) { onWifiWrite(c); });
  BLECharacteristic nameChar = svc.createCharacteristic(BLE_NAME, BLEProperty::Write, BLEPermission::WriteOpen);
  nameChar.onWrite([](BLECharacteristic& c, const BLEConnInfo&) { onNameWrite(c); });
  bleData = svc.createCharacteristic(BLE_DATA, BLEProperty::Read | BLEProperty::Notify, BLEPermission::ReadOpen);
  bleData.onSubscribe([](BLECharacteristic&, const BLEConnInfo&, uint16_t v) {
    relayOn = (v & 1) != 0;
    Serial.println(relayOn ? "# phone relay on: the phone uploads the readings" : "# phone relay off");
  });
  if (!svc || !bleLive || !wifiChar || !nameChar || !bleData) Serial.println("# Bluetooth: could not create service or characteristics");
  st = srv.start();
  if (!st) { Serial.printf("# Bluetooth: server start failed: %s\n", st.toString()); return; }
  BLEAdvertising adv = BLE.getAdvertising();
  adv.clearServiceUUIDs();             // Bluetooth can be started more than once per boot
  adv.addServiceUUID(BLE_SERVICE);
  adv.setScanResponse(true);
  st = BLE.startAdvertising();
  if (!st) Serial.printf("# Bluetooth: advertising failed: %s\n", st.toString());
  bleReady = true;
  Serial.printf("# Bluetooth on as %s (%s stack, %u services)\n", name.c_str(), BLE.getStackName(), (unsigned)srv.getServices().size());
}

// ---------------------------------------------------------------- status LEDs
void ledTask(void*) {
  bool phase = false; int tick = 0;
  for (;;) {
    // grid outage = the station is running on its battery: LEDs dark except a short flash every
    // ~5 s, so they do not drain the cell (lit they draw a few mA, the ESP32 itself ~100 mA)
    if (liveStatus == 2) {
      bool flash = (++tick % 15) == 0;
      digitalWrite(LED_WIFI, (flash && WiFi.status() == WL_CONNECTED) ? HIGH : LOW);
      digitalWrite(LED_BT, (flash && bleReady) ? HIGH : LOW);
      vTaskDelay(pdMS_TO_TICKS(flash ? 60 : 330));
      continue;
    }
    phase = !phase;                                       // blink at about 1.5 Hz
    bool wifi = WiFi.status() == WL_CONNECTED;
    digitalWrite(LED_WIFI, (wifi || phase) ? HIGH : LOW);
    bool bt = bleReady;
    bool phone = bt && bleServer.getConnectedCount() > 0;
    digitalWrite(LED_BT, !bt ? LOW : (phone || phase) ? HIGH : LOW);
    vTaskDelay(pdMS_TO_TICKS(330));
  }
}

// ---------------------------------------------------------------- start
void setup() {
  Serial.begin(115200);
  delay(300);
  prefs.begin("gridprint", false);
  String sid = prefs.getString("station", STATION_ID);   // saved over Bluetooth, else secrets.h
  strncpy(stationId, sid.c_str(), sizeof(stationId)); stationId[sizeof(stationId) - 1] = 0;
  Serial.printf("\n# GridPrint ESP32 station %s starting\n", stationId);
  pinMode(LED_PIN, OUTPUT);
  pinMode(LED_WIFI, OUTPUT);
  pinMode(LED_BT, OUTPUT);
  pinMode(SENSE_PIN, INPUT_PULLUP);    // internal pull-up: no resistor needed on this pin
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

  wifiSsid = prefs.getString("ssid", WIFI_SSID);       // saved over Bluetooth, else secrets.h
  wifiPass = prefs.getString("pass", WIFI_PASS);

  // Bluetooth must start before Wi-Fi on this core: started after Wi-Fi, the Bluetooth host fails to start.
  // Its advertising is paused while Wi-Fi logs in (they share one radio) and resumes afterwards.
  // Queue and tasks first, so measuring and uploading always get their memory (Bluetooth is large).
  // Each one is checked: a task that fails to start is printed instead of silently missing.
  queue = xQueueCreate(QUEUE_LEN, sizeof(Reading));
  relayQueue = xQueueCreate(20, sizeof(Reading));
  cutQueue = xQueueCreate(8, sizeof(Cut));
  harmQueue = xQueueCreate(6, sizeof(Harm));
  if (!queue || !relayQueue || !cutQueue || !harmQueue) Serial.println("# ERROR: no memory for the reading queues");
  if (xTaskCreatePinnedToCore(measureTask, "measure", 4096, nullptr, 3, nullptr, 1) != pdPASS) Serial.println("# ERROR: measure task did not start");
  if (xTaskCreatePinnedToCore(gpsTask, "gps", 3072, nullptr, 2, nullptr, 1) != pdPASS) Serial.println("# ERROR: gps task did not start");
  if (xTaskCreatePinnedToCore(harmTask, "harm", 3072, nullptr, 1, &harmHandle, 1) != pdPASS) Serial.println("# ERROR: harmonics task did not start");
  if (xTaskCreatePinnedToCore(netTask, "net", 8192, nullptr, 1, nullptr, 0) != pdPASS) Serial.println("# ERROR: network task did not start");
  if (xTaskCreatePinnedToCore(bleTask, "ble", 4096, nullptr, 1, nullptr, 0) != pdPASS) Serial.println("# ERROR: bluetooth task did not start");
  if (xTaskCreatePinnedToCore(ledTask, "leds", 2048, nullptr, 1, nullptr, 0) != pdPASS) Serial.println("# ERROR: LED task did not start");
  Serial.printf("# memory after tasks: %u free, largest block %u\n", (unsigned)ESP.getFreeHeap(), (unsigned)ESP.getMaxAllocHeap());

  pinMode(BOOT_BTN, INPUT_PULLUP);     // Bluetooth starts later, only when needed (see netTask)
  WiFi.mode(WIFI_STA);
  // Wi-Fi keeps its default modem sleep: with Bluetooth on, the ESP32 needs it to share the radio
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
