/*
 * ==============================================================================
 * GouNandi Smart Livestock Monitoring System — ESP32 Collar Firmware v5.0
 * Target Animal: Lakshmi (Cow ID: COW001 -> normalized to COW-001)
 * Device ID:     ESP32_001
 *
 * Permanent Dual-Task FreeRTOS Architecture:
 * - Core 1 (SensorAcquisitionTask): Strictly periodic 1 Hz MPU-6050 I2C reading,
 *   64-bit monotonic timestamping, unique reading_id generation, pushes into a
 *   mutex-guarded bounded ring queue (60 frames = 60s outage buffer). NEVER
 *   blocks on Wi-Fi, HTTP, DNS, or NTP.
 * - Core 0 (NetworkTransmissionTask): Non-blocking Wi-Fi auto-reconnect with
 *   exponential backoff, mDNS PC discovery, background NTP sync, and HTTP/HTTPS
 *   queue drain with idempotency keys (X-Reading-Id) & queued-age tracking.
 * - Power & Hardware Integrity: Hardware Brownout Detector remains ENABLED; logs
 *   exact esp_reset_reason() at boot (detects brownout/WDT resets honestly).
 *   Does NOT fabricate battery % without an external ADC voltage divider.
 * ==============================================================================
 */

#include <WiFi.h>
#include <WiFiClient.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <ESPmDNS.h>
#include <Wire.h>
#include <time.h>
#include <math.h>

#include "esp_system.h"
#include "esp_timer.h"
#include "esp_task_wdt.h"
#include "esp_idf_version.h"

// ==============================================================================
// 1. CENTRALIZED ENVIRONMENT & NETWORK CONFIGURATION
// ==============================================================================
const char* WIFI_SSID     = "Jhon";
const char* WIFI_PASSWORD = "klmn1234";

// Deployment Mode Switch:
//   1 = Local Development (PC running `uvicorn src.10_api:app --host 0.0.0.0 --port 8000`)
//   0 = Production Cloud  (Render HTTPS endpoint; zero local LAN dependency)
#define USE_LOCAL_SERVER 1

// Local LAN Target (used when USE_LOCAL_SERVER == 1):
// Resolves LOCAL_PC_HOSTNAME.local via mDNS automatically when DHCP IP changes;
// falls back to LOCAL_FALLBACK_IP (reserve this IP via router DHCP for best stability).
const char*    LOCAL_PC_HOSTNAME = "LAPTOP-9RQQKCVI";
const char*    LOCAL_FALLBACK_IP = "172.19.79.66";
const uint16_t LOCAL_PORT        = 8000;
const char*    INGEST_PATH       = "/sensor-data";

// Production Cloud Target (used when USE_LOCAL_SERVER == 0):
const char*    PROD_SERVER_URL   = "https://gou-nandi.onrender.com/sensor-data";

// ==============================================================================
// 2. DEVICE, ANIMAL & HARDWARE CAPABILITY CONFIGURATION
// ==============================================================================
const char* COW_ID    = "COW001";
const char* DEVICE_ID = "ESP32_001";

// Set to 1 ONLY if a physical resistor voltage divider is wired to GPIO34.
// When 0, firmware honestly reports that battery ADC hardware is not attached.
#define HAS_BATTERY_ADC 0
#define BATTERY_ADC_PIN 34

#define I2C_SDA_PIN          21
#define I2C_SCL_PIN          22
#define STATUS_LED_PIN       2

#define MPU6050_ADDR         0x68
#define MPU6050_PWR_MGMT_1   0x6B
#define MPU6050_GYRO_CONFIG  0x1B
#define MPU6050_ACCEL_CONFIG 0x1C
#define MPU6050_ACCEL_XOUT_H 0x3B
#define MPU6050_WHO_AM_I     0x75

const float ACCEL_SCALE = 16384.0f; // ±2g (AFS_SEL = 0)
const float GYRO_SCALE  = 131.0f;   // ±250 deg/s (FS_SEL = 0)

// ==============================================================================
// 3. TIMING, QUEUE & RELIABILITY CONSTANTS
// ==============================================================================
const uint32_t SAMPLE_INTERVAL_MS    = 1000;   // 1.0 Hz continuous acquisition
const size_t   QUEUE_CAPACITY        = 60;     // 60 frames (~6 KB SRAM -> 60s offline retention)
const uint8_t  MAX_ITEM_RETRIES      = 8;      // Retry limit per frame before drop
const uint32_t HTTP_TIMEOUT_LOCAL_MS = 6000;   // 6s timeout for LAN
const uint32_t HTTP_TIMEOUT_CLOUD_MS = 15000;  // 15s timeout for Render TLS cold start
const uint32_t WDT_TIMEOUT_SEC       = 30;     // Hardware TWDT covering both tasks

const char* NTP_SERVER_1        = "pool.ntp.org";
const char* NTP_SERVER_2        = "time.google.com";

// ==============================================================================
// 4. SHARED QUEUE & TELEMETRY STATE (Thread-Safe Across Core 0 & Core 1)
// ==============================================================================
struct SensorFrame {
  uint32_t seq;
  char     reading_id[48];
  uint64_t collected_uptime_ms;
  char     timestamp[32];
  bool     timestamp_valid;
  char     timestamp_source[24];
  float    accel_x;
  float    accel_y;
  float    accel_z;
  float    gyro_x;
  float    gyro_y;
  float    gyro_z;
  uint8_t  retry_count;
};

static SensorFrame g_queue[QUEUE_CAPACITY];
static size_t      g_qHead  = 0;
static size_t      g_qTail  = 0;
static size_t      g_qCount = 0;

static SemaphoreHandle_t g_queueMutex = nullptr;
static SemaphoreHandle_t g_serialMutex = nullptr;

// Diagnostics counters (updated atomically / under mutex)
static uint32_t g_bootNonce            = 0;
static uint32_t g_seqCounter           = 0;
static uint32_t g_totalSampled         = 0;
static uint32_t g_droppedQueueCount    = 0;
static uint32_t g_totalSentOk          = 0;
static uint32_t g_totalSendFailures    = 0;
static uint32_t g_totalRetries         = 0;
static uint32_t g_consecutiveHttpFails = 0;
static uint64_t g_lastSuccessUptimeMs  = 0;

static volatile bool g_ntpSynced       = false;
static volatile bool g_mpuReady        = false;
static bool          g_mdnsStarted     = false;

static unsigned long g_lastWifiRetryMs = 0;
static unsigned long g_wifiRetryDelay  = 2000;
static unsigned long g_lastHttpTryMs   = 0;
static unsigned long g_httpRetryDelay  = 0;
static unsigned long g_lastNtpRetryMs  = 0;

static char g_activeHost[64] = {0};
static char g_activeUrl[160] = {0};

static WiFiClient       g_httpClient;
static WiFiClientSecure g_httpsClient;

static inline uint64_t uptimeMs() {
  return (uint64_t)(esp_timer_get_time() / 1000ULL);
}

#define LOGF(...) do { \
  if (g_serialMutex && xSemaphoreTake(g_serialMutex, pdMS_TO_TICKS(50)) == pdTRUE) { \
    Serial.printf(__VA_ARGS__); \
    xSemaphoreGive(g_serialMutex); \
  } else { \
    Serial.printf(__VA_ARGS__); \
  } \
} while (0)

// ==============================================================================
// 5. STARTUP POWER & RESET DIAGNOSTICS (No Hidden Brownouts!)
// ==============================================================================
const char* resetReasonText(esp_reset_reason_t r) {
  switch (r) {
    case ESP_RST_POWERON:   return "POWERON (Normal cold boot)";
    case ESP_RST_EXT:       return "EXT_PIN (External reset)";
    case ESP_RST_SW:        return "SOFTWARE (ESP.restart)";
    case ESP_RST_PANIC:     return "PANIC (Exception/crash)";
    case ESP_RST_INT_WDT:   return "INT_WDT (Interrupt watchdog)";
    case ESP_RST_TASK_WDT:  return "TASK_WDT (Task watchdog timeout)";
    case ESP_RST_WDT:       return "OTHER_WDT (Hardware watchdog)";
    case ESP_RST_DEEPSLEEP: return "DEEPSLEEP (Wake from sleep)";
    case ESP_RST_BROWNOUT:  return "BROWNOUT (Voltage sag below threshold!)";
    case ESP_RST_SDIO:      return "SDIO (Reset over SDIO)";
    default:                return "UNKNOWN";
  }
}

void logPowerAndResetDiagnostics() {
  esp_reset_reason_t reason = esp_reset_reason();
  LOGF("\n================================================================\n");
  LOGF("  GouNandi ESP32 Smart Collar Firmware v5.0 (FreeRTOS Dual-Core)\n");
  LOGF("  Cow: %s | Device: %s | Mode: %s\n",
       COW_ID, DEVICE_ID, USE_LOCAL_SERVER ? "LOCAL LAN" : "RENDER CLOUD");
  LOGF("  Reset Reason : %s (%d)\n", resetReasonText(reason), (int)reason);
  if (reason == ESP_RST_BROWNOUT) {
    LOGF("  [POWER ALERT] Brownout detected! Check battery capacity, wire\n");
    LOGF("  gauge, 3.3V regulator dropout, and add 470uF cap on 3.3V/GND.\n");
  }
#if HAS_BATTERY_ADC
  int raw = analogRead(BATTERY_ADC_PIN);
  float vbat = ((float)raw / 4095.0f) * 3.3f * 2.0f;
  LOGF("  Battery ADC  : %.2f V (GPIO%d raw=%d)\n", vbat, BATTERY_ADC_PIN, raw);
#else
  LOGF("  Battery ADC  : Not wired (HAS_BATTERY_ADC=0; voltage unmeasured)\n");
#endif
  LOGF("  CPU Freq     : %u MHz | Free Heap: %u bytes | Queue: %u frames\n",
       getCpuFrequencyMhz(), ESP.getFreeHeap(), (unsigned)QUEUE_CAPACITY);
  LOGF("================================================================\n");
}

void blinkLedNonBlockingHint(uint8_t count, uint16_t onMs) {
  for (uint8_t i = 0; i < count; i++) {
    digitalWrite(STATUS_LED_PIN, HIGH);
    vTaskDelay(pdMS_TO_TICKS(onMs));
    digitalWrite(STATUS_LED_PIN, LOW);
    if (i + 1 < count) vTaskDelay(pdMS_TO_TICKS(50));
  }
}

// ==============================================================================
// 6. THREAD-SAFE BOUNDED RING QUEUE
// ==============================================================================
void queuePush(const SensorFrame& frame) {
  if (xSemaphoreTake(g_queueMutex, portMAX_DELAY) == pdTRUE) {
    if (g_qCount >= QUEUE_CAPACITY) {
      // Overflow policy: drop oldest reading so latest animal motion is never blocked
      g_qHead = (g_qHead + 1) % QUEUE_CAPACITY;
      g_qCount--;
      g_droppedQueueCount++;
      LOGF("[QUEUE OVERFLOW] RAM cap (%u) reached! Dropped oldest frame (total_dropped=%lu)\n",
           (unsigned)QUEUE_CAPACITY, (unsigned long)g_droppedQueueCount);
    }
    g_queue[g_qTail] = frame;
    g_qTail = (g_qTail + 1) % QUEUE_CAPACITY;
    g_qCount++;
    xSemaphoreGive(g_queueMutex);
  }
}

bool queuePeek(SensorFrame& outFrame, size_t& outLen) {
  bool ok = false;
  if (xSemaphoreTake(g_queueMutex, pdMS_TO_TICKS(100)) == pdTRUE) {
    outLen = g_qCount;
    if (g_qCount > 0) {
      outFrame = g_queue[g_qHead];
      ok = true;
    }
    xSemaphoreGive(g_queueMutex);
  }
  return ok;
}

void queueIncrementHeadRetry(uint8_t newRetryCount) {
  if (xSemaphoreTake(g_queueMutex, pdMS_TO_TICKS(100)) == pdTRUE) {
    if (g_qCount > 0) {
      g_queue[g_qHead].retry_count = newRetryCount;
    }
    xSemaphoreGive(g_queueMutex);
  }
}

void queuePopIfMatchesId(const char* expectedId) {
  if (xSemaphoreTake(g_queueMutex, pdMS_TO_TICKS(100)) == pdTRUE) {
    if (g_qCount > 0 && strcmp(g_queue[g_qHead].reading_id, expectedId) == 0) {
      g_qHead = (g_qHead + 1) % QUEUE_CAPACITY;
      g_qCount--;
    }
    xSemaphoreGive(g_queueMutex);
  }
}

size_t queueLength() {
  size_t len = 0;
  if (g_queueMutex && xSemaphoreTake(g_queueMutex, pdMS_TO_TICKS(50)) == pdTRUE) {
    len = g_qCount;
    xSemaphoreGive(g_queueMutex);
  }
  return len;
}

// ==============================================================================
// 7. WATCHDOG HELPER (ESP32 Arduino Core 2.x & Core 3.x Compatible)
// ==============================================================================
void initWatchdog() {
#if defined(ESP_IDF_VERSION_MAJOR) && ESP_IDF_VERSION_MAJOR >= 5
  esp_task_wdt_config_t cfg = {
    .timeout_ms = WDT_TIMEOUT_SEC * 1000,
    .idle_core_mask = 0,
    .trigger_panic = true
  };
  if (esp_task_wdt_init(&cfg) == ESP_ERR_INVALID_STATE) {
    esp_task_wdt_reconfigure(&cfg);
  }
#else
  esp_task_wdt_init(WDT_TIMEOUT_SEC, true);
#endif
}

// ==============================================================================
// 8. MPU-6050 ACQUISITION & TIMESTAMPING (Runs Independently on Core 1)
// ==============================================================================
bool writeI2cReg(uint8_t reg, uint8_t val) {
  Wire.beginTransmission(MPU6050_ADDR);
  Wire.write(reg);
  Wire.write(val);
  return Wire.endTransmission(true) == 0;
}

bool readI2cByte(uint8_t reg, uint8_t& outVal) {
  Wire.beginTransmission(MPU6050_ADDR);
  Wire.write(reg);
  if (Wire.endTransmission(false) != 0) return false;
  if (Wire.requestFrom((uint8_t)MPU6050_ADDR, (uint8_t)1, (uint8_t)true) < 1) return false;
  outVal = Wire.read();
  return true;
}

bool initMPU6050() {
  Wire.end();
  vTaskDelay(pdMS_TO_TICKS(10));
  Wire.begin(I2C_SDA_PIN, I2C_SCL_PIN, 400000);
  Wire.setTimeOut(50);
  vTaskDelay(pdMS_TO_TICKS(30));

  for (uint8_t attempt = 1; attempt <= 3; attempt++) {
    uint8_t who = 0;
    if (readI2cByte(MPU6050_WHO_AM_I, who) && (who == 0x68 || who == 0x70 || who == 0x72)) {
      if (writeI2cReg(MPU6050_PWR_MGMT_1, 0x00) &&
          writeI2cReg(MPU6050_GYRO_CONFIG, 0x00) &&
          writeI2cReg(MPU6050_ACCEL_CONFIG, 0x00)) {
        g_mpuReady = true;
        LOGF("[MPU6050] Initialized (WHO_AM_I=0x%02X, +/-2g, +/-250dps).\n", who);
        return true;
      }
    }
    vTaskDelay(pdMS_TO_TICKS(40));
  }
  g_mpuReady = false;
  LOGF("[MPU6050 ERROR] Sensor init failed on SDA=%d SCL=%d.\n", I2C_SDA_PIN, I2C_SCL_PIN);
  return false;
}

void stampFrameTime(SensorFrame& f) {
  f.collected_uptime_ms = uptimeMs();
  time_t nowEpoch = 0;
  time(&nowEpoch);
  // 1704067200 = 2024-01-01T00:00:00Z -> verifies NTP has truly synchronized
  if (nowEpoch >= 1704067200L) {
    struct tm utcTm;
    gmtime_r(&nowEpoch, &utcTm);
    strftime(f.timestamp, sizeof(f.timestamp), "%Y-%m-%dT%H:%M:%SZ", &utcTm);
    f.timestamp_valid = true;
    snprintf(f.timestamp_source, sizeof(f.timestamp_source), "ntp");
    g_ntpSynced = true;
  } else {
    g_ntpSynced = false;
    // Honest epoch sentinel (1970-01-01 + monotonic uptime) — never fabricates a current date!
    uint64_t sec = f.collected_uptime_ms / 1000ULL;
    snprintf(f.timestamp, sizeof(f.timestamp), "1970-01-01T%02llu:%02llu:%02lluZ",
             (unsigned long long)((sec / 3600ULL) % 24ULL),
             (unsigned long long)((sec / 60ULL) % 60ULL),
             (unsigned long long)(sec % 60ULL));
    f.timestamp_valid = false;
    snprintf(f.timestamp_source, sizeof(f.timestamp_source), "monotonic_uptime");
  }
}

void sensorAcquisitionTask(void* /*pvParams*/) {
  esp_task_wdt_add(NULL);
  uint8_t i2cFailStreak = 0;
  initMPU6050();

  TickType_t lastWake = xTaskGetTickCount();
  for (;;) {
    esp_task_wdt_reset();

    if (!g_mpuReady) {
      initMPU6050();
    }

    if (g_mpuReady) {
      Wire.beginTransmission(MPU6050_ADDR);
      Wire.write(MPU6050_ACCEL_XOUT_H);
      byte txErr = Wire.endTransmission(false);

      if (txErr != 0 || Wire.requestFrom((uint8_t)MPU6050_ADDR, (uint8_t)14, (uint8_t)true) < 14) {
        i2cFailStreak++;
        LOGF("[MPU6050 WARN] I2C read error=%d (streak=%u).\n", txErr, i2cFailStreak);
        if (i2cFailStreak >= 3) {
          g_mpuReady = false;
          i2cFailStreak = 0;
        }
      } else {
        int16_t raw_ax = (int16_t)((Wire.read() << 8) | Wire.read());
        int16_t raw_ay = (int16_t)((Wire.read() << 8) | Wire.read());
        int16_t raw_az = (int16_t)((Wire.read() << 8) | Wire.read());
        (void)Wire.read(); (void)Wire.read();
        int16_t raw_gx = (int16_t)((Wire.read() << 8) | Wire.read());
        int16_t raw_gy = (int16_t)((Wire.read() << 8) | Wire.read());
        int16_t raw_gz = (int16_t)((Wire.read() << 8) | Wire.read());

        if (raw_ax == 0 && raw_ay == 0 && raw_az == 0 &&
            raw_gx == 0 && raw_gy == 0 && raw_gz == 0) {
          i2cFailStreak++;
          LOGF("[MPU6050 WARN] Rejected all-zero frame (streak=%u).\n", i2cFailStreak);
          if (i2cFailStreak >= 3) {
            g_mpuReady = false;
            i2cFailStreak = 0;
          }
        } else {
          float ax = (float)raw_ax / ACCEL_SCALE;
          float ay = (float)raw_ay / ACCEL_SCALE;
          float az = (float)raw_az / ACCEL_SCALE;
          float gx = (float)raw_gx / GYRO_SCALE;
          float gy = (float)raw_gy / GYRO_SCALE;
          float gz = (float)raw_gz / GYRO_SCALE;

          if (isfinite(ax) && isfinite(ay) && isfinite(az) &&
              isfinite(gx) && isfinite(gy) && isfinite(gz)) {
            i2cFailStreak = 0;
            g_seqCounter++;
            g_totalSampled++;

            SensorFrame f;
            f.seq = g_seqCounter;
            snprintf(f.reading_id, sizeof(f.reading_id), "%s-%08lX-%lu",
                     DEVICE_ID, (unsigned long)g_bootNonce, (unsigned long)f.seq);
            f.accel_x     = ax;
            f.accel_y     = ay;
            f.accel_z     = az;
            f.gyro_x      = gx;
            f.gyro_y      = gy;
            f.gyro_z      = gz;
            f.retry_count = 0;
            stampFrameTime(f);
            queuePush(f);
          }
        }
      }
    }

    vTaskDelayUntil(&lastWake, pdMS_TO_TICKS(SAMPLE_INTERVAL_MS));
  }
}

// ==============================================================================
// 9. WI-FI, mDNS, NTP & HTTP DELIVERY (Runs Independently on Core 0)
// ==============================================================================
void resolveTargetUrl(bool forceMdns) {
#if USE_LOCAL_SERVER
  IPAddress ip;
  bool found = false;
  if (WiFi.status() == WL_CONNECTED && (forceMdns || g_activeHost[0] == '\0')) {
    if (!g_mdnsStarted) {
      g_mdnsStarted = MDNS.begin("gounandi-collar-01");
    }
    if (g_mdnsStarted) {
      ip = MDNS.queryHost(LOCAL_PC_HOSTNAME, 1200);
      if (ip != IPAddress(0, 0, 0, 0)) {
        snprintf(g_activeHost, sizeof(g_activeHost), "%s", ip.toString().c_str());
        found = true;
      }
    }
  }
  if (!found && g_activeHost[0] == '\0') {
    snprintf(g_activeHost, sizeof(g_activeHost), "%s", LOCAL_FALLBACK_IP);
  }
  snprintf(g_activeUrl, sizeof(g_activeUrl), "http://%s:%u%s",
           g_activeHost, (unsigned)LOCAL_PORT, INGEST_PATH);
  LOGF("[NET] Local target URL -> %s\n", g_activeUrl);
#else
  snprintf(g_activeUrl, sizeof(g_activeUrl), "%s", PROD_SERVER_URL);
  LOGF("[NET] Cloud target URL -> %s\n", g_activeUrl);
#endif
}

void triggerNtpSync() {
  if (WiFi.status() != WL_CONNECTED) return;
  configTime(0, 0, NTP_SERVER_1, NTP_SERVER_2); // UTC epoch directly
  g_lastNtpRetryMs = millis();
  LOGF("[NTP] Background time synchronization initiated.\n");
}

void onWiFiEvent(WiFiEvent_t event) {
  switch (event) {
    case ARDUINO_EVENT_WIFI_STA_CONNECTED:
      LOGF("[WIFI] Associated with '%s' (waiting for DHCP IP).\n", WIFI_SSID);
      break;
    case ARDUINO_EVENT_WIFI_STA_GOT_IP:
      LOGF("[WIFI] Connected! IP=%s | Gateway=%s | RSSI=%d dBm\n",
           WiFi.localIP().toString().c_str(),
           WiFi.gatewayIP().toString().c_str(),
           WiFi.RSSI());
      g_wifiRetryDelay = 2000;
      g_httpRetryDelay = 0;
      g_mdnsStarted    = false;
      g_activeHost[0]  = '\0';
      g_activeUrl[0]   = '\0';
      triggerNtpSync();
      break;
    case ARDUINO_EVENT_WIFI_STA_DISCONNECTED:
      LOGF("[WIFI] Disconnected! Acquisition continues on Core 1; auto-reconnect active.\n");
      break;
    default:
      break;
  }
}

void maintainWiFi() {
  if (WiFi.status() == WL_CONNECTED) {
    g_wifiRetryDelay = 2000;
    if (g_activeUrl[0] == '\0' || (USE_LOCAL_SERVER && g_activeHost[0] == '\0')) {
      resolveTargetUrl(true);
    }
    if (!g_ntpSynced && (millis() - g_lastNtpRetryMs >= 30000)) {
      triggerNtpSync();
    }
    return;
  }

  unsigned long now = millis();
  if (now - g_lastWifiRetryMs >= g_wifiRetryDelay) {
    g_lastWifiRetryMs = now;
    LOGF("[WIFI] Attempting reconnect to '%s' (backoff=%lums, queued=%u)...\n",
         WIFI_SSID, g_wifiRetryDelay, (unsigned)queueLength());
    WiFi.disconnect(false, false);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
    g_wifiRetryDelay = min(g_wifiRetryDelay * 2, (unsigned long)30000);
  }
}

void transmitNextQueuedFrame() {
  if (WiFi.status() != WL_CONNECTED) return;

  unsigned long nowMs = millis();
  if (g_httpRetryDelay > 0 && (nowMs - g_lastHttpTryMs < g_httpRetryDelay)) {
    return;
  }

  SensorFrame frame;
  size_t qLen = 0;
  if (!queuePeek(frame, qLen)) return;

  g_lastHttpTryMs = nowMs;
  if (g_activeUrl[0] == '\0') resolveTargetUrl(true);

  uint64_t ageMs = uptimeMs() - frame.collected_uptime_ms;

  HTTPClient http;
  bool isHttps = (strncmp(g_activeUrl, "https://", 8) == 0);
  bool began = false;

  if (isHttps) {
    g_httpsClient.setInsecure();
    g_httpsClient.setTimeout(HTTP_TIMEOUT_CLOUD_MS / 1000);
    http.setTimeout(HTTP_TIMEOUT_CLOUD_MS);
    began = http.begin(g_httpsClient, g_activeUrl);
  } else {
    http.setTimeout(HTTP_TIMEOUT_LOCAL_MS);
    began = http.begin(g_httpClient, g_activeHost, LOCAL_PORT, INGEST_PATH, false);
  }

  if (!began) {
    LOGF("[HTTP ERROR] Invalid target configuration: %s\n", g_activeUrl);
    g_httpRetryDelay = 4000;
    return;
  }

  http.setReuse(false);
  http.addHeader("Content-Type", "application/json");
  http.addHeader("X-Reading-Id", frame.reading_id);
  http.addHeader("X-Timestamp-Valid", frame.timestamp_valid ? "true" : "false");
  http.addHeader("X-Timestamp-Source", frame.timestamp_source);

  char ageBuf[24], seqBuf[16];
  snprintf(ageBuf, sizeof(ageBuf), "%llu", (unsigned long long)ageMs);
  snprintf(seqBuf, sizeof(seqBuf), "%lu", (unsigned long)frame.seq);
  http.addHeader("X-Queued-Age-Ms", ageBuf);
  http.addHeader("X-Device-Seq", seqBuf);

  char json[300];
  snprintf(
    json, sizeof(json),
    "{\"cow_id\":\"%s\",\"device_id\":\"%s\",\"timestamp\":\"%s\","
    "\"sensors\":{\"accel_x\":%.4f,\"accel_y\":%.4f,\"accel_z\":%.4f,"
    "\"gyro_x\":%.4f,\"gyro_y\":%.4f,\"gyro_z\":%.4f}}",
    COW_ID, DEVICE_ID, frame.timestamp,
    frame.accel_x, frame.accel_y, frame.accel_z,
    frame.gyro_x, frame.gyro_y, frame.gyro_z
  );

  LOGF("[POST] URL=%s | WiFi=UP(%s,%ddBm) | id=%s age=%llums q=%u | Accel[%.3f,%.3f,%.3f] Gyro[%.1f,%.1f,%.1f]\n",
       g_activeUrl, WiFi.localIP().toString().c_str(), WiFi.RSSI(),
       frame.reading_id, (unsigned long long)ageMs, (unsigned)qLen,
       frame.accel_x, frame.accel_y, frame.accel_z,
       frame.gyro_x, frame.gyro_y, frame.gyro_z);

  int httpCode = http.POST((uint8_t*)json, strlen(json));

  if (httpCode == 200 || httpCode == 201) {
    String body = http.getString();
    queuePopIfMatchesId(frame.reading_id);
    g_totalSentOk++;
    g_consecutiveHttpFails = 0;
    g_httpRetryDelay = 0;
    g_lastSuccessUptimeMs = uptimeMs();
    LOGF("[HTTP %d OK] sent=%lu fail=%lu retry=%lu q=%u | resp=%s\n",
         httpCode, (unsigned long)g_totalSentOk, (unsigned long)g_totalSendFailures,
         (unsigned long)g_totalRetries, (unsigned)queueLength(), body.c_str());
    blinkLedNonBlockingHint(1, 20);
  } else if (httpCode == 400 || httpCode == 422) {
    String errBody = http.getString();
    LOGF("[HTTP %d REJECTED] Dropping invalid frame id=%s: %s\n",
         httpCode, frame.reading_id, errBody.c_str());
    queuePopIfMatchesId(frame.reading_id);
    g_totalSendFailures++;
    g_httpRetryDelay = 500;
  } else {
    g_totalSendFailures++;
    g_consecutiveHttpFails++;
    uint8_t nextRetry = frame.retry_count + 1;
    LOGF("[HTTP FAIL] code=%d (%s) id=%s retry=%u/%u url=%s\n",
         httpCode,
         httpCode < 0 ? http.errorToString(httpCode).c_str() : "server_error",
         frame.reading_id, nextRetry, MAX_ITEM_RETRIES, g_activeUrl);

    if (httpCode < 0) {
      LOGF("[HINT] Ensure FastAPI runs on 0.0.0.0:%u at host %s and Firewall allows TCP %u.\n",
           (unsigned)LOCAL_PORT, g_activeHost, (unsigned)LOCAL_PORT);
    }

    if (nextRetry >= MAX_ITEM_RETRIES) {
      LOGF("[QUEUE DROP] Exceeded max retries for id=%s.\n", frame.reading_id);
      queuePopIfMatchesId(frame.reading_id);
    } else {
      queueIncrementHeadRetry(nextRetry);
      g_totalRetries++;
    }

#if USE_LOCAL_SERVER
    if (g_consecutiveHttpFails % 3 == 0) {
      g_activeHost[0] = '\0';
      g_activeUrl[0]  = '\0';
      resolveTargetUrl(true);
    }
#endif
    g_httpRetryDelay = (g_httpRetryDelay == 0) ? 1000 : min(g_httpRetryDelay * 2, (unsigned long)15000);
    blinkLedNonBlockingHint(2, 35);
  }

  http.end();
}

void networkTransmissionTask(void* /*pvParams*/) {
  esp_task_wdt_add(NULL);
  unsigned long lastHealthLogMs = millis();

  for (;;) {
    esp_task_wdt_reset();
    maintainWiFi();
    transmitNextQueuedFrame();

    if (millis() - lastHealthLogMs >= 30000) {
      lastHealthLogMs = millis();
      uint64_t sinceSuccessSec = g_lastSuccessUptimeMs > 0
        ? (uptimeMs() - g_lastSuccessUptimeMs) / 1000ULL : 0;
      LOGF("[DIAG] WiFi=%s RSSI=%d | Sampled=%lu Sent=%lu Fail=%lu Retry=%lu Drop=%lu Q=%u/%u | LastOK=%llus ago | NTP=%s | Heap=%u\n",
           WiFi.status() == WL_CONNECTED ? "UP" : "DOWN",
           WiFi.status() == WL_CONNECTED ? WiFi.RSSI() : 0,
           (unsigned long)g_totalSampled,
           (unsigned long)g_totalSentOk,
           (unsigned long)g_totalSendFailures,
           (unsigned long)g_totalRetries,
           (unsigned long)g_droppedQueueCount,
           (unsigned)queueLength(), (unsigned)QUEUE_CAPACITY,
           (unsigned long long)sinceSuccessSec,
           g_ntpSynced ? "SYNCED" : "UPTIME_FALLBACK",
           ESP.getFreeHeap());
    }

    vTaskDelay(pdMS_TO_TICKS(50));
  }
}

// ==============================================================================
// 10. SETUP & ENTRYPOINT
// ==============================================================================
void setup() {
  Serial.begin(115200);
  delay(250);
  pinMode(STATUS_LED_PIN, OUTPUT);
  digitalWrite(STATUS_LED_PIN, LOW);

  g_queueMutex  = xSemaphoreCreateMutex();
  g_serialMutex = xSemaphoreCreateMutex();
  g_bootNonce   = esp_random();

  logPowerAndResetDiagnostics();
  initWatchdog();

  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);
  WiFi.setTxPower(WIFI_POWER_17dBm); // Moderates TX current spikes safely without disabling brownout protection
  WiFi.setSleep(true);
  WiFi.setAutoReconnect(true);
  WiFi.onEvent(onWiFiEvent);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

  // Launch independent FreeRTOS tasks on dual cores:
  // Core 1: Strictly periodic 1 Hz I2C MPU-6050 acquisition (never blocked by network)
  // Core 0: Wi-Fi recovery, NTP sync, mDNS, and HTTP/HTTPS queue draining
  xTaskCreatePinnedToCore(sensorAcquisitionTask,   "SensorTask",  4096, NULL, 2, NULL, 1);
  xTaskCreatePinnedToCore(networkTransmissionTask, "NetworkTask", 8192, NULL, 1, NULL, 0);
}

void loop() {
  // All real-time work is handled safely by SensorTask (Core 1) and NetworkTask (Core 0)
  vTaskDelay(pdMS_TO_TICKS(1000));
}
