# Network camera interface

pyBravo can read colour video from a small network camera that speaks plain
HTTP. This page is the contract such a camera must meet. The repository ships
firmware that implements it for the Seeed Studio XIAO ESP32-S3 Sense board in
[`firmware/xiao_esp32s3_cam/`](../firmware/xiao_esp32s3_cam/README.md); any
other device that answers the same requests works the same way.

A camera is an observer. Nothing on this page lets a camera start, stop or
authorise motion.

## At a glance

| What | Where | Required |
|---|---|---|
| Live video | `GET http://<camera>:81/stream` | yes |
| One picture | `GET http://<camera>/capture` | yes |
| Identity and status | `GET http://<camera>/info` | version 2 |
| Settings | `GET http://<camera>/control?var=…&val=…` | version 2 |
| Discovery reply | UDP port 7651 | version 2 |
| Name on the network | mDNS `xiaocam-<id>.local`, service `_pybravo-cam._tcp` | version 2 |

**Version 1** is a camera that offers only the first two rows. pyBravo reads it,
but has to stamp each frame with its own arrival time and cannot find the camera
by broadcast. **Version 2** adds the rest. pyBravo decides which it is talking
to by asking for `/info`: a `404` means version 1.

## Live video

`GET :81/stream` answers with `multipart/x-mixed-replace` and never ends. Each
part is one JPEG:

```
--<boundary>
Content-Type: image/jpeg
Content-Length: 41230
X-Timestamp: 1234.567890
X-Seq: 8812

<41230 bytes of JPEG>
```

| Part header | Meaning | Required |
|---|---|---|
| `Content-Length` | Size of the JPEG in bytes | yes |
| `X-Timestamp` | Camera clock when the frame was exposed, in seconds with microseconds | version 2 |
| `X-Seq` | Frame counter since the camera started; a gap means dropped frames | version 2 |

An optional `fps` query caps the rate: `/stream?fps=5`.

**One reader at a time.** The camera serves a single stream connection. pyBravo
is that reader and passes frames on to every viewer, so browsers should watch
through pyBravo, not open the camera directly. A reader that vanished without
closing its connection is dropped after a few seconds of failed sends, and
`/control?var=kick_stream&val=1` ends the current stream at once so a new reader
can connect.

## One picture

`GET /capture` returns one JPEG at the current stream size. It carries
`X-Timestamp` and `X-Seq` response headers in version 2.

`GET /capture?framesize=uxga` returns one picture at another size and then puts
the stream size back. The camera has to switch modes to do this, so the stream
pauses for roughly a second. Use it for a deck picture before a run or after a
fault, not for every step. `settle=<n>` sets how many frames are discarded after
the switch (default 2).

Frame size names: `qvga` 320×240, `cif` 400×296, `hvga` 480×320, `vga` 640×480,
`svga` 800×600, `xga` 1024×768, `hd` 1280×720, `sxga` 1280×1024, `uxga`
1600×1200.

## Identity and status

`GET /info` returns JSON:

```json
{
  "service": "pybravo-camera",
  "api": 2,
  "id": "a1b2c3d4e5f6",
  "name": "xiaocam-d4e5f6",
  "firmware": "2.0.0",
  "model": "xiao-esp32s3-sense",
  "sensor": "OV2640",
  "ip": "192.168.0.50",
  "http_port": 80,
  "stream_port": 81,
  "stream_path": "/stream",
  "capture_path": "/capture",
  "width": 800,
  "height": 600,
  "quality": 12,
  "fps": 14.2,
  "streaming": true,
  "rssi": -52,
  "uptime_s": 1234,
  "free_heap": 201344,
  "free_psram": 3456789,
  "time": 1234.567890
}
```

| Field | Meaning |
|---|---|
| `service` | Always `pybravo-camera`; lets a scanner reject other devices |
| `api` | Contract version, `2` for this page |
| `id` | Stable identifier for this camera (its hardware address, twelve hex digits) |
| `name` | Host name; unique per camera so several can share a network |
| `width`, `height`, `quality` | Current stream size and JPEG quality (lower is better, 4–63) |
| `fps` | Frames sent in the last second of streaming; `0` when nobody is reading |
| `streaming` | Whether a reader is connected to `/stream` |
| `rssi` | WiFi signal in dBm. Below about −70 the link, not the camera, limits the frame rate |
| `time` | Camera clock now, on the same clock as `X-Timestamp` |

**Lining frames up with robot events.** The camera clock starts at power-on and
is not the time of day. pyBravo asks for `/info`, notes when it asked and when
the answer arrived, and takes the midpoint as the moment the camera read its
clock. The difference is the offset it adds to every `X-Timestamp`.

## Settings

`GET /control?var=<name>&val=<number>` changes one setting and answers with the
`/info` document. Settings last until the camera restarts unless saved.

| `var` | `val` | Effect |
|---|---|---|
| `framesize` | a frame size name, or its number | Stream size |
| `quality` | 4–63 | JPEG quality; lower is sharper and larger |
| `brightness`, `contrast`, `saturation` | −2 to 2 | Image tuning |
| `hmirror`, `vflip` | 0 or 1 | Flip the image |
| `aec` | 0 or 1 | Automatic exposure. Turn it off for comparable frames |
| `aec_value` | 0–1200 | Exposure when `aec` is 0 |
| `agc` | 0 or 1 | Automatic gain |
| `agc_gain` | 0–30 | Gain when `agc` is 0 |
| `awb` | 0 or 1 | Automatic white balance |
| `light` | 0–255 | Brightness of the light output, if the board has one wired |
| `kick_stream` | 1 | End the current stream |
| `save` | 1 | Keep the current settings across restarts |
| `reset` | 1 | Return to the built-in defaults and forget saved settings |
| `reboot` | 1 | Restart the camera |

If the camera was built with a control token, every `/control` request must
carry it in an `X-Camera-Token` header, and is refused with `403` without it.
`/info`, `/capture` and `/stream` never need the token.

For image analysis, fix the exposure, gain and white balance once the lighting
is settled, then `save`. Automatic exposure makes two pictures of the same scene
differ, which looks like a change to any comparison.

## Discovery

A version 2 camera can be found three ways. pyBravo tries them in this order.

1. **Broadcast.** pyBravo sends the ASCII datagram `pybravo-camera-discover/1`
   to UDP port 7651 on the broadcast address of each network adapter. A camera
   answers the sender with its `/info` JSON in one datagram. This works across
   several adapters and needs nothing installed.
2. **Name.** The camera announces `xiaocam-<last six digits of id>.local` and a
   `_pybravo-cam._tcp` service on port 80, with text records `id`, `api`, `fw`,
   `model` and `stream_port`.
3. **Address.** Typing the camera's address works with either version; pyBravo
   asks `/info` to learn the rest.

## Checking a camera

`scripts/camera_benchmark.py` measures a camera and checks it against this page:

```bash
python scripts/camera_benchmark.py http://192.168.0.50 --seconds 10
```

It reports the stream frame rate, the gap between frames, frame size in bytes,
throughput, single-capture time, and a pass or fail for each contract item.
`--discover` lists every camera that answers the broadcast.

## Getting more frames per second

Frame rate is mostly frame size in bytes against what the WiFi link carries.

- Check `rssi` first. A weak signal caps everything; move the camera or fit its
  antenna.
- Stream at `svga` or `vga` and take a large picture only when it is needed.
- Raise `quality` (a larger number) until the picture is just good enough.
- Light the scene. A dark picture is noisy, and noise compresses badly.

## See also

- [Hardware setup](hardware-setup.md) for the depth camera and other optional
  hardware.
- [Firmware README](../firmware/xiao_esp32s3_cam/README.md) for building and
  flashing the supplied firmware.
