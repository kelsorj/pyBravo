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
| UDP video | UDP port 7651, by subscription | optional |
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

## UDP video (optional)

The HTTP stream runs over TCP, and a small board's TCP stack may keep only a
few packets in flight, which caps the frame rate well below what the sensor
and the radio can do. A camera can also send the same frames as UDP datagrams.
A lost datagram then costs one frame instead of stalling the stream.

A camera that offers it reports `"udp_stream": true` in `/info`.

**Subscribing.** The reader sends the ASCII datagram
`pybravo-camera-subscribe/1` to UDP port 7651, optionally followed by
` fps=<n>` to cap the rate. Frames are sent back to the address and port the
request came from. The subscription lapses three seconds after the last
request, so the reader repeats it every second; a reader that disappears stops
the traffic by itself. `pybravo-camera-unsubscribe/1` ends it at once. There is
one subscriber at a time, and the latest request wins.

**Datagrams.** Each frame is cut into pieces of at most 1400 bytes. Every
datagram starts with a 28-byte header, in network byte order:

| Offset | Size | Field |
|---:|---:|---|
| 0 | 4 | The ASCII letters `PBCV` |
| 4 | 1 | Format version, `1` |
| 5 | 1 | Reserved, `0` |
| 6 | 2 | Index of this piece within the frame, from 0 |
| 8 | 2 | Number of pieces in the frame |
| 10 | 2 | Bytes of JPEG in this datagram |
| 12 | 4 | Frame counter, the same counter as `X-Seq` |
| 16 | 4 | Length of the whole frame in bytes |
| 20 | 8 | Camera clock when the frame was exposed, in microseconds |

The reader puts a frame together when it has every piece. When a piece of a
newer frame arrives first, the older frame is abandoned.

UDP video and the HTTP stream can run at the same time; they share the sensor,
so each then gets a share of the frames.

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
When the camera offers UDP video it measures that too, so the two can be
compared on the same link. `--discover` lists every camera that answers the
broadcast.

## Getting more frames per second

Frame rate is mostly frame size in bytes against what the WiFi link carries.
The sensor is rarely the limit: the supplied firmware's `/bench` reports how
fast the sensor delivers frames with nothing sent, typically well above what
the network carries.

- Check `rssi` first. A weak signal caps everything; move the camera or fit its
  antenna.
- Signal strength is not the whole story. A camera on a busy shared network, or
  sitting next to USB 3 devices, can show a good `rssi` and still carry little.
  A network of its own, a short hop from the computer, is the reliable fix.
- Compare the HTTP stream with UDP video in the benchmark and use the faster.
- Stream at `svga` or `vga` and take a large picture only when it is needed.
- Raise `quality` (a larger number) until the picture is just good enough.
- Light the scene. A dark picture is noisy, and noise compresses badly.

## See also

- [Hardware setup](hardware-setup.md) for the depth camera and other optional
  hardware.
- [Firmware README](../firmware/xiao_esp32s3_cam/README.md) for building and
  flashing the supplied firmware.
