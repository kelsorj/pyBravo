# pyBravo camera firmware — XIAO ESP32-S3 Sense

Firmware for the Seeed Studio XIAO ESP32-S3 Sense that turns it into a network
camera pyBravo can read. It implements version 2 of the
[network camera interface](../../docs/camera-firmware.md): live video, single
captures, an identity and status document, settings, and discovery.

## What you need

- A XIAO ESP32-S3 Sense with its camera module and **its antenna fitted**. A
  missing or loose antenna is the usual reason for a low frame rate.
- The ESP32 board package, version 3 or later.
- The U8g2 library, only if `USE_OLED` is `1` (the default). The display is
  probed at boot, so the same build runs with or without one.

## Credentials

```bash
cp secrets.h.example secrets.h
```

Edit `secrets.h` and set the WiFi name and password. `secrets.h` is ignored by
git. Never put credentials in the sketch itself.

## Build and flash

Board settings: **XIAO_ESP32S3**, PSRAM **OPI PSRAM**. Without PSRAM the camera
still works but is limited to 800×600.

From a terminal, with the Arduino command-line tool:

```bash
arduino-cli core install esp32:esp32
arduino-cli lib install U8g2
arduino-cli compile --fqbn esp32:esp32:XIAO_ESP32S3:PSRAM=opi firmware/xiao_esp32s3_cam
arduino-cli board list
arduino-cli upload --fqbn esp32:esp32:XIAO_ESP32S3:PSRAM=opi -p <port> firmware/xiao_esp32s3_cam
```

Or open `xiao_esp32s3_cam.ino` in the Arduino IDE, choose the same board and
PSRAM setting, and upload.

The serial monitor at 115200 baud prints the camera's name, address and signal
strength once it joins the network. Opening the serial port restarts this board.

## Update over WiFi

Set `OTA_PASSWORD` in `secrets.h` and flash once over USB. After that the cable
is not needed:

```bash
python scripts/camera_update.py <camera address>
```

It compiles the sketch and sends it; the camera restarts into it. With
`OTA_PASSWORD` empty the camera refuses every network update, which is how the
example `secrets.h` ships.

## Check it

From the repository root:

```bash
python scripts/camera_benchmark.py --discover
python scripts/camera_benchmark.py http://<camera-address> --seconds 10
```

The second command reports the frame rate and checks every item of the
interface. Compare the frame rate before and after any change.

## Settings worth knowing

| What | How |
|---|---|
| Stream size | `/control?var=framesize&val=vga` (smaller is faster) |
| JPEG quality | `/control?var=quality&val=14` (larger number, smaller frames) |
| Fix exposure for image analysis | `/control?var=aec&val=0`, then `aec_value`; likewise `agc` and `awb` |
| Keep settings across restarts | `/control?var=save&val=1` |
| Back to defaults | `/control?var=reset&val=1` |
| Full-size still | `/capture?framesize=uxga` (pauses the stream for about a second) |
| Sensor speed with nothing sent | `/bench?frames=20` (separates the camera from the network) |

## Build options

Near the top of the sketch:

| Option | Default | Meaning |
|---|---|---|
| `USE_OLED` | `1` | Support the 0.42" status display |
| `LIGHT_PIN` | `-1` | GPIO that switches a light, or `-1` for none |
| `ENABLE_OTA` | `1` | Compile in firmware updates over the network. They are accepted only when `OTA_PASSWORD` in `secrets.h` is not empty |
| `DEFAULT_XCLK_MHZ` | `20` | The sensor's clock until another is saved with `/control?var=xclk` |
| `DEFAULT_FRAMESIZE` | `FRAMESIZE_SVGA` | Stream size until settings are saved |
| `DEFAULT_QUALITY` | `12` | JPEG quality until settings are saved |

## UDP video

Besides the HTTP stream, the firmware sends frames as UDP datagrams to a reader
that subscribes, as described in the interface. Which is faster depends on the
link and the frame size. In testing, UDP reached a higher rate at large frame
sizes but lost more frames, and the HTTP stream was steadier at small ones. On
a link with a slow round trip the HTTP stream is throttled and UDP is not: see
"Getting more frames per second" in the interface document. The benchmark
measures both on your link.

The stream sends each frame from a copy, so a slow reader does not keep a
still picture or the UDP video waiting for the sensor.

## One frame per frame

The camera driver sometimes hands over a buffer holding several frames back to
back and reports their combined length. The firmware cuts every frame to the
first complete picture before sending it, so a frame on the network is always
one picture. `/bench` reports both sizes (`bytes_avg` and `buffer_bytes_avg`).

## How it protects itself

- Status messages on the USB serial port never wait for a reader. With the
  cable plugged in and no serial monitor open, waiting had delayed startup by
  most of a minute and each stream by about four seconds.
- A stream reader that vanished is dropped after three seconds of failed sends.
- The camera restarts if the sensor stops delivering frames, or if WiFi stays
  down for ten minutes.
- If it crashes three times in a row at startup, it ignores saved settings and
  starts from the defaults.
