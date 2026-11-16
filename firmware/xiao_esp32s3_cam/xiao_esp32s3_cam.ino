/*
  ================================================================
  pyBravo network camera — Seeed Studio XIAO ESP32-S3 Sense
  ================================================================

  Implements version 2 of the camera interface described in
  docs/camera-firmware.md:

    http://<name>.local/            small status page
    http://<name>.local/capture     one JPEG (optionally ?framesize=uxga)
    http://<name>.local/info        identity and status, JSON
    http://<name>.local/control     settings (?var=...&val=...)
    http://<name>.local/speed       raw network speed test (?bytes=...)
    http://<name>.local:81/stream   live video, multipart JPEG
    UDP 7651                        discovery responder

  The name is xiaocam-<last six hex digits of the hardware address>,
  so several cameras can share a network.

  WiFi credentials live in secrets.h, which is not tracked. Copy
  secrets.h.example to secrets.h and fill it in before building.

  Arduino libraries:
    - esp32 by Espressif Systems (board package)
    - U8g2 by oliver (only when USE_OLED is 1)

  Board settings: XIAO_ESP32S3, PSRAM "OPI PSRAM".
*/

#include <Arduino.h>
#include <WiFi.h>
#include <WiFiUdp.h>
#include <ESPmDNS.h>
#include <Preferences.h>
#include <sys/time.h>

#include <lwip/sockets.h>

#include "esp_camera.h"
#include "esp_http_server.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_wifi.h"

#include "secrets.h"

// Declared up here so it exists before any function that takes one.
typedef esp_err_t (*UriHandler)(httpd_req_t *);


// ================================================================
// BUILD OPTIONS
// ================================================================

#define FIRMWARE_VERSION "2.1.0"
#define CAMERA_MODEL "xiao-esp32s3-sense"

// 1 = compile in support for the XIAOML kit's 0.42" OLED. It is
// probed at boot, so the same build runs with or without it.
#define USE_OLED 1

// GPIO that switches a light through a transistor, or -1 for none.
// Driven at 20 kHz so a rolling-shutter sensor shows no banding.
#define LIGHT_PIN -1

// 1 = compile in firmware updates over the network. They are accepted
// only when OTA_PASSWORD in secrets.h is not empty, and need a
// partition scheme with an update slot (the board's default has one).
#define ENABLE_OTA 1

// The sensor's clock. Its harmonics fall inside the 2.4 GHz WiFi band,
// so a camera whose link is poor at a strong signal may do better at
// another value. Changed with /control?var=xclk.
#define DEFAULT_XCLK_MHZ 20

// Room to copy one stream frame so the sensor is not held while the
// frame goes out over the network.
#define STREAM_COPY_BYTES (640UL * 1024UL)

// Stream defaults, used until settings are saved with /control.
#define DEFAULT_FRAMESIZE FRAMESIZE_SVGA
#define DEFAULT_QUALITY 12

#define DISCOVERY_PORT 7651
#define DISCOVERY_PROBE "pybravo-camera-discover/1"
#define SUBSCRIBE_PROBE "pybravo-camera-subscribe/1"
#define UNSUBSCRIBE_PROBE "pybravo-camera-unsubscribe/1"
#define SERVICE_NAME "pybravo-camera"

// UDP video. Each frame is cut into datagrams that fit one network
// packet, each with a fixed header. A subscription lapses unless the
// reader repeats it, so a reader that disappears stops the traffic.
#define UDP_HEADER_BYTES 28
#define UDP_PAYLOAD_BYTES 1400
#define UDP_SUBSCRIPTION_MS 3000UL

// Restart rules. A camera nobody can reach is worth less than a
// camera that restarts.
#define MAX_CAPTURE_FAILURES 10
#define WIFI_DOWN_RESTART_MS (10UL * 60UL * 1000UL)
#define CRASH_LOOP_LIMIT 3


// ================================================================
// OLED (optional)
// ================================================================

#if USE_OLED
#include <Wire.h>
#include <U8g2lib.h>
#define OLED_I2C_ADDRESS 0x3C
U8G2_SSD1306_72X40_ER_1_HW_I2C u8g2(U8G2_R2, U8X8_PIN_NONE);
bool oledPresent = false;
#else
const bool oledPresent = false;
#endif

#if ENABLE_OTA
#include <ArduinoOTA.h>
#endif


// ================================================================
// XIAO ESP32-S3 SENSE CAMERA PINS
// ================================================================

#define PWDN_GPIO_NUM  -1
#define RESET_GPIO_NUM -1
#define XCLK_GPIO_NUM  10
#define SIOD_GPIO_NUM  40
#define SIOC_GPIO_NUM  39
#define Y9_GPIO_NUM    48
#define Y8_GPIO_NUM    11
#define Y7_GPIO_NUM    12
#define Y6_GPIO_NUM    14
#define Y5_GPIO_NUM    16
#define Y4_GPIO_NUM    18
#define Y3_GPIO_NUM    17
#define Y2_GPIO_NUM    15
#define VSYNC_GPIO_NUM 38
#define HREF_GPIO_NUM  47
#define PCLK_GPIO_NUM  13


// ================================================================
// SETTINGS
// ================================================================

struct CameraSettings
{
  int framesize;
  int quality;
  int brightness;
  int contrast;
  int saturation;
  int hmirror;
  int vflip;
  int aec;
  int aecValue;
  int agc;
  int agcGain;
  int awb;
  int light;
  int xclkMhz;
  int txPower;
};

static CameraSettings settings;

static void loadDefaultSettings()
{
  settings.framesize = DEFAULT_FRAMESIZE;
  settings.quality = DEFAULT_QUALITY;
  settings.brightness = 0;
  settings.contrast = 0;
  settings.saturation = 0;
  settings.hmirror = 0;
  settings.vflip = 0;
  settings.aec = 1;
  settings.aecValue = 300;
  settings.agc = 1;
  settings.agcGain = 0;
  settings.awb = 1;
  settings.light = 0;
  settings.xclkMhz = DEFAULT_XCLK_MHZ;
  settings.txPower = 0;
}


// ================================================================
// STATE
// ================================================================

static Preferences prefs;
static WiFiUDP discoveryUdp;

static httpd_handle_t webServer = NULL;
static httpd_handle_t streamServer = NULL;

// Serialises the sensor: a mode change for a large still must not
// overlap a stream frame.
static SemaphoreHandle_t cameraMutex = NULL;

static char cameraId[13] = "000000000000";
static char hostName[24] = "xiaocam";

// The largest frame size the frame buffers were allocated for.
static int maxFramesize = FRAMESIZE_UXGA;

static volatile bool streamActive = false;
static volatile bool kickRequested = false;

// UDP video subscriber. The address is kept in network byte order.
static volatile uint32_t udpSubscriberIp = 0;
static volatile uint16_t udpSubscriberPort = 0;
static volatile uint32_t udpSubscriberSeen = 0;
static volatile uint32_t udpMinIntervalMs = 0;
static volatile bool udpActive = false;
static volatile uint32_t udpFpsTenths = 0;
static volatile uint32_t frameSeq = 0;
static volatile uint32_t fpsTenths = 0;
static volatile uint32_t captureFailures = 0;

// Link measurements, reported by /info so a slow camera can say why.
static volatile uint32_t wifiDisconnects = 0;
static volatile uint32_t wifiLastDisconnectReason = 0;
static volatile uint32_t sendMsTenths = 0;
static volatile uint32_t sendMsMax = 0;
static volatile uint32_t grabMsTenths = 0;

// False while the sensor and its clock are stopped for a link test.
static volatile bool sensorRunning = true;
static volatile bool otaActive = false;

// Kept so the sensor can be restarted with another clock.
static camera_config_t cameraConfig = {};

static uint8_t *streamCopy = NULL;

static bool wifiWasConnected = false;
static bool crashLoopCleared = false;
static unsigned long lastWiFiCheck = 0;
static unsigned long lastReconnectAttempt = 0;
static unsigned long wifiDownSince = 0;


static uint32_t nextFrameSeq()
{
  uint32_t next = frameSeq + 1;
  frameSeq = next;
  return next;
}

static void noteCaptureFailure()
{
  captureFailures = captureFailures + 1;
}


// ================================================================
// OLED
// ================================================================

#if USE_OLED
static bool detectOLED()
{
  Wire.begin();
  Wire.setTimeOut(50);
  Wire.beginTransmission(OLED_I2C_ADDRESS);
  return Wire.endTransmission() == 0;
}
#endif

static void oledDisplay(const String &line1, const String &line2 = "", const String &line3 = "")
{
#if USE_OLED
  if (!oledPresent)
  {
    return;
  }

  u8g2.firstPage();
  do
  {
    // Small enough for a full IPv4 address on a 72-pixel display.
    u8g2.setFont(u8g2_font_4x6_tr);
    u8g2.drawFrame(0, 0, 72, 40);
    u8g2.setCursor(4, 10);
    u8g2.print(line1);
    u8g2.setCursor(4, 21);
    u8g2.print(line2);
    u8g2.setCursor(4, 32);
    u8g2.print(line3);
  } while (u8g2.nextPage());
#else
  (void)line1;
  (void)line2;
  (void)line3;
#endif
}

static void oledOnline()
{
  oledDisplay("CAM LIVE", hostName, WiFi.localIP().toString());
}


// ================================================================
// FRAME SIZES
// ================================================================

struct FramesizeName
{
  const char *name;
  framesize_t size;
};

static const FramesizeName FRAMESIZE_NAMES[] = {
  {"qvga", FRAMESIZE_QVGA},
  {"cif", FRAMESIZE_CIF},
  {"hvga", FRAMESIZE_HVGA},
  {"vga", FRAMESIZE_VGA},
  {"svga", FRAMESIZE_SVGA},
  {"xga", FRAMESIZE_XGA},
  {"hd", FRAMESIZE_HD},
  {"sxga", FRAMESIZE_SXGA},
  {"uxga", FRAMESIZE_UXGA},
};

static const size_t FRAMESIZE_NAME_COUNT = sizeof(FRAMESIZE_NAMES) / sizeof(FRAMESIZE_NAMES[0]);

// A frame size from its name or its number, or -1 when it is not one
// this camera can deliver.
static int parseFramesize(const char *text)
{
  int value = -1;

  for (size_t i = 0; i < FRAMESIZE_NAME_COUNT; i++)
  {
    if (strcasecmp(text, FRAMESIZE_NAMES[i].name) == 0)
    {
      value = FRAMESIZE_NAMES[i].size;
      break;
    }
  }

  if (value < 0 && text[0] >= '0' && text[0] <= '9')
  {
    int number = atoi(text);

    for (size_t i = 0; i < FRAMESIZE_NAME_COUNT; i++)
    {
      if (number == FRAMESIZE_NAMES[i].size)
      {
        value = number;
        break;
      }
    }
  }

  if (value > maxFramesize)
  {
    return -1;
  }

  return value;
}


// ================================================================
// CLOCK
// ================================================================

// The camera clock: seconds since the camera started. The camera
// driver stamps each frame from the high-resolution timer, so /info
// "time" reads that same timer and a reader can line the two up.
static void formatTimeval(const struct timeval &tv, char *out, size_t cap)
{
  snprintf(out, cap, "%lld.%06ld", (long long)tv.tv_sec, (long)tv.tv_usec);
}

static void formatNow(char *out, size_t cap)
{
  int64_t micros = esp_timer_get_time();

  snprintf(
    out,
    cap,
    "%lld.%06ld",
    (long long)(micros / 1000000LL),
    (long)(micros % 1000000LL)
  );
}


// ================================================================
// JPEG LENGTH
// ================================================================

// The camera driver sometimes returns a buffer holding several frames
// back to back and reports their combined length. Sending that would
// multiply the bytes on the network for nothing, so every frame is
// cut to the first complete picture: the one the timestamp belongs to.
//
// Walks the header segments to the start of the picture data, then
// looks for the end marker. Inside picture data an 0xFF byte is always
// followed by 0x00 or a restart marker, so the first 0xFF 0xD9 is the
// real end.
static size_t firstJpegLength(const uint8_t *data, size_t length)
{
  if (length < 4 || data[0] != 0xFF || data[1] != 0xD8)
  {
    return length;
  }

  size_t index = 2;

  while (index + 4 <= length)
  {
    if (data[index] != 0xFF)
    {
      return length;
    }

    uint8_t marker = data[index + 1];

    if (marker == 0xFF)
    {
      index++;
      continue;
    }

    if (marker == 0xD9)
    {
      return index + 2;
    }

    size_t segment = ((size_t)data[index + 2] << 8) | data[index + 3];

    if (segment < 2)
    {
      return length;
    }

    index += 2 + segment;

    if (marker == 0xDA)
    {
      break;
    }
  }

  while (index + 1 < length)
  {
    const uint8_t *hit = (const uint8_t *)memchr(data + index, 0xFF, length - 1 - index);

    if (!hit)
    {
      return length;
    }

    index = (size_t)(hit - data);

    uint8_t next = data[index + 1];

    if (next == 0xD9)
    {
      return index + 2;
    }

    index += (next == 0xFF) ? 1 : 2;
  }

  return length;
}


// ================================================================
// SENSOR
// ================================================================

static const char *sensorName()
{
  sensor_t *sensor = esp_camera_sensor_get();

  if (!sensor)
  {
    return "none";
  }

  switch (sensor->id.PID)
  {
    case OV2640_PID:
      return "OV2640";
    case OV3660_PID:
      return "OV3660";
    case OV5640_PID:
      return "OV5640";
    default:
      return "unknown";
  }
}

// Call with cameraMutex held.
static void applySettingsLocked()
{
  sensor_t *sensor = esp_camera_sensor_get();

  if (!sensor)
  {
    return;
  }

  sensor->set_framesize(sensor, (framesize_t)settings.framesize);
  sensor->set_quality(sensor, settings.quality);
  sensor->set_brightness(sensor, settings.brightness);
  sensor->set_contrast(sensor, settings.contrast);
  sensor->set_saturation(sensor, settings.saturation);
  sensor->set_hmirror(sensor, settings.hmirror);
  sensor->set_vflip(sensor, settings.vflip);
  sensor->set_exposure_ctrl(sensor, settings.aec);
  sensor->set_gain_ctrl(sensor, settings.agc);
  sensor->set_whitebal(sensor, settings.awb);

  if (!settings.aec)
  {
    sensor->set_aec_value(sensor, settings.aecValue);
  }

  if (!settings.agc)
  {
    sensor->set_agc_gain(sensor, settings.agcGain);
  }
}

// Call with cameraMutex held. Frames queued before a mode change are
// the old size or half-exposed.
static void discardFramesLocked(int count)
{
  for (int i = 0; i < count; i++)
  {
    camera_fb_t *fb = esp_camera_fb_get();

    if (fb)
    {
      esp_camera_fb_return(fb);
    }
  }
}

static void applyLight()
{
#if LIGHT_PIN >= 0
  ledcWrite(LIGHT_PIN, settings.light);
#endif
}

static void setupLight()
{
#if LIGHT_PIN >= 0
  // Channel 4 keeps clear of the camera clock on channel 0.
  ledcAttachChannel(LIGHT_PIN, 20000, 8, 4);
  applyLight();
#endif
}


// ================================================================
// SAVED SETTINGS
// ================================================================

static void saveSettings()
{
  prefs.putInt("fs", settings.framesize);
  prefs.putInt("q", settings.quality);
  prefs.putInt("br", settings.brightness);
  prefs.putInt("ct", settings.contrast);
  prefs.putInt("sa", settings.saturation);
  prefs.putInt("hm", settings.hmirror);
  prefs.putInt("vf", settings.vflip);
  prefs.putInt("aec", settings.aec);
  prefs.putInt("aecv", settings.aecValue);
  prefs.putInt("agc", settings.agc);
  prefs.putInt("agcg", settings.agcGain);
  prefs.putInt("awb", settings.awb);
  prefs.putInt("light", settings.light);
  prefs.putInt("xclk", settings.xclkMhz);
  prefs.putInt("txp", settings.txPower);
  prefs.putBool("saved", true);
}

static void loadSavedSettings()
{
  if (!prefs.getBool("saved", false))
  {
    return;
  }

  settings.framesize = prefs.getInt("fs", settings.framesize);
  settings.quality = prefs.getInt("q", settings.quality);
  settings.brightness = prefs.getInt("br", settings.brightness);
  settings.contrast = prefs.getInt("ct", settings.contrast);
  settings.saturation = prefs.getInt("sa", settings.saturation);
  settings.hmirror = prefs.getInt("hm", settings.hmirror);
  settings.vflip = prefs.getInt("vf", settings.vflip);
  settings.aec = prefs.getInt("aec", settings.aec);
  settings.aecValue = prefs.getInt("aecv", settings.aecValue);
  settings.agc = prefs.getInt("agc", settings.agc);
  settings.agcGain = prefs.getInt("agcg", settings.agcGain);
  settings.awb = prefs.getInt("awb", settings.awb);
  settings.light = prefs.getInt("light", settings.light);
  settings.xclkMhz = constrain(prefs.getInt("xclk", settings.xclkMhz), 6, 24);
  settings.txPower = constrain(prefs.getInt("txp", settings.txPower), 0, 20);

  if (settings.framesize > maxFramesize || settings.framesize < 0)
  {
    settings.framesize = DEFAULT_FRAMESIZE;
  }
}

// A setting that crashes the camera at boot would otherwise crash it
// on every boot. After a few crashes in a row, start from defaults.
static bool crashLoopDetected()
{
  esp_reset_reason_t reason = esp_reset_reason();

  bool crashed =
    reason == ESP_RST_PANIC ||
    reason == ESP_RST_INT_WDT ||
    reason == ESP_RST_TASK_WDT ||
    reason == ESP_RST_WDT;

  int crashes = crashed ? prefs.getInt("crashes", 0) + 1 : 0;

  prefs.putInt("crashes", crashes);

  return crashes >= CRASH_LOOP_LIMIT;
}


// ================================================================
// INFO JSON
// ================================================================

static bool otaEnabled()
{
#if ENABLE_OTA
  return strlen(OTA_PASSWORD) > 0;
#else
  return false;
#endif
}

static size_t buildInfoJson(char *out, size_t cap)
{
  sensor_t *sensor = esp_camera_sensor_get();

  int framesize = sensor ? sensor->status.framesize : settings.framesize;
  int width = resolution[framesize].width;
  int height = resolution[framesize].height;

  char now[32];
  formatNow(now, sizeof(now));

  uint32_t fps = streamActive ? fpsTenths : 0;

  // What the link is doing, as far as this end can tell.
  wifi_ap_record_t ap = {};
  bool joined = esp_wifi_sta_get_ap_info(&ap) == ESP_OK;
  wifi_ps_type_t powerSave = WIFI_PS_NONE;
  int8_t txQuarterDbm = 0;

  esp_wifi_get_ps(&powerSave);
  esp_wifi_get_max_tx_power(&txQuarterDbm);

  const char *phy = !joined ? "none" : ap.phy_11n ? "n" : ap.phy_11g ? "g" : ap.phy_11b ? "b" : "other";
  uint32_t sendTenths = streamActive ? sendMsTenths : 0;
  uint32_t grabTenths = streamActive ? grabMsTenths : 0;

  int written = snprintf(
    out,
    cap,
    "{\"service\":\"" SERVICE_NAME "\",\"api\":2,"
    "\"id\":\"%s\",\"name\":\"%s\","
    "\"firmware\":\"" FIRMWARE_VERSION "\",\"model\":\"" CAMERA_MODEL "\","
    "\"sensor\":\"%s\",\"ip\":\"%s\","
    "\"http_port\":80,\"stream_port\":81,"
    "\"stream_path\":\"/stream\",\"capture_path\":\"/capture\","
    "\"width\":%d,\"height\":%d,\"quality\":%d,"
    "\"fps\":%lu.%lu,\"streaming\":%s,"
    "\"rssi\":%d,\"uptime_s\":%lu,"
    "\"free_heap\":%lu,\"free_psram\":%lu,"
    "\"aec\":%d,\"agc\":%d,\"awb\":%d,\"light\":%d,"
    "\"udp_stream\":true,\"udp_streaming\":%s,\"udp_fps\":%lu.%lu,"
    "\"reset_reason\":%d,\"sensor_on\":%s,\"xclk_mhz\":%d,"
    "\"wifi_channel\":%d,\"wifi_phy\":\"%s\",\"wifi_ps\":%d,\"wifi_tx_dbm\":%d,"
    "\"wifi_disconnects\":%lu,\"wifi_last_disconnect\":%lu,"
    "\"send_ms\":%lu.%lu,\"send_ms_max\":%lu,\"grab_ms\":%lu.%lu,"
    "\"ota\":%s,"
    "\"time\":%s}",
    cameraId,
    hostName,
    sensorName(),
    WiFi.localIP().toString().c_str(),
    width,
    height,
    sensor ? sensor->status.quality : settings.quality,
    (unsigned long)(fps / 10),
    (unsigned long)(fps % 10),
    streamActive ? "true" : "false",
    (int)WiFi.RSSI(),
    (unsigned long)(millis() / 1000UL),
    (unsigned long)ESP.getFreeHeap(),
    (unsigned long)ESP.getFreePsram(),
    settings.aec,
    settings.agc,
    settings.awb,
    settings.light,
    udpActive ? "true" : "false",
    (unsigned long)(udpFpsTenths / 10),
    (unsigned long)(udpFpsTenths % 10),
    (int)esp_reset_reason(),
    sensorRunning ? "true" : "false",
    settings.xclkMhz,
    joined ? (int)ap.primary : 0,
    phy,
    (int)powerSave,
    (int)(txQuarterDbm / 4),
    (unsigned long)wifiDisconnects,
    (unsigned long)wifiLastDisconnectReason,
    (unsigned long)(sendTenths / 10),
    (unsigned long)(sendTenths % 10),
    (unsigned long)sendMsMax,
    (unsigned long)(grabTenths / 10),
    (unsigned long)(grabTenths % 10),
    otaEnabled() ? "true" : "false",
    now
  );

  if (written < 0)
  {
    return 0;
  }

  return (size_t)written < cap ? (size_t)written : cap - 1;
}


// ================================================================
// WEB PAGE
// ================================================================

// The page refreshes a still picture instead of opening the stream:
// the stream has one reader, and that reader should be pyBravo.
static const char INDEX_HTML[] PROGMEM = R"rawliteral(
<!DOCTYPE html>
<html>
<head>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>pyBravo camera</title>
<style>
body { margin: 0; padding: 16px; background: #111; color: #eee;
       font-family: Arial, Helvetica, sans-serif; text-align: center; }
h1 { font-size: 20px; }
#camera { width: 95%; max-width: 1000px; height: auto; border-radius: 8px; }
pre { text-align: left; display: inline-block; font-size: 12px; color: #9c9; }
a { color: #9cf; margin: 0 8px; }
</style>
</head>
<body>
<h1 id="name">pyBravo camera</h1>
<img id="camera"/>
<p>
<a href="/capture" target="_blank">Capture</a>
<a href="/capture?framesize=uxga" target="_blank">Full-size capture</a>
<a href="/info" target="_blank">Info</a>
</p>
<pre id="info"></pre>
<script>
const image = document.getElementById("camera");
function refresh() { image.src = "/capture?t=" + Date.now(); }
image.onload = () => setTimeout(refresh, 2000);
image.onerror = () => setTimeout(refresh, 5000);
refresh();
fetch("/info").then(r => r.json()).then(info => {
  document.getElementById("name").textContent = info.name;
  document.getElementById("info").textContent = JSON.stringify(info, null, 2);
});
</script>
</body>
</html>
)rawliteral";

static void setCommonHeaders(httpd_req_t *req)
{
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
}

static esp_err_t indexHandler(httpd_req_t *req)
{
  httpd_resp_set_type(req, "text/html");
  setCommonHeaders(req);
  return httpd_resp_send(req, INDEX_HTML, HTTPD_RESP_USE_STRLEN);
}

static esp_err_t sendInfo(httpd_req_t *req)
{
  char json[1152];
  size_t length = buildInfoJson(json, sizeof(json));

  httpd_resp_set_type(req, "application/json");
  setCommonHeaders(req);
  return httpd_resp_send(req, json, length);
}

static esp_err_t infoHandler(httpd_req_t *req)
{
  return sendInfo(req);
}

static esp_err_t sendError(httpd_req_t *req, const char *status, const char *message)
{
  httpd_resp_set_status(req, status);
  httpd_resp_set_type(req, "application/json");
  setCommonHeaders(req);
  return httpd_resp_send(req, message, HTTPD_RESP_USE_STRLEN);
}


// ================================================================
// SINGLE CAPTURE
// ================================================================

static esp_err_t captureHandler(httpd_req_t *req)
{
  char query[96];
  char value[16];
  int wanted = -1;
  int settle = 2;

  if (httpd_req_get_url_query_str(req, query, sizeof(query)) == ESP_OK)
  {
    if (httpd_query_key_value(query, "framesize", value, sizeof(value)) == ESP_OK)
    {
      wanted = parseFramesize(value);

      if (wanted < 0)
      {
        return sendError(req, "400 Bad Request", "{\"error\":\"unknown framesize\"}");
      }
    }

    if (httpd_query_key_value(query, "settle", value, sizeof(value)) == ESP_OK)
    {
      settle = constrain(atoi(value), 0, 8);
    }
  }

  if (xSemaphoreTake(cameraMutex, pdMS_TO_TICKS(6000)) != pdTRUE)
  {
    return sendError(req, "503 Service Unavailable", "{\"error\":\"camera busy\"}");
  }

  if (!sensorRunning)
  {
    xSemaphoreGive(cameraMutex);
    return sendError(req, "503 Service Unavailable", "{\"error\":\"sensor stopped\"}");
  }

  sensor_t *sensor = esp_camera_sensor_get();
  framesize_t previous = sensor->status.framesize;
  bool switched = wanted >= 0 && wanted != (int)previous;

  if (switched)
  {
    sensor->set_framesize(sensor, (framesize_t)wanted);
    discardFramesLocked(settle);
  }

  camera_fb_t *fb = esp_camera_fb_get();
  esp_err_t result = ESP_FAIL;

  if (fb)
  {
    // Header values must stay valid until the response is sent.
    char timestamp[32];
    char sequence[16];

    formatTimeval(fb->timestamp, timestamp, sizeof(timestamp));
    snprintf(sequence, sizeof(sequence), "%lu", (unsigned long)nextFrameSeq());

    httpd_resp_set_type(req, "image/jpeg");
    httpd_resp_set_hdr(req, "Content-Disposition", "inline; filename=capture.jpg");
    httpd_resp_set_hdr(req, "X-Timestamp", timestamp);
    httpd_resp_set_hdr(req, "X-Seq", sequence);
    setCommonHeaders(req);

    result = httpd_resp_send(req, (const char *)fb->buf, firstJpegLength(fb->buf, fb->len));

    esp_camera_fb_return(fb);
    captureFailures = 0;
  }
  else
  {
    noteCaptureFailure();
    Serial.println("Camera capture failed");
  }

  if (switched)
  {
    sensor->set_framesize(sensor, previous);
    discardFramesLocked(1);
  }

  xSemaphoreGive(cameraMutex);

  if (!fb)
  {
    return sendError(req, "500 Internal Server Error", "{\"error\":\"capture failed\"}");
  }

  return result;
}


// ================================================================
// SENSOR SPEED TEST
// ================================================================

// Grabs frames back to back without sending them, so the answer is
// how fast the sensor delivers at the current settings with the
// network taken out of the picture.
static esp_err_t benchHandler(httpd_req_t *req)
{
  char query[48];
  char value[12];
  int frames = 20;

  if (
    httpd_req_get_url_query_str(req, query, sizeof(query)) == ESP_OK &&
    httpd_query_key_value(query, "frames", value, sizeof(value)) == ESP_OK
  )
  {
    frames = constrain(atoi(value), 1, 100);
  }

  if (xSemaphoreTake(cameraMutex, pdMS_TO_TICKS(6000)) != pdTRUE)
  {
    return sendError(req, "503 Service Unavailable", "{\"error\":\"camera busy\"}");
  }

  if (!sensorRunning)
  {
    xSemaphoreGive(cameraMutex);
    return sendError(req, "503 Service Unavailable", "{\"error\":\"sensor stopped\"}");
  }

  // The first frame may already be waiting; start timing after it.
  discardFramesLocked(1);

  int64_t start = esp_timer_get_time();
  uint32_t bytes = 0;
  uint32_t rawBytes = 0;
  int got = 0;
  int width = 0;
  int height = 0;

  for (int i = 0; i < frames; i++)
  {
    camera_fb_t *fb = esp_camera_fb_get();

    if (!fb)
    {
      continue;
    }

    bytes += firstJpegLength(fb->buf, fb->len);
    rawBytes += fb->len;
    width = fb->width;
    height = fb->height;
    got++;
    esp_camera_fb_return(fb);
  }

  uint32_t elapsedMs = (uint32_t)((esp_timer_get_time() - start) / 1000LL);

  xSemaphoreGive(cameraMutex);

  uint32_t tenths = elapsedMs > 0 ? (uint32_t)(got * 10000UL / elapsedMs) : 0;

  char json[256];
  int length = snprintf(
    json,
    sizeof(json),
    "{\"frames\":%d,\"ms\":%lu,\"fps\":%lu.%lu,\"bytes_avg\":%lu,\"buffer_bytes_avg\":%lu,\"width\":%d,\"height\":%d}",
    got,
    (unsigned long)elapsedMs,
    (unsigned long)(tenths / 10),
    (unsigned long)(tenths % 10),
    (unsigned long)(got > 0 ? bytes / got : 0),
    (unsigned long)(got > 0 ? rawBytes / got : 0),
    width,
    height
  );

  httpd_resp_set_type(req, "application/json");
  setCommonHeaders(req);
  return httpd_resp_send(req, json, length);
}


// ================================================================
// NETWORK SPEED TEST
// ================================================================

// Sends bytes as fast as the link takes them, with the camera taken
// out of the picture. Time it from the other end:
//   curl -o /dev/null -w '%{speed_download}' http://<camera>/speed
static esp_err_t speedHandler(httpd_req_t *req)
{
  static uint8_t block[4096];
  char query[48];
  char value[16];
  uint32_t bytes = 262144;

  if (
    httpd_req_get_url_query_str(req, query, sizeof(query)) == ESP_OK &&
    httpd_query_key_value(query, "bytes", value, sizeof(value)) == ESP_OK
  )
  {
    bytes = (uint32_t)constrain(atol(value), 4096L, 4L * 1024L * 1024L);
  }

  memset(block, 0x55, sizeof(block));

  httpd_resp_set_type(req, "application/octet-stream");
  setCommonHeaders(req);

  while (bytes > 0)
  {
    size_t chunk = bytes > sizeof(block) ? sizeof(block) : bytes;

    if (httpd_resp_send_chunk(req, (const char *)block, chunk) != ESP_OK)
    {
      return ESP_FAIL;
    }

    bytes -= chunk;
  }

  return httpd_resp_send_chunk(req, NULL, 0);
}


// ================================================================
// SENSOR CLOCK AND RADIO
// ================================================================

static void applyTxPower()
{
  if (settings.txPower > 0)
  {
    // The radio takes quarter-dBm steps.
    esp_wifi_set_max_tx_power((int8_t)(settings.txPower * 4));
  }
}

// Call with cameraMutex held. Stops the sensor and its clock.
static void stopSensorLocked()
{
  if (sensorRunning)
  {
    esp_camera_deinit();
    sensorRunning = false;
  }
}

// Call with cameraMutex held. Starts the sensor at the clock in the
// settings, falling back to the default clock if that one fails.
static bool startSensorLocked()
{
  if (sensorRunning)
  {
    esp_camera_deinit();
    sensorRunning = false;
  }

  cameraConfig.xclk_freq_hz = settings.xclkMhz * 1000000;

  if (esp_camera_init(&cameraConfig) != ESP_OK)
  {
    Serial.printf("Sensor did not start at %d MHz, going back to %d MHz\n", settings.xclkMhz, DEFAULT_XCLK_MHZ);
    settings.xclkMhz = DEFAULT_XCLK_MHZ;
    cameraConfig.xclk_freq_hz = DEFAULT_XCLK_MHZ * 1000000;

    if (esp_camera_init(&cameraConfig) != ESP_OK)
    {
      return false;
    }
  }

  sensorRunning = true;
  applySettingsLocked();
  discardFramesLocked(2);
  return true;
}


// ================================================================
// CONTROL
// ================================================================

static bool tokenAccepted(httpd_req_t *req)
{
  if (strlen(CONTROL_TOKEN) == 0)
  {
    return true;
  }

  char token[64];

  if (httpd_req_get_hdr_value_str(req, "X-Camera-Token", token, sizeof(token)) != ESP_OK)
  {
    return false;
  }

  return strcmp(token, CONTROL_TOKEN) == 0;
}

// Applies one setting. Returns false when the name or value is not
// accepted.
static bool applyControl(const char *var, const char *valueText)
{
  int value = atoi(valueText);

  if (strcmp(var, "framesize") == 0)
  {
    int size = parseFramesize(valueText);

    if (size < 0)
    {
      return false;
    }

    settings.framesize = size;
  }
  else if (strcmp(var, "quality") == 0)
  {
    settings.quality = constrain(value, 4, 63);
  }
  else if (strcmp(var, "brightness") == 0)
  {
    settings.brightness = constrain(value, -2, 2);
  }
  else if (strcmp(var, "contrast") == 0)
  {
    settings.contrast = constrain(value, -2, 2);
  }
  else if (strcmp(var, "saturation") == 0)
  {
    settings.saturation = constrain(value, -2, 2);
  }
  else if (strcmp(var, "hmirror") == 0)
  {
    settings.hmirror = value ? 1 : 0;
  }
  else if (strcmp(var, "vflip") == 0)
  {
    settings.vflip = value ? 1 : 0;
  }
  else if (strcmp(var, "aec") == 0)
  {
    settings.aec = value ? 1 : 0;
  }
  else if (strcmp(var, "aec_value") == 0)
  {
    settings.aecValue = constrain(value, 0, 1200);
  }
  else if (strcmp(var, "agc") == 0)
  {
    settings.agc = value ? 1 : 0;
  }
  else if (strcmp(var, "agc_gain") == 0)
  {
    settings.agcGain = constrain(value, 0, 30);
  }
  else if (strcmp(var, "awb") == 0)
  {
    settings.awb = value ? 1 : 0;
  }
  else if (strcmp(var, "light") == 0)
  {
    settings.light = constrain(value, 0, 255);
    applyLight();
    return true;
  }
  else if (strcmp(var, "txpower") == 0)
  {
    // 0 leaves the radio at its default; otherwise dBm.
    settings.txPower = value <= 0 ? 0 : constrain(value, 2, 20);

    if (settings.txPower > 0)
    {
      applyTxPower();
    }
    else
    {
      esp_wifi_set_max_tx_power(80);
    }

    return true;
  }
  else if (strcmp(var, "wifi_ps") == 0)
  {
    // For testing only: 0 none, 1 light, 2 deep. Not saved.
    esp_wifi_set_ps(value <= 0 ? WIFI_PS_NONE : value == 1 ? WIFI_PS_MIN_MODEM : WIFI_PS_MAX_MODEM);
    return true;
  }
  else if (strcmp(var, "sensor") == 0 || strcmp(var, "xclk") == 0)
  {
    // Stop or start the sensor and its clock, or restart it at another
    // clock. With the sensor stopped, /speed shows what the link does
    // without the sensor's clock running beside the antenna.
    if (xSemaphoreTake(cameraMutex, pdMS_TO_TICKS(8000)) != pdTRUE)
    {
      return false;
    }

    bool ok = true;

    if (strcmp(var, "xclk") == 0)
    {
      settings.xclkMhz = constrain(value, 6, 24);
      ok = startSensorLocked();
    }
    else if (value)
    {
      ok = startSensorLocked();
    }
    else
    {
      stopSensorLocked();
    }

    xSemaphoreGive(cameraMutex);
    return ok;
  }
  else
  {
    return false;
  }

  if (xSemaphoreTake(cameraMutex, pdMS_TO_TICKS(6000)) != pdTRUE)
  {
    return false;
  }

  applySettingsLocked();
  discardFramesLocked(1);
  xSemaphoreGive(cameraMutex);

  return true;
}

static esp_err_t controlHandler(httpd_req_t *req)
{
  if (!tokenAccepted(req))
  {
    return sendError(req, "403 Forbidden", "{\"error\":\"token required\"}");
  }

  char query[128];
  char var[24];
  char value[24];

  if (
    httpd_req_get_url_query_str(req, query, sizeof(query)) != ESP_OK ||
    httpd_query_key_value(query, "var", var, sizeof(var)) != ESP_OK ||
    httpd_query_key_value(query, "val", value, sizeof(value)) != ESP_OK
  )
  {
    return sendError(req, "400 Bad Request", "{\"error\":\"var and val are required\"}");
  }

  if (strcmp(var, "kick_stream") == 0)
  {
    if (streamActive)
    {
      kickRequested = true;
    }
  }
  else if (strcmp(var, "save") == 0)
  {
    saveSettings();
  }
  else if (strcmp(var, "reset") == 0)
  {
    prefs.putBool("saved", false);
    loadDefaultSettings();

    if (xSemaphoreTake(cameraMutex, pdMS_TO_TICKS(6000)) == pdTRUE)
    {
      applySettingsLocked();
      discardFramesLocked(1);
      xSemaphoreGive(cameraMutex);
    }

    applyLight();
  }
  else if (strcmp(var, "reboot") == 0)
  {
    esp_err_t result = sendInfo(req);
    delay(200);
    ESP.restart();
    return result;
  }
  else if (!applyControl(var, value))
  {
    return sendError(req, "400 Bad Request", "{\"error\":\"setting not accepted\"}");
  }

  return sendInfo(req);
}


// ================================================================
// STREAM
// ================================================================

#define PART_BOUNDARY "123456789000000000000987654321"

static const char *STREAM_CONTENT_TYPE = "multipart/x-mixed-replace;boundary=" PART_BOUNDARY;

static esp_err_t streamHandler(httpd_req_t *req)
{
  char query[48];
  char value[12];
  uint32_t minIntervalMs = 0;

  if (
    httpd_req_get_url_query_str(req, query, sizeof(query)) == ESP_OK &&
    httpd_query_key_value(query, "fps", value, sizeof(value)) == ESP_OK
  )
  {
    int fps = constrain(atoi(value), 1, 60);
    minIntervalMs = 1000 / fps;
  }

  esp_err_t result = httpd_resp_set_type(req, STREAM_CONTENT_TYPE);

  if (result != ESP_OK)
  {
    return result;
  }

  setCommonHeaders(req);

  // Each frame is a few small writes around one large one. Without
  // this the stack holds a small write back until the reader has
  // acknowledged the one before, which stalls every frame.
  int noDelay = 1;
  setsockopt(httpd_req_to_sockfd(req), IPPROTO_TCP, TCP_NODELAY, &noDelay, sizeof(noDelay));

  Serial.println("Stream reader connected");

  kickRequested = false;
  streamActive = true;

  uint32_t windowStart = millis();
  uint32_t windowFrames = 0;
  uint32_t windowSendUs = 0;
  uint32_t windowSendMaxMs = 0;
  uint32_t windowGrabUs = 0;
  char header[192];

  while (!kickRequested)
  {
    uint32_t frameStart = millis();

    if (xSemaphoreTake(cameraMutex, pdMS_TO_TICKS(6000)) != pdTRUE)
    {
      continue;
    }

    if (!sensorRunning || otaActive)
    {
      // Nothing to send while the sensor is stopped or an update is
      // arriving. The reader stays connected and waits.
      xSemaphoreGive(cameraMutex);
      delay(100);
      continue;
    }

    int64_t grabStart = esp_timer_get_time();
    camera_fb_t *fb = esp_camera_fb_get();

    windowGrabUs += (uint32_t)(esp_timer_get_time() - grabStart);

    if (!fb)
    {
      xSemaphoreGive(cameraMutex);
      noteCaptureFailure();
      Serial.println("Camera frame capture failed");
      delay(50);

      if (captureFailures >= MAX_CAPTURE_FAILURES)
      {
        result = ESP_FAIL;
        break;
      }

      continue;
    }

    captureFailures = 0;

    char timestamp[32];
    formatTimeval(fb->timestamp, timestamp, sizeof(timestamp));

    size_t jpegLength = firstJpegLength(fb->buf, fb->len);
    const uint8_t *payload = fb->buf;
    bool holdingSensor = true;

    // Send from a copy so a slow link does not keep the sensor from a
    // still picture or the UDP video while this frame goes out.
    if (streamCopy && jpegLength <= STREAM_COPY_BYTES)
    {
      memcpy(streamCopy, fb->buf, jpegLength);
      payload = streamCopy;
      esp_camera_fb_return(fb);
      xSemaphoreGive(cameraMutex);
      holdingSensor = false;
    }

    // Boundary and part headers go out as one write.
    int headerLength = snprintf(
      header,
      sizeof(header),
      "\r\n--" PART_BOUNDARY "\r\n"
      "Content-Type: image/jpeg\r\n"
      "Content-Length: %u\r\n"
      "X-Timestamp: %s\r\n"
      "X-Seq: %lu\r\n\r\n",
      (unsigned int)jpegLength,
      timestamp,
      (unsigned long)nextFrameSeq()
    );

    int64_t sendStart = esp_timer_get_time();

    result = httpd_resp_send_chunk(req, header, headerLength);

    if (result == ESP_OK)
    {
      result = httpd_resp_send_chunk(req, (const char *)payload, jpegLength);
    }

    uint32_t sendUs = (uint32_t)(esp_timer_get_time() - sendStart);

    if (holdingSensor)
    {
      esp_camera_fb_return(fb);
      xSemaphoreGive(cameraMutex);
    }

    if (result != ESP_OK)
    {
      break;
    }

    windowFrames++;
    windowSendUs += sendUs;

    if (sendUs / 1000 > windowSendMaxMs)
    {
      windowSendMaxMs = sendUs / 1000;
    }

    uint32_t windowElapsed = millis() - windowStart;

    if (windowElapsed >= 1000)
    {
      fpsTenths = (windowFrames * 10000UL) / windowElapsed;
      sendMsTenths = windowSendUs / windowFrames / 100;
      grabMsTenths = windowGrabUs / windowFrames / 100;
      sendMsMax = windowSendMaxMs;
      windowStart = millis();
      windowFrames = 0;
      windowSendUs = 0;
      windowGrabUs = 0;
      windowSendMaxMs = 0;
    }

    // Blocking for at least a tick lets a waiting /capture take the
    // sensor between frames.
    uint32_t spent = millis() - frameStart;

    if (minIntervalMs > spent)
    {
      delay(minIntervalMs - spent);
    }
    else
    {
      delay(1);
    }
  }

  if (kickRequested && result == ESP_OK)
  {
    // End the chunked response cleanly for a reader that was kicked.
    httpd_resp_send_chunk(req, NULL, 0);
  }

  streamActive = false;
  kickRequested = false;
  fpsTenths = 0;

  Serial.println("Stream reader disconnected");

  return result;
}


// ================================================================
// UDP VIDEO
// ================================================================

static bool udpSubscribed()
{
  return udpSubscriberIp != 0 && (uint32_t)(millis() - udpSubscriberSeen) < UDP_SUBSCRIPTION_MS;
}

static void putU16(uint8_t *out, uint16_t value)
{
  out[0] = (uint8_t)(value >> 8);
  out[1] = (uint8_t)value;
}

static void putU32(uint8_t *out, uint32_t value)
{
  putU16(out, (uint16_t)(value >> 16));
  putU16(out + 2, (uint16_t)value);
}

// Sends one datagram, waiting briefly when the WiFi queue is full.
static bool udpSendPacket(int sock, const struct sockaddr_in &to, const uint8_t *packet, size_t length)
{
  for (int attempt = 0; attempt < 40; attempt++)
  {
    int sent = sendto(sock, packet, length, 0, (const struct sockaddr *)&to, sizeof(to));

    if (sent == (int)length)
    {
      return true;
    }

    if (errno != ENOMEM && errno != EAGAIN)
    {
      return false;
    }

    vTaskDelay(1);
  }

  return false;
}

static void udpStreamTask(void *unused)
{
  (void)unused;

  static uint8_t packet[UDP_HEADER_BYTES + UDP_PAYLOAD_BYTES];

  int sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
  uint32_t windowStart = millis();
  uint32_t windowFrames = 0;

  for (;;)
  {
    if (sock < 0 || !udpSubscribed() || WiFi.status() != WL_CONNECTED || !sensorRunning || otaActive)
    {
      udpActive = false;
      udpFpsTenths = 0;
      windowStart = millis();
      windowFrames = 0;
      vTaskDelay(pdMS_TO_TICKS(20));
      continue;
    }

    udpActive = true;

    uint32_t frameStart = millis();

    if (xSemaphoreTake(cameraMutex, pdMS_TO_TICKS(6000)) != pdTRUE)
    {
      continue;
    }

    camera_fb_t *fb = esp_camera_fb_get();

    if (!fb)
    {
      xSemaphoreGive(cameraMutex);
      noteCaptureFailure();
      vTaskDelay(pdMS_TO_TICKS(50));
      continue;
    }

    captureFailures = 0;

    struct sockaddr_in to = {};
    to.sin_family = AF_INET;
    to.sin_addr.s_addr = udpSubscriberIp;
    to.sin_port = htons(udpSubscriberPort);

    uint32_t sequence = nextFrameSeq();
    uint64_t micros = (uint64_t)fb->timestamp.tv_sec * 1000000ULL + (uint64_t)fb->timestamp.tv_usec;
    size_t jpegLength = firstJpegLength(fb->buf, fb->len);
    uint16_t count = (uint16_t)((jpegLength + UDP_PAYLOAD_BYTES - 1) / UDP_PAYLOAD_BYTES);

    for (uint16_t index = 0; index < count; index++)
    {
      size_t offset = (size_t)index * UDP_PAYLOAD_BYTES;
      size_t chunk = jpegLength - offset;

      if (chunk > UDP_PAYLOAD_BYTES)
      {
        chunk = UDP_PAYLOAD_BYTES;
      }

      packet[0] = 'P';
      packet[1] = 'B';
      packet[2] = 'C';
      packet[3] = 'V';
      packet[4] = 1;
      packet[5] = 0;
      putU16(packet + 6, index);
      putU16(packet + 8, count);
      putU16(packet + 10, (uint16_t)chunk);
      putU32(packet + 12, sequence);
      putU32(packet + 16, (uint32_t)jpegLength);
      putU32(packet + 20, (uint32_t)(micros >> 32));
      putU32(packet + 24, (uint32_t)micros);
      memcpy(packet + UDP_HEADER_BYTES, fb->buf + offset, chunk);

      if (!udpSendPacket(sock, to, packet, UDP_HEADER_BYTES + chunk))
      {
        // The reader drops an incomplete frame; skip the rest of it.
        break;
      }
    }

    esp_camera_fb_return(fb);
    xSemaphoreGive(cameraMutex);

    windowFrames++;

    uint32_t windowElapsed = millis() - windowStart;

    if (windowElapsed >= 1000)
    {
      udpFpsTenths = (windowFrames * 10000UL) / windowElapsed;
      windowStart = millis();
      windowFrames = 0;
    }

    uint32_t spent = millis() - frameStart;
    uint32_t interval = udpMinIntervalMs;

    vTaskDelay(pdMS_TO_TICKS(interval > spent ? interval - spent : 1));
  }
}


// ================================================================
// SERVERS
// ================================================================

static void registerUri(httpd_handle_t server, const char *uri, UriHandler handler)
{
  httpd_uri_t route = {};

  route.uri = uri;
  route.method = HTTP_GET;
  route.handler = handler;
  route.user_ctx = NULL;

  httpd_register_uri_handler(server, &route);
}

static void startServers()
{
  httpd_config_t webConfig = HTTPD_DEFAULT_CONFIG();

  webConfig.server_port = 80;
  webConfig.lru_purge_enable = true;

  // Handlers format a JSON document on the stack; the default 4 KB is
  // too little headroom for that.
  webConfig.stack_size = 8192;

  if (httpd_start(&webServer, &webConfig) == ESP_OK)
  {
    registerUri(webServer, "/", indexHandler);
    registerUri(webServer, "/capture", captureHandler);
    registerUri(webServer, "/info", infoHandler);
    registerUri(webServer, "/control", controlHandler);
    registerUri(webServer, "/bench", benchHandler);
    registerUri(webServer, "/speed", speedHandler);
    Serial.println("Web server started");
  }
  else
  {
    Serial.println("Failed to start web server");
  }

  httpd_config_t streamConfig = HTTPD_DEFAULT_CONFIG();

  streamConfig.server_port = 81;
  streamConfig.ctrl_port = webConfig.ctrl_port + 1;
  streamConfig.stack_size = 8192;

  // A reader that vanished without closing is dropped after this many
  // seconds of failed sends, freeing the single stream slot.
  streamConfig.send_wait_timeout = 3;

  if (httpd_start(&streamServer, &streamConfig) == ESP_OK)
  {
    registerUri(streamServer, "/stream", streamHandler);
    Serial.println("Stream server started");
  }
  else
  {
    Serial.println("Failed to start stream server");
  }
}


// ================================================================
// CAMERA
// ================================================================

static bool initCamera()
{
  camera_config_t &config = cameraConfig;

  config = {};
  config.ledc_channel = LEDC_CHANNEL_0;
  config.ledc_timer = LEDC_TIMER_0;

  config.pin_d0 = Y2_GPIO_NUM;
  config.pin_d1 = Y3_GPIO_NUM;
  config.pin_d2 = Y4_GPIO_NUM;
  config.pin_d3 = Y5_GPIO_NUM;
  config.pin_d4 = Y6_GPIO_NUM;
  config.pin_d5 = Y7_GPIO_NUM;
  config.pin_d6 = Y8_GPIO_NUM;
  config.pin_d7 = Y9_GPIO_NUM;

  config.pin_xclk = XCLK_GPIO_NUM;
  config.pin_pclk = PCLK_GPIO_NUM;
  config.pin_vsync = VSYNC_GPIO_NUM;
  config.pin_href = HREF_GPIO_NUM;
  config.pin_sccb_sda = SIOD_GPIO_NUM;
  config.pin_sccb_scl = SIOC_GPIO_NUM;
  config.pin_pwdn = PWDN_GPIO_NUM;
  config.pin_reset = RESET_GPIO_NUM;

  config.xclk_freq_hz = settings.xclkMhz * 1000000;
  config.pixel_format = PIXFORMAT_JPEG;
  config.jpeg_quality = 10;

  if (psramFound())
  {
    Serial.println("PSRAM detected");

    // Allocate frame buffers for the largest still, then stream at a
    // smaller size. The sensor can drop to a smaller size later but
    // never grow past the size it was started with.
    config.frame_size = FRAMESIZE_UXGA;
    config.fb_location = CAMERA_FB_IN_PSRAM;
    config.fb_count = 2;
    config.grab_mode = CAMERA_GRAB_LATEST;
    maxFramesize = FRAMESIZE_UXGA;
  }
  else
  {
    Serial.println("WARNING: PSRAM not detected, limiting to 800x600");

    config.frame_size = FRAMESIZE_SVGA;
    config.fb_location = CAMERA_FB_IN_DRAM;
    config.fb_count = 1;
    config.grab_mode = CAMERA_GRAB_WHEN_EMPTY;
    maxFramesize = FRAMESIZE_SVGA;
  }

  esp_err_t err = esp_camera_init(&config);

  if (err != ESP_OK && settings.xclkMhz != DEFAULT_XCLK_MHZ)
  {
    Serial.printf("Sensor did not start at %d MHz, trying %d MHz\n", settings.xclkMhz, DEFAULT_XCLK_MHZ);
    settings.xclkMhz = DEFAULT_XCLK_MHZ;
    config.xclk_freq_hz = DEFAULT_XCLK_MHZ * 1000000;
    err = esp_camera_init(&config);
  }

  if (err != ESP_OK)
  {
    Serial.printf("Camera initialization failed: 0x%x\n", err);
    return false;
  }

  if (psramFound() && streamCopy == NULL)
  {
    streamCopy = (uint8_t *)ps_malloc(STREAM_COPY_BYTES);
  }

  sensorRunning = true;
  return true;
}


// ================================================================
// NETWORK
// ================================================================

static void makeIdentity()
{
  // getEfuseMac packs the hardware address low byte first.
  uint64_t packed = ESP.getEfuseMac();
  uint8_t mac[6];

  for (int i = 0; i < 6; i++)
  {
    mac[i] = (uint8_t)(packed >> (8 * i));
  }

  snprintf(
    cameraId,
    sizeof(cameraId),
    "%02x%02x%02x%02x%02x%02x",
    mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]
  );

  snprintf(hostName, sizeof(hostName), "xiaocam-%s", cameraId + 6);
}

static void startDiscovery()
{
  MDNS.end();

  if (MDNS.begin(hostName))
  {
    MDNS.addService("http", "tcp", 80);
    MDNS.addService("pybravo-cam", "tcp", 80);
    MDNS.addServiceTxt("pybravo-cam", "tcp", "id", (const char *)cameraId);
    MDNS.addServiceTxt("pybravo-cam", "tcp", "api", "2");
    MDNS.addServiceTxt("pybravo-cam", "tcp", "fw", FIRMWARE_VERSION);
    MDNS.addServiceTxt("pybravo-cam", "tcp", "model", CAMERA_MODEL);
    MDNS.addServiceTxt("pybravo-cam", "tcp", "stream_port", "81");
    Serial.printf("mDNS started: http://%s.local\n", hostName);
  }
  else
  {
    Serial.println("mDNS failed");
  }

  discoveryUdp.stop();
  discoveryUdp.begin(DISCOVERY_PORT);
}

static void handleDiscovery()
{
  int size = discoveryUdp.parsePacket();

  if (size <= 0)
  {
    return;
  }

  char probe[64];
  int length = discoveryUdp.read(probe, sizeof(probe) - 1);

  if (length <= 0)
  {
    return;
  }

  probe[length] = '\0';

  if (strncmp(probe, SUBSCRIBE_PROBE, strlen(SUBSCRIBE_PROBE)) == 0)
  {
    // Frames go back to the address and port the request came from.
    const char *fps = strstr(probe, "fps=");

    udpMinIntervalMs = fps ? 1000UL / (uint32_t)constrain(atoi(fps + 4), 1, 60) : 0;
    udpSubscriberPort = discoveryUdp.remotePort();
    udpSubscriberIp = (uint32_t)discoveryUdp.remoteIP();
    udpSubscriberSeen = millis();
    return;
  }

  if (strncmp(probe, UNSUBSCRIBE_PROBE, strlen(UNSUBSCRIBE_PROBE)) == 0)
  {
    udpSubscriberIp = 0;
    return;
  }

  if (strncmp(probe, DISCOVERY_PROBE, strlen(DISCOVERY_PROBE)) != 0)
  {
    return;
  }

  char json[1152];
  size_t jsonLength = buildInfoJson(json, sizeof(json));

  discoveryUdp.beginPacket(discoveryUdp.remoteIP(), discoveryUdp.remotePort());
  discoveryUdp.write((const uint8_t *)json, jsonLength);
  discoveryUdp.endPacket();
}

static void printNetworkInfo()
{
  String ip = WiFi.localIP().toString();

  Serial.println();
  Serial.println("================================");
  Serial.println("CAMERA ONLINE");
  Serial.println("================================");
  Serial.printf("Name:    %s\n", hostName);
  Serial.printf("Id:      %s\n", cameraId);
  Serial.printf("SSID:    %s\n", WiFi.SSID().c_str());
  Serial.printf("IP:      %s\n", ip.c_str());
  Serial.printf("Signal:  %d dBm\n", (int)WiFi.RSSI());
  Serial.printf("Page:    http://%s\n", ip.c_str());
  Serial.printf("Info:    http://%s/info\n", ip.c_str());
  Serial.printf("Capture: http://%s/capture\n", ip.c_str());
  Serial.printf("Stream:  http://%s:81/stream\n", ip.c_str());
  Serial.println("================================");
  Serial.println();
}

static void onWiFiConnected()
{
  wifiWasConnected = true;
  wifiDownSince = 0;
  oledOnline();
  startDiscovery();
  printNetworkInfo();
}

static void onWiFiEvent(arduino_event_id_t event, arduino_event_info_t info)
{
  if (event == ARDUINO_EVENT_WIFI_STA_DISCONNECTED)
  {
    wifiDisconnects = wifiDisconnects + 1;
    wifiLastDisconnectReason = info.wifi_sta_disconnected.reason;
  }
  else if (event == ARDUINO_EVENT_WIFI_STA_GOT_IP)
  {
    // Power saving is set per connection by some access points' rules;
    // say it again each time one is made.
    esp_wifi_set_ps(WIFI_PS_NONE);
    applyTxPower();
  }
}

static bool connectWiFi(unsigned long timeoutMs)
{
  Serial.printf("Connecting to WiFi: %s\n", WIFI_SSID);
  oledDisplay("XIAO CAM", "WIFI...", "CONNECTING");

  WiFi.onEvent(onWiFiEvent);
  WiFi.mode(WIFI_STA);

  // Power saving costs frame rate.
  WiFi.setSleep(false);
  WiFi.setHostname(hostName);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

  unsigned long start = millis();

  while (WiFi.status() != WL_CONNECTED)
  {
    delay(500);
    Serial.print(".");

    if (millis() - start > timeoutMs)
    {
      Serial.println();
      Serial.println("WiFi connection timed out");
      oledDisplay("WIFI", "NOT CONNECTED", "RETRYING...");
      wifiDownSince = millis();
      return false;
    }
  }

  Serial.println();
  Serial.println("WiFi connected");
  onWiFiConnected();

  return true;
}

static void handleWiFi()
{
  if (millis() - lastWiFiCheck < 2000)
  {
    return;
  }

  lastWiFiCheck = millis();

  bool connected = WiFi.status() == WL_CONNECTED;

  if (!connected && wifiWasConnected)
  {
    Serial.println("WiFi connection lost");
    oledDisplay("WIFI LOST", "RECONNECTING", "");
    wifiWasConnected = false;
    wifiDownSince = millis();
    lastReconnectAttempt = 0;
  }

  if (!connected)
  {
    if (wifiDownSince == 0)
    {
      wifiDownSince = millis();
    }

    if (millis() - wifiDownSince >= WIFI_DOWN_RESTART_MS)
    {
      Serial.println("WiFi down too long, restarting");
      delay(100);
      ESP.restart();
    }

    if (millis() - lastReconnectAttempt >= 5000)
    {
      lastReconnectAttempt = millis();
      Serial.println("Attempting WiFi reconnect...");
      WiFi.reconnect();
    }

    return;
  }

  if (!wifiWasConnected)
  {
    Serial.println("WiFi reconnected");
    onWiFiConnected();
  }
}


// ================================================================
// SETUP
// ================================================================

void setup()
{
  Serial.begin(115200);

#if ARDUINO_USB_CDC_ON_BOOT
  // On the board's own USB port a status message waits for a reader.
  // With the cable plugged in and no serial monitor open, that wait
  // was holding up every message: about four seconds before a stream
  // started and most of a minute at startup. Drop the message instead.
  Serial.setTxTimeoutMs(0);
#endif

  delay(1000);

  Serial.println();
  Serial.println("================================");
  Serial.println("pyBravo camera " FIRMWARE_VERSION);
  Serial.println("================================");

  makeIdentity();
  cameraMutex = xSemaphoreCreateMutex();
  prefs.begin("bravocam", false);

#if USE_OLED
  oledPresent = detectOLED();

  if (oledPresent)
  {
    u8g2.begin();
    oledDisplay("XIAO CAM", "BOOTING...", "");
    Serial.println("OLED initialized");
    delay(1000);
  }
  else
  {
    Serial.println("OLED not detected, running without display");
  }
#endif

  // Settings come first: the sensor's clock is one of them.
  loadDefaultSettings();

  bool ignoreSaved = crashLoopDetected();

  if (ignoreSaved)
  {
    Serial.println("Repeated crashes: ignoring saved settings");
  }
  else
  {
    loadSavedSettings();
  }

  oledDisplay("XIAO CAM", "CAMERA...", "");
  Serial.println("Initializing camera...");

  if (!initCamera())
  {
    oledDisplay("ERROR", "CAMERA", "FAILED");
    Serial.println("FATAL: Camera initialization failed, restarting in 10 s");
    delay(10000);
    ESP.restart();
  }

  // The frame size limit is only known once the sensor has started.
  if (settings.framesize > maxFramesize || settings.framesize < 0)
  {
    settings.framesize = DEFAULT_FRAMESIZE;
  }

  xSemaphoreTake(cameraMutex, portMAX_DELAY);
  applySettingsLocked();
  discardFramesLocked(2);
  xSemaphoreGive(cameraMutex);

  setupLight();

  Serial.printf("Camera initialized: %s\n", sensorName());
  oledDisplay("XIAO CAM", "CAMERA OK", "");

  connectWiFi(30000);

  // Started even if WiFi is not up yet; they become reachable when
  // it connects.
  startServers();

  xTaskCreatePinnedToCore(udpStreamTask, "udp_video", 6144, NULL, 5, NULL, 1);

#if ENABLE_OTA
  if (strlen(OTA_PASSWORD) > 0)
  {
    ArduinoOTA.setHostname(hostName);
    ArduinoOTA.setPassword(OTA_PASSWORD);

    // Video stops while an update arrives: it needs the link and the
    // memory, and a half-written update is worse than a paused picture.
    ArduinoOTA.onStart([]() { otaActive = true; Serial.println("Network update starting"); });
    ArduinoOTA.onEnd([]() { Serial.println("Network update received, restarting"); });
    ArduinoOTA.onError([](ota_error_t error) { otaActive = false; Serial.printf("Network update failed: %u\n", error); });
    ArduinoOTA.begin();
    Serial.println("Network update enabled");
  }
  else
  {
    Serial.println("Network update disabled: OTA_PASSWORD is empty");
  }
#endif

  Serial.println("Setup complete");
}


// ================================================================
// LOOP
// ================================================================

void loop()
{
  handleWiFi();
  handleDiscovery();

#if ENABLE_OTA
  ArduinoOTA.handle();
#endif

  // Running for a minute means the current settings are not what
  // was crashing the camera.
  if (!crashLoopCleared && millis() > 60000UL)
  {
    crashLoopCleared = true;
    prefs.putInt("crashes", 0);
  }

  if (captureFailures >= MAX_CAPTURE_FAILURES)
  {
    Serial.println("Camera stopped delivering frames, restarting");
    delay(100);
    ESP.restart();
  }

  delay(10);
}
