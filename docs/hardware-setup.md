# Hardware setup

How to identify your Bravo, put it on the network, describe it in a profile,
teach its deck locations, and attach optional accessories. Work through this
page once per instrument; after that the profile carries the configuration.

> [!WARNING]
> Everything below results in a machine that moves. An incorrect
> `controller_type`, a wrong axis scale, or a mistaught deck location will
> drive the head into the deck. Read [safety.md](safety.md) first, keep a hand
> on the emergency stop, and verify each change in simulation before running it
> on hardware.

---

## 1. Identify your instrument

pyBravo supports several Bravo generations. Each is selected by the
`controller_type` field in the profile's `connection` section.

| Instrument generation | `controller_type` | Connection | Notes |
|---|---|---|---|
| Darwin-generation Bravo | `darwin_native` | TCP, port 7613 | Ethernet only |
| Agile 7612 Bravo | `agile_7612` | TCP, port 7612 | Ethernet only |
| Bravo SRT | `agile_srt` | TCP, port 7612 | Ethernet only; four axes, no gripper |
| Legacy Agile Bravo | `agile` | Serial, or TCP port 10000 | RS-232 at 115200 8-N-1 with RTS/CTS |
| No hardware | `simulation` | — | Default; runs entirely in software |

### Telling them apart

If you do not know which generation you have, the TCP port the instrument
listens on is the most reliable signal. From the host machine, try each port in
turn:

```bash
nc -z -w2 192.168.1.50 7613   # Darwin
nc -z -w2 192.168.1.50 7612   # Agile 7612 or Bravo SRT
nc -z -w2 192.168.1.50 10000  # legacy Agile
```

Additional distinguishing details, all of which the driver relies on:

- **Darwin-generation** instruments answer the UDP discovery broadcast with a
  reply that identifies itself as `DARWIN`, and serve the Gemini protocol on
  TCP 7613.
- **Agile 7612** covers the Bravo 16050-02 (firmware 5.4.6) and Bravo 16060-02
  (firmware 5.4.7). It uses the same command family as the legacy Agile but a
  different frame layout, checksum, and controller identity value, so it is not
  interchangeable with `agile`.
- **Bravo SRT** (firmware 5.4.3) speaks the same wire protocol as the Agile
  7612 on the same port, but has no gripper: only the X, Y, Z, and W axes
  exist. Use `agile_srt`, not `agile_7612`, or homing will attempt axes the
  machine does not have.
- **Legacy Agile** instruments are the only ones that support a serial
  connection. Over Ethernet they listen on TCP 10000.

If a `agile_7612` machine is configured as `agile` (or vice versa) the
connection either fails outright or the controller identity check rejects the
device. That check is deliberate — it is cheaper to fail at connect time than
to send a misinterpreted move command.

---

## 2. Network setup

### Put the host and the instrument on the same subnet

Bravo instruments use a fixed IPv4 address set in the instrument's own
firmware, and pyBravo talks to them over plain TCP. There is no routing or
NAT support, so the host running pyBravo must have an interface on the same
subnet as the instrument.

A typical arrangement is a dedicated instrument network — either a direct
Ethernet cable between the host and the instrument, or both plugged into an
isolated switch:

| Device | Address | Netmask |
|---|---|---|
| Host running pyBravo | 192.168.1.10 | 255.255.255.0 |
| Bravo | 192.168.1.50 | 255.255.255.0 |

Points worth checking:

- The host interface should be configured with a **static** address. A DHCP
  lease that moves the host onto another subnet will silently break discovery
  and connection.
- Local firewalls must allow outbound TCP to the instrument port, and inbound
  UDP on port 7611 if you want broadcast discovery to work.
- Do not put the instrument on a network that reaches the public internet. The
  protocols are unauthenticated and unencrypted.

### Finding the instrument's address

If you already know the address, put it straight into the profile
(`connection.address`) and skip ahead. Otherwise use the discovery endpoint:

```bash
curl -X POST http://localhost:8000/api/discover_devices \
     -H 'Content-Type: application/json' \
     -d '{"adapter": "All interfaces"}'
```

Request fields:

| Field | Default | Purpose |
|---|---|---|
| `adapter` | `"All interfaces"` | Restrict the search to one host interface, given by its IPv4 address. Any other value limits both the broadcast and the sweep to that adapter. |
| `controller_type` | active profile's value | Overrides the profile for this call only. When it resolves to `simulation`, the endpoint returns a single clearly-labelled virtual device and does no network traffic. |

The handler runs three probes concurrently and merges the results by IP
address:

1. **UDP broadcast.** A short discovery datagram is sent to the broadcast
   address of each selected adapter on **UDP port 7611**, and replies are
   collected for about a third of a second. A reply carries the responder's
   service port and a device-type string, which is how Darwin-generation
   instruments are recognised.
2. **TCP subnet sweep.** Candidate addresses are probed in parallel — first
   **port 7613** (Darwin), then **port 10000** with a protocol ping (legacy
   Agile). The candidate list is the host addresses of every selected adapter's
   subnet, plus a built-in default private `/24`. Subnets larger than `/22` are
   skipped rather than swept, and the whole sweep is bounded by a ten-second
   timeout.
3. **Directed probe.** If the active profile already has an address, that
   single address is probed with the same two-port check. This makes a
   known-good machine reappear even when the broadcast is silent and the sweep
   is scoped elsewhere.

The response lists the merged devices and the host interfaces that were
examined:

```json
{
  "devices": [
    {
      "device_id": "SERIAL-OR-IP",
      "device_type": "DARWIN",
      "ip_address": "192.168.1.50",
      "mac_address": "00-00-00-00-00-00",
      "status": "Matched",
      "controller_type": "darwin_native"
    }
  ],
  "adapters": [{"name": "en0", "ip": "192.168.1.10"}]
}
```

`status` is `Matched` when the address equals the one already in the profile,
and `Found` otherwise; matched devices are sorted first.

**Two limitations to be aware of.** The TCP sweep probes ports 7613 and 10000
only, so an **Agile 7612 or Bravo SRT instrument (port 7612) is discovered only
if it answers the UDP broadcast** — otherwise enter its address in the profile
by hand. And the `controller_type` reported by discovery is a best guess from
the probe that succeeded; a device found by broadcast alone is reported as
`agile`. Always confirm the value against
[section 1](#1-identify-your-instrument) before connecting.

To persist a discovered device into the active profile:

```bash
curl -X POST http://localhost:8000/api/select_device \
     -H 'Content-Type: application/json' \
     -d '{"ip_address": "192.168.1.50", "controller_type": "darwin_native"}'
```

This writes `connection.address`, sets `connection.use_ethernet` to true,
optionally sets `connection.controller_type`, and saves the profile to disk.

### Serial connections

Only `controller_type: agile` supports serial. Set `use_ethernet: false` and
put the port name in `serial_port` — `COM3` on Windows, `/dev/ttyUSB0` or
`/dev/tty.usbserial-*` on Linux and macOS. The link is opened at 115200 baud,
8 data bits, no parity, 1 stop bit, with RTS/CTS hardware flow control. The
other controller types reject serial with an explicit error.

---

## 3. Create a profile

A profile is a single YAML file describing one instrument: how to reach it,
what head is installed, how each axis is scaled and limited, where the deck
locations are, and which accessories are attached.

Profiles live in the `profiles/` directory of the repository by default; set
`PYBRAVO_PROFILE_DIR` to move them elsewhere (see
[configuration.md](configuration.md)). Each file is named `<name>.yaml`, and
the file stem is the profile name used by the API. On startup the server loads
the last-used profile, falling back to `simulation.yaml`, and creates a
simulation profile there if nothing exists yet.

The easiest way to start a new instrument is to copy an existing profile:

```bash
curl -X POST http://localhost:8000/api/profile/duplicate \
     -H 'Content-Type: application/json' \
     -d '{"source": "default", "new_name": "my-bravo"}'
```

Then edit `profiles/my-bravo.yaml`, and load it with
`POST /api/profile/load` (`{"name": "my-bravo"}`). Loading requires the robot
to be disconnected.

If you are migrating an instrument that was previously configured under
Windows, `POST /api/profile/import_reg` converts a Windows registry profile
export, and `POST /api/profile/import_dat` converts a legacy `.dat` directory
tree. Both return a `warnings` list; read it, because head-type and tip
identifiers are not mapped automatically and must be set by hand.

### Profile structure

A profile has these top-level sections. Only `connection`, `head`, `axes`, and
`teachpoints` must be correct for safe motion — the rest have workable
defaults.

#### `connection` — how to reach the instrument

| Field | Meaning |
|---|---|
| `controller_type` | Which driver to use. See the table in [section 1](#1-identify-your-instrument). **Getting this wrong is the single most common setup error.** |
| `address` | IPv4 address of the instrument. Required for every non-simulation controller type. |
| `use_ethernet` | `true` for TCP, `false` for serial. Only meaningful for `agile`. |
| `serial_port` | Serial device name, used when `use_ethernet` is `false`. |
| `machine_id` | A stable identifier for this instrument. Liquid classes and pipette techniques are keyed by `machine_id` together with head type and tip, so two instruments with the same `machine_id` share calibration data and two with different ones do not. |

#### `head` — the installed pipette head

| Field | Meaning |
|---|---|
| `head_type` | Enum name of the installed head, for example `HT_96_D_70`, `HT_96_D_200`, `HT_384_D_70`, `HT_8_D_LT`. This drives default teachpoints, tip options, W-axis behaviour, and head geometry used for collision checks. Set it to match the physical head. |
| `check_on_init` | Whether initialization attempts to identify the installed head. Some firmware revisions do not support head detection; set this to `false` there and rely on `head_type`. |
| `default_tip_id` / `default_tip_capacity` | The tip normally used with this head. |
| `teach_tip_id` / `teach_tip_capacity` / `teach_tip_length_mm` | The tip that was on the head when teachpoints were recorded. Z teachpoints are compensated by the difference between the taught tip length and the tip in use, so this must reflect reality or every Z position will be off by the tip-length difference. |

Tip identifiers and lengths come from `config/tips.yaml`; the values above are
normalised against that catalog when the profile is loaded.

#### `gripper` — plate gripper offsets

| Field | Meaning |
|---|---|
| `y_offset` | Y offset applied on top of the location teachpoint when the gripper approaches a plate. This is the field the pick-and-place path actually uses; tune it if plates are picked off-centre in Y. |
| `pad_zg_reference_mm` | Zg at which the gripper bottom sits in the plate-pad plane, measured on your instrument. Default `7.0`. |
| `pad_reference_tip_length_mm` | Length of the tip that was installed when `pad_zg_reference_mm` was measured. Default `26.1` (a 30 µL tip). |
| `grip_current`, `lid_grip_current`, `gripper_position` | Carried for compatibility with imported profiles. The current motion code uses fixed grip currents in the controller rather than these values. |

Whether a gripper exists at all is inferred from the `axes` section: an
instrument is treated as having a gripper when both `G` and `Zg` are present.
Remove them for a gripper-less machine.

##### Teaching the gripper Y offset

> [!WARNING]
> Approach and Move drive the gripper down to the plate's grip plane using the
> location's teachpoint. Verify the teachpoint first — see [safety.md](safety.md).

The gripper does not sit at the same Y as the pipette head, so every pick adds
`gripper.y_offset` to the location's teachpoint Y. It describes how the gripper
is mounted, so there is **one value per machine**, not one per plate.

To teach it, on the Jog/Teach tab under **Gripper Teaching**:

1. Pick the **Location** you are teaching against. The panel shows which
   labware is there, read from the deck; if the location is empty it says so
   and the buttons refuse to run.
2. Press **Approach** to bring the gripper over the plate, stopping the
   entered clearance above the grip plane, then **Move** to go to the plane
   itself.
3. Jog Y until the gripper fingers are centred on the plate.
4. Press **Teach Y Offset**. The offset is saved to the active profile
   immediately, and the log records what changed:

```
Taught gripper Y offset at location 3: Y=7.013, teachpoint Y=9.683,
measured -2.670 mm, head constant -2.250 mm -> stored -0.420 mm (was -0.420)
```

The stored value excludes the per-head constant (−2.25 mm on 384-class heads,
0 otherwise), because pick and place adds that separately. Teaching from the
position the robot already considers correct returns the same number — if
repeated teaching walks the value by 2.25 mm each time, the head constant is
being counted twice.

##### Calibrating the plate-pad reference

> [!WARNING]
> These two fields drive gripper Z motion during pick-and-place. A wrong value
> drives the gripper into the deck. Verify in simulation and watch the first
> real move. See [safety.md](safety.md).

`pad_zg_reference_mm` and `pad_reference_tip_length_mm` are a **pair** and only
mean something together: *with a tip of this length installed, the gripper
bottom touches the plate pad at this Zg.* Pick-and-place then shifts that
reference by the difference between your taught tip and the reference tip, so a
machine taught with longer tips still lands on the same physical plane:

```
Zg reference = pad_zg_reference_mm + (teach tip length − pad_reference_tip_length_mm)
```

With the shipped defaults, a machine whose teach tip is 26.1 mm gets a reference
of 7.0 mm, and one taught with 55.2 mm tips gets 36.1 mm.

To re-measure on your own instrument: install a tip, jog the gripper down until
its bottom is in the plate-pad plane, and record both the Zg reading and the
length of the tip you used. Put those two numbers in the profile together —
changing one without the other silently shifts every pick and place.

Do not set `pad_reference_tip_length_mm` equal to your head's current teach tip
length. That makes the delta zero and removes the compensation entirely, which
looks correct only for machines whose teach tip happens to match the reference.

#### `safety` — guard rails and motion defaults

The fields you are most likely to touch:

| Field | Meaning |
|---|---|
| `z_safe_position` | The Z position treated as "safe" — the retract target used before and between deck moves, and by `POST /api/move_safe_z`. |
| `approach_height` | Default height above a location used when approaching it, including the gripper's descent baseline. |
| `always_move_to_safe_z` | Whether to retract to safe Z before starting a process. |
| `ignore_w_axis` | Skip W (pipettor) homing entirely. Appropriate for pin-tool heads, dangerous otherwise. |
| `prompt_home_w` | Ask the operator to confirm before homing W during initialization. |
| `ignore_plate_sensor` | Continue pick-and-place without the plate sensor. Disables a real safety check; leave `false` unless the sensor is known to be faulty. |
| `run_medium_speed` | Run protocols at the medium speed profile instead of fast. |
| `enable_tips_off_tip_touch` / `tips_off_tip_touch_distance` | Whether tips are bumped sideways against the tip box after ejection, and how far. The distance is expressed in encoder ticks and divided by the X axis's `ticks_per_eng_unit` to get millimetres. |
| `tips_off_z_offset` / `tips_off_w_position` | Default Tips Off geometry. Per-tip-box overrides live in `config/tip_offsets.yaml`. |
| `is_srt` | Marks the machine as a Bravo SRT. Set alongside `controller_type: agile_srt`. |

Remaining `safety` keys exist so that imported profiles round-trip without
losing data; leave them at their defaults unless you know you need them.

#### `vision` — optional depth camera

| Field | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Master switch. While `false`, every `/api/vision/*` endpoint returns 404. |
| `service_url` | `http://127.0.0.1:8101` | Base URL of the vision service the server talks to. |
| `sdk_root` | `external/pyorbbecsdk` | Where the camera SDK is installed. Passed to the vision service launcher. |

See [section 6](#6-optional-hardware) for the full camera setup.

#### `accessories` — non-robot devices

`accessories.devices` is a list of attached devices. Each entry has an `id`,
`type`, `name`, `enabled` flag, a deck `location` (1–9, or 0 for unassigned),
`holds_labware`, and type-specific `connection` and `settings` maps. A legacy
`accessories.barcode_reader` block is also accepted and is kept in sync with
the matching device entry. Supported `type` values are `barcode_reader` and
`teleshake`; see [section 6](#6-optional-hardware).

#### `axes` — per-axis scale, limits, homing, and speeds

One entry per axis (`X`, `Y`, `Z`, `W`, `G`, `Zg`). Any key you omit falls back
to a built-in default, so a profile only needs to state what differs. See
[section 5](#5-axis-calibration).

#### `teachpoints` — deck geometry

Nine entries keyed `'1'` through `'9'`, each with `x`, `y`, and `z` in
millimetres. See [section 4](#4-teach-the-deck-locations).

---

## 4. Teach the deck locations

### The 3×3 deck model

The Bravo deck is modelled as a fixed 3×3 grid of nine locations, numbered left
to right and back to front:

![Deck layout](DECK.png)

```
1  2  3      row 0   (Y minimum)
4  5  6      row 1
7  8  9      row 2   (Y maximum)
```

X increases across a row and Y increases from row to row. The nominal spacing
between locations is 186.690 mm in X and 109.093 mm in Y, which is what the
built-in default teachpoints use — location 1 is placed at a head-type-specific
origin and the other eight are derived from it by grid arithmetic.

Those defaults are a starting point, not a calibration. Every real instrument
differs by a millimetre or two, and the default Z is a nominal clearance
height, not a measured one.

### What a teachpoint is

A teachpoint is the X, Y, and Z position of the pipette head, in millimetres,
when it is correctly positioned over a given deck location with the reference
tip installed. Motion to a location — `POST /api/move_to_location`, every
aspirate and dispense, and the gripper's pick-and-place — is computed relative
to that location's teachpoint.

> [!CAUTION]
> A wrong teachpoint is the most direct way to crash this machine. The software
> will drive the head to whatever coordinates the profile contains. Teach with
> the head empty or with tips only, jog in small steps, keep the Z axis high
> until X and Y are confirmed, and read [safety.md](safety.md) before you
> start.

### Teaching a location

1. Connect and initialize the instrument (`POST /api/connect`, then
   `POST /api/initialize`), so all axes are homed and positions are meaningful.
2. Install the tip you intend to use as the teaching reference, and make sure
   `head.teach_tip_id` names it.
3. Jog the head over the target location using `POST /api/jog`:

   ```bash
   curl -X POST http://localhost:8000/api/jog \
        -H 'Content-Type: application/json' \
        -d '{"axis": "X", "step": 1.0, "direction": 1, "speed": "SLOW"}'
   ```

   Jog X and Y first at a safe height, then lower Z in decreasing steps until
   the reference position is reached.
4. Record the current position as the teachpoint:

   ```bash
   curl -X POST http://localhost:8000/api/teachpoint/5/teach_current \
        -H 'Content-Type: application/json' -d '{}'
   ```

   The path segment is the location number, 1–9. The handler reads the live X,
   Y, and Z positions, stores them as that location's teachpoint, updates
   `head.teach_tip_id`, `teach_tip_capacity`, and `teach_tip_length_mm` from
   the tip in use, and saves the profile to disk. An optional body of
   `{"tip_id": "..."}` or `{"tip_capacity": 200.0}` records a different
   reference tip.
5. Verify with `POST /api/move_to_location` at a generous `approach_height`
   before trusting the location in a protocol.

Two related endpoints:

- `GET /api/teachpoint/{location}` returns the stored teachpoint, or `null`
  when the location has none.
- `POST /api/teachpoint/{location}` sets one explicitly from a body of
  `{"x": ..., "y": ..., "z": ...}`. Useful for restoring a known-good value,
  and equally capable of causing a crash if the numbers are wrong.

Teach all nine locations you intend to use. Because the taught Z is
tip-length-compensated, switching to a longer or shorter tip does not require
re-teaching — but it does require the tip definitions in `config/tips.yaml` to
carry correct lengths.

---

## 5. Axis calibration

### Axes and their units

| Axis | Motion | Engineering unit |
|---|---|---|
| `X` | Gantry left–right, across deck columns | mm |
| `Y` | Gantry back–front, across deck rows | mm |
| `Z` | Pipette head vertical | mm |
| `W` | Pipettor plunger / fluid displacement | µL |
| `G` | Gripper open/close | mm |
| `Zg` | Gripper vertical | mm |

### `ticks_per_eng_unit`

This is the encoder scale: how many controller ticks correspond to one
engineering unit on that axis. Every position, velocity, and acceleration the
driver sends is multiplied by it, and every position read back is divided by
it.

Built-in defaults, used when the profile does not override them:

| Axis | Default `ticks_per_eng_unit` |
|---|---|
| `X` | 314.96 |
| `Y` | 314.96 |
| `Z` | 1600.0 |
| `G` | 944.88 |
| `Zg` | 787.40 |
| `W` | 1.0 (placeholder — set this) |

**If `ticks_per_eng_unit` is wrong, every motion on that axis is wrong by the
same ratio.** A value that is half the correct one turns a commanded 10 mm move
into 20 mm of travel; the machine does not know this and will happily drive the
head past the deck. The failure is silent until something collides, which makes
this a value to verify rather than guess: command a known move on a free axis
and measure the actual travel.

Controller-specific behaviour worth knowing:

- `agile_7612` and `agile_srt` load `ticks_per_eng_unit` from the profile for
  every axis at connect time. These are the controllers where the profile value
  matters most.
- The legacy `agile` controller uses its own built-in scales and a W default of
  48.0 ticks per microlitre; it does not read the profile value.
- `darwin_native` works in normalized axis coordinates with its own per-axis
  calibration and does not use `ticks_per_eng_unit`.
- The W axis is scaled in ticks per **microlitre**, not per millimetre, and its
  correct value depends on the installed pipettor. The default written into a
  freshly generated profile is a placeholder; the shipped example profiles use
  448.0. Setting it from the parent-class default instead of the profile is a
  known source of wrong aspirate and dispense volumes.

### Other per-axis fields

| Field | Meaning |
|---|---|
| `min_range` / `max_range` | Software travel limits in engineering units. Motion targets in the gripper and pick-and-place sequences are clamped to this range, and X/Y bounds feed path planning. Widening them past the physical envelope removes a software guard. |
| `homing_offset` | Offset applied between the home sensor and the coordinate origin, so that positions after homing are expressed in deck coordinates. |
| `home_in_positive_direction`, `home_flag_register`, `home_flag_bitmask`, `home_complete_register` | Firmware-level homing parameters. Leave these as imported unless you are working on the driver. |
| `homing_soft_stop_decel`, `min_move_full_accel`, `check_for_alignment` | Motion tuning parameters carried through from the instrument configuration. |
| `<level>_velocity` / `<level>_acceleration` | Speed profiles for each of `fast`, `med`, `slow`, `homing`, and `safe`. Velocities are in engineering units per second, accelerations per second squared. Both keys of a pair must be present for the level to be applied. |

Start from a shipped example profile for your generation rather than an empty
file — the homing register values in particular are not something to derive
from scratch.

---

## 6. Optional hardware

### Depth camera for deck verification

An **Orbbec Femto Bolt** depth camera can be mounted with a fixed view of the
deck and used to check that the physical deck matches the software's model
before a run: which locations are occupied, and whether that agrees with the
configured deck layout.

On Apple Silicon macOS, use the experimental native USB/Metal bridge described
in [Femto Bolt on macOS](femto-bolt-macos.md). It supplies RGB and depth to the
main **Cameras** panel with `kind: femto_bridge`, an explicit camera serial and
a loopback bridge URL (normally `http://127.0.0.1:8127`). Start it with
`--conversion-backend native --native-profile-dir /path/to/private/unit/profiles`.
The native worker builds with the Xcode Command Line Tools and requires saved
NVRAM plus provisioned profiles for that exact unit and depth mode. Profiles
contain private factory tables and locally translated vendor shaders; automatic
provisioning for arbitrary cameras is not yet available. Native operation does
not require Docker and does not fall back to it. The optional Docker backend
is retained for reference comparisons. See the guide for validation limits and
automatic deck checks; a depth preview is not independent accuracy validation.

The following SDK-service setup applies to platforms supported by the installed
SDK; it does not enable the Bolt's unsupported macOS depth API. The native
bridge above uses its own capture helper rather than `pyorbbecsdk` bindings.

The camera is driven by a **separate vision service** — a small HTTP service
that owns the camera and exposes preview, calibration, and verification
endpoints. The main server proxies to it and never touches the camera directly.
By default the service listens on **port 8101** at `http://127.0.0.1:8101`.

Setup:

1. **Install the Orbbec SDK separately.** The Python bindings (`pyorbbecsdk`)
   are not a dependency of pyBravo and are not installed by the launcher —
   they must be built or installed for your platform following Orbbec's own
   instructions. Put the result where `vision.sdk_root` points; the default is
   `external/pyorbbecsdk`, which is outside version control. OpenCV
   (`opencv-python`) is also required for frame encoding and previews.
2. **Enable vision in the profile:**

   ```yaml
   vision:
     enabled: true
     service_url: http://127.0.0.1:8101
     sdk_root: external/pyorbbecsdk
   ```

   While `enabled` is `false`, all vision endpoints return 404.
3. **Start the vision service** with `scripts/start_vision_service.sh`
   (`scripts\start_vision_service.bat` on Windows), or directly with
   `python -m pybravo.vision_service`. `POST /api/vision/service/start` will
   launch it for you, but that launcher is implemented for Windows only.
4. **Calibrate.** `POST /api/vision/calibration/run` captures a reference image
   and writes a calibration scaffold. Then define the nine deck regions of
   interest: `POST /api/vision/calibration/roi/start` opens the interactive
   region-marking tool in a new console window (Windows), and the same tool can
   be run directly with
   `python -m pybravo.vision.calibrate_rois <reference-image> [location]`.
   Finally, with an **empty deck**, capture depth baselines using
   `POST /api/vision/calibration/capture_baselines`.
5. **Verify** with `POST /api/vision/verify`, which builds the expected scene
   from the current deck assignments, teachpoints, head type, and tip-box
   occupancy, and returns a per-location report.

Calibration is stored in `config/vision_calibration.yaml` and the reference
image under `config/vision_reference/`. Both are created on your machine and are
not tracked in git; `config/vision_calibration.example.yaml` shows the layout. `GET /api/vision/status` reports
whether the service is reachable, whether the SDK imports, and what calibration
exists — start troubleshooting there. If no camera is available the service
falls back to a static reference image, which is useful for development but
tells you nothing about the real deck.

Camera verification is an assistive check, not a safety interlock. It does not
prevent motion.

### RealSense back depth camera

Use `kind: realsense` for a RealSense camera. A `uvc` entry provides a color
picture and cannot supply calibrated depth. The RealSense SDK Python bindings
must be available to the interpreter that runs the vision service; the Orbbec
`sdk_root` setting does not select or install that driver.

Add the camera to the installation's untracked `config/cameras.local.yaml`:

```yaml
cameras:
  - id: back
    kind: realsense
    name: Back depth camera
    roles: [depth, deck_overview]
    serial: "YOUR_CAMERA_SERIAL"
    depth_width: 480
    depth_height: 270
    color_width: 424
    color_height: 240
    fps: 30
```

These defaults use 480×270 depth and 424×240 color at 30 FPS for a D435 on
USB 2. The [D400 series datasheet, Table 4-8](https://www.realsenseai.com/wp-content/uploads/2026/03/RealSense-D400-Series-Datasheet-Mar-2026.pdf)
lists 480×270 as a USB 2 depth mode; its 424×240 entry is a color mode.
The smaller widescreen color image leaves more USB bandwidth for depth and
can show a wider horizontal field than a 640×480 color profile.
Requesting 424×240 depth over USB 2 can therefore fail even at a low frame
rate. Explicit settings remain available for other supported profiles,
including 424×240 depth on USB 3. The service checks the exact requested
profiles and reports incompatible settings without silently changing them.

Keep existing entries when adding this one. Exactly one enabled camera may
have the `depth` role. The vision service uses that camera's existing hub
stream for both preview and deck measurements. If it is unavailable, the
service reports the error; it never substitutes an Orbbec camera or an old
reference photograph. **Find cameras** currently finds network cameras;
it does not enumerate USB depth devices.

In **Vision Calibration**, refresh status and inspect **Live Preview**. It
shows the selected model, serial, USB connection and the fraction of pixels
with measured depth, plus their nearest and median distance. Missing depth
pixels remain missing. Aim at a stationary matte surface, move it through the
working distances, and check coverage before relying on close measurements.
Click the RGB picture to read a 3D point from the latest live pair. Measurements
include their capture time and are in camera coordinates, not the robot's
deck coordinates; keep the scene still because a click can sample a newer
frame than the picture on screen. A colored depth preview alone is not an
accuracy calibration.

The native depth view shows the depth sensor's complete image. The aligned
depth view uses the color camera's field of view so its pixels match the RGB
picture and deck regions. This can hide depth measurements outside the RGB
camera's narrower view. Switching previews does not change the captured
measurement arrays or deck calibration. Unmeasured pixels are black in both
depth views. The displayed field-of-view angles come from each view's factory
intrinsics; stereo overlap and missing measurements reduce usable coverage,
especially at short distances. RGB point measurements still use the aligned
image; the native depth preview does not use RGB click coordinates.

Changing the sensor or stream geometry requires **Start Guided Calibration**,
then marking the nine deck regions and capturing new empty-deck baselines.
The old calibration stays on disk and is not used for a different sensor.
Starting a new calibration archives the previous regions and preserves the
previous reference image. Merely inspecting a new camera never replaces
saved calibration. Camera placement and tip-volume calibration remain
separate, and existing side-camera volume measurements are unaffected.

### Network camera

A small WiFi camera can watch the deck or the head from a fixed position. The
repository includes firmware for the **Seeed Studio XIAO ESP32-S3 Sense** in
`firmware/xiao_esp32s3_cam/`, and any device that meets the
[network camera interface](camera-firmware.md) works the same way.

1. Build and flash the firmware following its
   [README](../firmware/xiao_esp32s3_cam/README.md). WiFi credentials go in a
   `secrets.h` file that is never committed.
2. Give the camera a fixed view and steady light. Fit the board's antenna: a
   weak signal is the usual reason for a low frame rate.
3. Measure it and check it against the interface:

   ```bash
   python scripts/camera_benchmark.py --discover
   python scripts/camera_benchmark.py http://<camera-address> --seconds 10
   ```

4. Add it to pyBravo. Enable vision in the profile, start the vision service
   from the header, then use **Find cameras** in the Config tab and click
   **Add**. Or copy `config/cameras.example.yaml` to `config/cameras.local.yaml`
   and edit it. Give each camera a role that says what it is for, such as
   `head_side` or `deck_overview`.

A camera on a busy shared network can carry far less than its signal strength
suggests. A network of its own, one hop from the computer, made the difference
between 6 and 17 frames per second in testing.

Like the depth camera, a network camera is an observer. It does not prevent
motion.

### USB camera

A camera the operating system exposes as a video device is added to the camera
list with `kind: uvc` and its device number. On macOS the first use asks for
camera permission for the program that started pyBravo; allow it, then start
the vision service again.

### Telling pyBravo where a camera is

A camera is far more useful once pyBravo knows where it is: it can then find
each deck position in the picture and draw what it expects to be there. Do
this once per camera, and again whenever a camera is moved or refocused.

1. Fix the camera's mount and its focus first. Any change afterwards makes the
   result wrong.
2. Teach the deck locations (section 4). The camera is placed relative to the
   taught positions, so it is only as good as they are.
3. Open **Vision Calibration** and find the **Camera Position** card. Choose
   the camera and press **Take Picture**. (With the printed
   [deck position cards](#deck-position-cards) on the deck, **Find Cards** does
   steps 3 to 6 for you.)
4. Choose a point from the list, then click that point in the picture. The
   list offers the four top corners of every plate pad. Mark at least four;
   six or more, spread over the whole picture, give a steadier result.
5. If you can, add one or two points on the head. Pad corners all lie in one
   plane, which pins down the deck well but leaves heights above it less
   certain. With the instrument initialized, jog the head somewhere the camera
   can see it, press **Add Head Point**, and click the end of the A1 barrel (or
   of the A1 tip when tips are on) in the picture.
6. Press **Solve**. Each point is listed with how far out it is, in pixels. A
   careless click stands out; remove it and mark it again. A few pixels is
   good. A fit worse than 12 pixels on average cannot be saved.
7. Press **Save Position**.

8. For the camera to take part in deck checks, save its **empty-deck picture**
   on the same card: clear the deck completely, move the head out of the
   camera's view, and press **Save Empty Deck Picture**. A check compares each
   position with this picture. Take it again after solving the position again,
   and whenever the lighting changes for good. **Check Deck Now** then shows
   what the cameras make of the deck as it stands.

To see the result, switch on **Draw the expected deck over each picture** on
the same page, or in the control panel's Config tab under Cameras. Each pad and
each piece of labware in the deck model is outlined where it should appear, and
in the control panel so is the head, at the position the instrument reports.

Things to know:

- The outlines show where the software *believes* things are. Nothing compares
  them with the picture. If an outline and the picture disagree, either the
  deck is not as the software thinks or the calibration is off.
- Lens distortion is not modelled. With a wide-angle lens, expect outlines to
  drift by a few pixels toward the edges of the frame.
- A camera looking straight down at the deck cannot tell its height from its
  zoom using pad corners alone. Add points at another height (step 5).
- If the solver reports that the picture is a mirror image, the camera has a
  flip setting on. The outlines still line up; turn the flip off if you want
  the picture the right way round.
- The result is kept in `config/camera_calibration.local.yaml`, which is not
  tracked in git.

### Deck position cards

Printable cards that mark each deck position for a camera are in
[`docs/printables/`](printables/). With cards on the deck, pyBravo finds a
camera's position by itself instead of from points clicked by hand (see
[Placing a camera from the cards](#placing-a-camera-from-the-cards) below). Each
card also has a ringed target under the A1 well, for checking a taught location
by eye.

- **Flat cards** (`deck-cards-<format>-well-<paper>.pdf`), one per position,
  the size of a plate footprint, so a pad locates a card as it locates a plate.
  Each carries a large square marker whose number is the deck position (1 to
  9), six small markers numbered position × 10 + 0 to 5, ringed targets at well
  A1 and at the opposite corner well, and the position in plain figures. The
  markers are in the same place on every set, so any set places a camera. The
  rings differ: each set's rings are at the A1 and far-corner wells of that
  plate format. A taught location is the A1 position of a 96-well plate for
  every head, so it is the **96-well set** whose A1 ring lies under the tip at
  a taught location. On the 384-well set the ring is 2.25 mm back and to the
  left of that, where the head goes for well A1 of a 384-well plate.
- **Standing markers** (`deck-standing-markers-<paper>.pdf`), which fold into
  a tent about 40 mm tall with the position's marker on both faces (numbered
  position × 10 + 6 and 7). A camera has to look down at a flat card by twenty
  degrees or more to read it; a camera lower than that reads a standing marker
  instead. They say which position is which and are not for measuring from.

Print at 100% (actual size, not "fit to page") and check that the 100 mm bar on
each card sheet measures 100 mm. Cut on the grey outline, stick each card to
something flat, rigid and matte, and seat it with the black corner at the back
left. The markers are the 4 × 4 square family (`DICT_4X4_100`).

Take cards and standing markers off the deck before anything moves. They are
not in the deck model, so the collision check does not know they are there.

To print other formats or a subset:

```bash
python scripts/make_deck_cards.py --format 96 --paper a4 --positions 1 5 9
python scripts/make_deck_cards.py --standing
```

#### Placing a camera from the cards

1. Fix the camera's mount and focus, and teach the deck locations, as for
   marking by hand. A card is taken to lie in the middle of its pad, where a
   plate would, and the pad is placed from its taught location, so the result
   is only as good as the teaching.
2. Clear the deck and move the head out of the camera's view. Seat a card on
   every position the camera can see, black corner at the back left. More cards,
   spread over the deck, give a steadier result; the four corners and the centre
   are a good minimum.
3. Open **Vision Calibration**, choose the camera on the **Camera Position**
   card and press **Find Cards**. pyBravo takes a picture, reads every marker
   it can, and fits the camera to them. Each marker read is outlined in the
   picture and each card is listed with how far out it is.
4. Read what it says under the picture, then press **Save Position**. Nothing
   is saved until you do.
5. Take the cards off the deck.

What the outlines and the list tell you:

- **Green**: used, and where the fit says it should be.
- **Amber, "left out"**: the card does not line up with the others, and the
  reason is given where it can be worked out: it is turned round, or it is on
  another position. Put it right and press **Find Cards** again. A card left
  out does not affect the result.
- **Blue**: a standing marker. It is named and never measured from.
- **"These cards do not pin the camera down well"**: the fit agrees with its
  own points but would not notice the camera being somewhere else, which
  happens with few markers, or markers all at one end of the deck. The number
  is roughly how far out an outline could be elsewhere on the deck. Add cards.

Under **Card options**:

- **Card thickness.** How thick a card is with whatever it is stuck to.
- **Cards stood on something.** Flat cards all lie in one plane, which leaves
  heights above the deck less certain. Lay one card on labware of known height,
  lined up with its edges, and enter the position and the height, such as
  `5=14.4`. A point marked on the head (step 5 of the list above) does the same
  job: press **Find Cards** first, then **Add Head Point**, click it, and
  **Solve**.

Things to know:

- Reading needs the markers to be several pixels to a cell. From a low camera,
  or a small picture, only the large position markers are read, or none.
- A network camera is also asked for one full-size picture, which shows the
  same view as its live picture in more detail, and markers too small to read
  in the live picture are read there. Its stream pauses for about a second.
  The full-size picture is used only if the markers read in both pictures are
  in the same place in both; otherwise the result says it was left out. The
  position found is for the live picture either way.
- The cards say nothing a camera could not get from points marked by hand.
  They save the clicking and give many more points.
- A camera with a flip setting on sends a mirror image. The cards are still
  read, and the result says so.

### Straightening a camera's view of the tips

A camera that watches the tips from the side is rarely square to them. In its
picture the tips fan out, their ends lie on a slope, and the lens bends the
line of the ends a little as well. pyBravo takes all of that out, because it
knows what is true of the tips: they are parallel, evenly spaced, and end on
one straight line.

1. Put tips on and bring the head to where the camera sees the whole row of
   tips facing it, with a little room either side of the row.
2. Stand a plain card behind the tips: matt black for clear tips, a pale one
   for dark tips.
3. On the **Vision Calibration** page, under **Tip View**, choose the camera,
   the kind of tip on the head and the row of tips, and press **Find Tips**.
   A 384 head seen from the side shows 16 tips 4.5 mm apart; a 96 head shows
   8 tips 9 mm apart.

The page then shows the straightened picture, live. Every tip is an upright
strip, the strips are evenly spaced, and the tip ends are on one row, marked
in green. A row of pixels is one height above the tip ends in every tip, and
the scale is the same along the tips as across them. The picture runs from
just below the tip ends up to where the tips go into the head, so the blank
part of the camera's picture above them is left out.

Things to know:

- Finding the tips moves nothing. It reads a picture.
- Each kind of tip has a view of its own. A longer tip ends somewhere else in
  the picture, and the head is held somewhere else to show it. Do this once
  for each kind of tip the camera will look at; the list shows which kinds
  already have a view. The kinds offered are the tips in the tip list.
- Nothing is asked about a tip's shape or size, only how many tips there are
  and how far apart. Any tip that narrows towards its end is found: slim
  10 µL tips, and larger ones that are a narrow nozzle below a wide body.
- The view is for where the camera is and where the head was. Find the tips
  again if the camera is moved, or to look at the tips with the head
  somewhere else.
- The whole row has to be in the picture and the number of tips has to be
  right. With a tip missing, or one to spare, the tips are not found rather
  than found wrongly, and what was saved before is kept.
- The card is what lets each tip's end be seen. Without it the tips are
  usually still found, but level is worked out from their taper instead and
  may be a degree out. The result says which was done.
- A tip that ends higher or lower than its neighbours is left where it is and
  named in the result: a hanging drop, or a tip not pushed fully on. Tips
  that end well away from one line altogether are refused.
- A network camera is asked for one full-size picture, as for the deck cards,
  and the tips are found there for a finer result. Its stream pauses for
  about a second.
- The scale along the tips depends on the camera's angle of view. A camera
  whose position has been solved supplies its own. Otherwise 80 degrees is
  assumed, the scale is good to a few percent, and the result says so. Level
  and upright do not depend on it.
- The view is kept in `config/tip_views.local.yaml`, which is not tracked in
  git.

### Reading the liquid in the tips

With a camera looking across the tips, pyBravo can say how high the liquid
stands in each tip, from a picture taken before the liquid went in and one
taken after. It reads saved pictures and connects to nothing.

It works on what is in focus. The camera is focused on the tips, so whatever
is behind them is blurred and can change between the two pictures without
harm. Liquid shows as fine detail where the empty tip had none: a thin bar
across the bore at the liquid's surface, and a changed bore from there down
to the tip's end. Every channel of the head draws the same volume, so the
surfaces lie on one line across the row. That line is found from all the tips
together, and each tip is then read on its own beside it.

1. Find the tips for this camera and kind of tip, with the plain card behind
   them (the section above). A view found that way knows where the tips end,
   and heights are measured from there. The card is only needed for that
   step.
2. Fix the camera's exposure, gain and white balance, so that the two
   pictures differ only in what changed
   ([Network camera interface](camera-firmware.md)).
3. With the tips empty and the head where the tip view was found, take a few
   of the camera's larger stills and save them in a folder as
   `before_still_1.jpg`, `before_still_2.jpg` and so on.
4. Draw the liquid, bring the head back to the same place, and take the same
   number of stills as `after_still_1.jpg` and so on.
5. Read them:

```bash
uv run --extra vision python -B scripts/liquid_in_tips.py /path/to/captures \
    --camera side --tip-id st_10ul
```

It prints each tip's height in millimetres and writes `liquid_levels.png` and
`liquid_levels.json` into `liquid-levels/` in the folder. The picture shows
the tips before, the tips after with a yellow mark either side of each tip at
its surface and a green one at its end, and what changed in focus. The marks
are never drawn across a bore, so each surface can be checked by eye.

Things to know:

- A tip with no surface of its own beside the line the others share is marked
  `?` and named. That is the tip to look at: it drew short, or drew nothing,
  or its surface is hidden. It is not given a level of its own, and a `?` is
  neither proof that the tip is empty nor that it is full.
- Use the camera's larger still. The tips need to be about 45 pixels apart or
  more in the straightened picture; the smaller stream picture is too coarse
  and the result says so.
- The head has to come back to the same place. A little to one side is
  allowed for and reported. Higher or lower is not: the pictures must be
  taken at one height.
- Several pictures of each are averaged, which is quieter than one.
- Add `--self-check` to read half the before pictures against the other half.
  It should find no liquid. If it finds some, do not trust a reading of those
  pictures.
- Without `--camera`, or when no tip view is saved for it, a tip view is
  found on the before pictures (`--count`, `--pitch-mm`, `--fov-deg`). The
  tips' ends are then looked for in the pictures themselves, which is good to
  a few tenths of a millimetre, and when they cannot be told from what is
  behind them no heights are given.
- Nothing is asked about the tip's shape. The reading has been tried on real
  pictures of 10 µL tips; larger tips are covered by drawn pictures only so
  far.
- Like every camera check, this is a second pair of eyes. It moves nothing
  and permits nothing.

#### Measuring what volume stands at what level

The camera reads millimetres. What volume that is depends on the tip's bore,
so it is measured rather than worked out: draw a known volume, read the
height, and keep the pair. A handful of volumes across a tip's range make a
catalogue, and every later reading for the same camera and kind of tip is
then given in microlitres as well.

For each volume, take the before and after pictures as above, and add
`--calibrate-ul` with the volume that was drawn:

```bash
uv run --extra vision python -B scripts/liquid_in_tips.py /path/to/captures_2ul \
    --camera side --tip-id st_10ul --calibrate-ul 2
```

- Take a fresh before picture for each volume. A tip that has held liquid
  does not look quite like a dry one, and the before picture has to be of the
  tips as they are just before the liquid goes in.
- Five or six volumes across the range are enough for a tip that tapers
  evenly, the smallest and largest volumes you mean to check among them.
  Between two measured levels the volume is taken to grow as a power of the
  height, which is how a tapering bore fills.
- Where a tip changes shape, as a larger tip does where its nozzle meets its
  body, measure a volume close to either side of the change. A reading that
  falls between two levels with a change of shape between them can be a
  tenth out.
- A reading is kept only when it found liquid, knows the tips' ends, and at
  least three quarters of the tips agree on the level. Otherwise it says why
  and keeps nothing.
- Measuring a volume again adds a reading; the level used is the middle of
  the readings. Readings of one volume that differ by more than 0.4 mm are
  pointed out, as are levels that are out of order, and nothing is read from
  a catalogue that is out of order.
- A height a little past the lowest or highest measured level is still given
  a volume, and said to be past it. Further out, no volume is given.
- With only one volume measured, a tip standing near that level is given a
  rough volume and the bounds it lies between, since one level does not say
  how fast the volume grows with height. Measure more volumes before relying
  on it.
- Heights differ from tip to tip by a few tenths of a millimetre even when
  the volumes are the same, mostly because tips do not all seat at one
  height. A tip view found with the plain card measures each tip from its own
  end and keeps that small.
- `--levels` lists what has been measured and `--forget-ul 2` forgets the
  readings of one volume.
- `--expect-ul 5` checks a reading against the volume that was meant. It
  names each tip not within 10 percent of it (`--within-percent`), or with no
  volume read, and the command ends with status 1 if there are any.
- The catalogue is for one camera mount and one kind of tip, and is kept in
  `config/tip_levels.local.yaml`, which is not tracked in git. Move the
  camera, or find the tips again with the head somewhere else, and measure
  again.

### Barcode reader

A **Microscan MS-3** fixed-mount scanner can be attached over a serial port and
assigned to a deck location. The reader is an independent device: pyBravo
opens the serial port itself and triggers a read. When a plate at a different
location needs scanning, the plate is picked, placed at the reader's location,
scanned, and returned.

```yaml
accessories:
  devices:
    - id: barcode_reader
      type: barcode_reader
      name: Barcode Reader
      enabled: true
      location: 6
      holds_labware: true
      connection:
        kind: serial
        port: COM5
      settings:
        device_type: ms3
        side: east
```

| Field | Meaning |
|---|---|
| `connection.port` | Serial device name (`COM5`, `/dev/ttyUSB0`, …). |
| `settings.device_type` | Protocol preset. `ms3` is the supported value. |
| `settings.side` | Which side of the plate the scanner reads — `east` or `west`. |
| `location` | Deck location 1–9 where the scanner is mounted. Set this correctly: it determines where plates are moved to be read. |

The `ms3` preset configures the port at 9600 baud, 7 data bits, even parity,
1 stop bit, and handles triggering and no-read responses. Only the port and
device type are user-configurable; the rest of the serial parameters come from
the preset. The driver is created lazily, so selecting a profile does not open
the port — it opens on first use.

### Teleshake orbital shaker

A **Teleshake** orbital shaking station can be attached over serial and placed
at a deck location, where it holds labware like any other position.

```yaml
accessories:
  devices:
    - id: teleshake
      type: teleshake
      name: Teleshake
      enabled: true
      location: 5
      holds_labware: true
      connection:
        kind: serial
        port: COM4
      settings:
        default_rpm: 2000
        default_direction: NE,SW
```

| Field | Meaning |
|---|---|
| `connection.port` | Serial device name. The port is opened at 9600 baud, 8-N-1, no flow control. |
| `settings.default_rpm` | Default shaking speed. Must be between 100 and 2000. |
| `settings.default_direction` | Default orbit pattern. One of `NWSE`, `NESW`, `EW`, `NS`, `NE,SW`, `NW,SE`. |
| `location` | Deck location 1–9 where the shaker sits. |

Control it with `POST /api/accessories/{accessory_id}/teleshake/start` and
`.../stop`, where `accessory_id` is the `id` from the profile. The start
request accepts an RPM and direction to override the defaults. Runtime status
for all configured accessories is available from `GET /api/accessories`.

Note that a shaker occupies deck space and stands taller than a bare deck
position. Teach the location it sits at with the shaker installed.

---

## 7. First run checklist

1. `controller_type`, `address`, and (for serial) `serial_port` are correct.
2. `head.head_type` matches the physical head, and `teach_tip_id` matches the
   tip used for teaching.
3. `axes` scales and ranges came from a profile for your generation, not from
   guesswork.
4. All nine teachpoints have been taught and verified with
   `POST /api/move_to_location` at a generous approach height.
5. Accessory deck locations match where the devices physically are.
6. The protocol has been dry-run in `simulation` mode.
7. You know where the emergency stop is.

---

## See also

- [safety.md](safety.md) — what can go wrong, and how to avoid it
- [installation.md](installation.md) — getting the software running
- [quickstart.md](quickstart.md) — first run in simulation, then first real move
- [configuration.md](configuration.md) — environment variables, config files,
  and profile switching
- [user-guide.md](user-guide.md) — driving the instrument from the web UI
- [api-reference.md](api-reference.md) — full endpoint documentation
- [troubleshooting.md](troubleshooting.md) — connection and motion problems
- [faq.md](faq.md) — common questions
