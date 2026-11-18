# Femto Bolt acquisition and depth conversion on macOS

Native USB acquisition and Metal depth conversion run on Apple Silicon macOS.
The native path uses a persistent macOS worker for both narrow-field
640 × 576 and wide-field 512 × 512 depth, with no Linux process, Docker
container, or automatic Docker fallback at runtime. RGB, depth, measurements
and deck checks are available through the main pyBravo camera panel.

This is an experimental local implementation, not an official macOS depth
engine release. It currently requires a provisioned private profile for the
specific camera and mode. The profile contains locally translated vendor
compute shaders and that unit's factory calibration tables; these artifacts
are not distributed with pyBravo. Automatic provisioning for arbitrary Bolt
units is not implemented. The optional Linux engine remains available as an
explicit reference backend for development and comparison.

### Native runtime requirements

- Apple Silicon macOS with a Metal-capable GPU and the Xcode Command Line
  Tools (`xcrun clang++`). The Objective-C++ worker builds on first use and is
  cached by source and macOS version. It links to macOS system libraries.
- pyBravo's Python environment and vision dependencies, the native acquisition
  helper, and USB access for the selected camera. Conversion runs as the logged-in
  user and requires no additional administrator grant.
- Saved, hash-verified NVRAM from that camera and its private native profiles.
  A profile is bound to the camera serial, full calibration hash and depth mode;
  dimensions, dispatch layout, resource lengths and resource hashes are checked
  before use. Missing or incompatible profiles stop conversion.

Pass the unit profile directory containing `nfov/profile.json` and
`wfov-binned/profile.json` to `--native-profile-dir` when both modes are needed.
A single mode directory is also accepted, but it cannot serve the other mode.
The local provisioning layout is
`.venv/femto-macos-build/native-profiles/YOUR_CAMERA_SERIAL/`. Keep profiles,
translated shaders, NVRAM and recordings private and untracked. Profiles contain
no saved scene images or fixed captured temperature state: per-frame thermal
corrections and the illumination mask come from the selected unit's calibration.
Provisioning has so far used the official engine offline to extract and verify
its static resources; normal native operation does not repeat that step.

Select `--conversion-backend native` explicitly. The compatibility default is
still `docker`; it is not a fallback for native startup or processing failures.
The SDK checkout is needed to build acquisition and to run the optional Linux
reference, but the native converter does not load its Linux engine library.

## Camera controls and automatic deck checks

Configure a camera with `kind: femto_bridge`, its explicit `serial`, and the
loopback bridge `url` (normally `http://127.0.0.1:8127`). Open **Cameras** from
the main control panel, or `/cameras`, for the full-width workspace. The camera panel
shows RGB beside native depth and provides:

- Start, stop, and narrow/wide field controls using the already-authorized USB
  helpers. The current protected capture commands request 15 FPS.
- A factory-registered RGB view in native depth coordinates. Calibration is read
  directly from the stopped camera without a new administrator grant, checked
  against its serial, hashed, and cached privately. Missing calibration leaves
  native views usable and registration unavailable.
- Pixel measurements with axial Z, radial camera distance, local depth support,
  amplitude, and temporal variation. The selected frame's stream identity and
  sequence prevent a reconnect from answering a click with a different frame.
- **Check deck calibration**, which captures distinct paired frames, analyzes
  the existing printed cards and physical pad edges, and saves a reviewable
  report. Previous runs remain selectable in the panel, with annotated evidence,
  edge lengths, surface-height differences, distance, and temporal variation.

Use managed capture when starting the bridge:

```bash
python -B -m experimental.femto_macos.live_view serve \
  --serial YOUR_CAMERA_SERIAL --nvram /path/to/saved/nvram \
  --conversion-backend native \
  --native-profile-dir .venv/femto-macos-build/native-profiles/YOUR_CAMERA_SERIAL \
  --work .venv/femto-live-preview \
  --socket /private/tmp/pybravo-femto/frames.sock \
  --depth-mode wfov-binned --managed-capture --profile /path/to/profile.yaml
```

After the service is running, routine capture, mode changes, accuracy checks
and review use the interface. Managed capture restarts an interrupted helper,
waits for USB release before opening another, and keeps the HTTP interface
available while capture is stopped. The service never moves the robot.

### What an accuracy check establishes

The check freezes the selected profile's explicit nine-position XYZ geometry.
Configured pad corner spans are 133.22 × 90.93 mm; printed card dimensions are different and are
not substituted for pad dimensions. Same-camera factory rays account for lens
distortion, crop, binning, and pixel centers. Axial Z is multiplied by those
rays to produce camera XYZ; radial range is the resulting vector length.

Markers in the infrared amplitude image identify positions in the native depth
grid. A rigid camera/deck pose uses fixed optics and no fitted depth scale.
Whole positions are held out in turn. Independently measured local planes and
observed physical boundaries supply edge intersections; a length needs its own
edge and both endpoint boundaries. Occlusion, inadequate support, or a failed
position holdout leaves a measurement unresolved. Rejected candidates remain
visible in the report rather than being adjusted to match the model.

The reported edge length is the span between intersections of extended straight
boundary lines: it measures the seating face's virtual rectangular corner
envelope. The original pad mesh has rounded corners (approximately 3.81 mm
radius), so a finite straight section between the rounded corners is shorter.
The mesh seating-face envelope is approximately 133.223 × 90.945 mm; the
configured scene uses the rounded dimensions above. Neither the finite straight
sections nor protruding retention features are interchangeable with that
reference.

For surface-height comparisons, the profile's negative Z teachpoint is treated
as the seating-plane datum. The scene collision box does not distinguish that
plane from the locating features 5.08 mm above the detailed mesh's seat. Its
overall height must not be used to invent a seating-height correction. Absolute
robot Z accuracy remains dependent on the profile's taught datum.

The machine frame is left-handed (`X` right, `Y` toward the operator, `Z` up);
the conversion to the camera frame includes an explicit fixed handedness
change. A pose matrix here must not be blindly treated as a proper rotation.

Reports separate temporal precision, dimensional error, pose reprojection
error, and factory RGB-registration error. RGB checks use observed marker
corners without refitting the factory transform to those same test points.
Wide-mode coverage is also reported within its nominal circular illumination
area, so unilluminated image corners do not count as failed measurements.
Minimum-range flags use radial distance, not axial Z. A limited report does not
write a production robot calibration or authorize autonomous robot motion.

Captures, device calibration, hashes, and reports stay in the private work
directory. They must not be committed to the repository.

### Runtime and performance

Native conversion uses one persistent Metal worker with bounded startup and
frame I/O. It prepares each original raw payload, computes temperature-dependent
coefficients from the unit's factory data, and runs two compute stages. The
unit's field-of-illumination mask and the source adapter's invalid copied tail
are applied before depth is exposed. Invalid pixels remain zero. Worker errors
stay visible and recovery stays on the selected backend; native mode never
launches Docker to conceal a failure.

An independent saved-data comparison covered 34 cases: 18 prepared temperature
cases across both modes and eight original raw frames per mode. Across
10,190,848 depth pixels, 99.9941% matched the official reference exactly; every
pixel accepted by both implementations differed by at most 1 mm. There were
three depth-validity disagreements: native accepted two pixels rejected by the
reference (2183 and 2449 mm), and rejected one accepted at 2340 mm. Thus the
maximum difference including invalid zero values was 2449 mm, not 1 mm.
Amplitude differed by at most one count and had no validity disagreements.
These sparse decisions may reflect floating-point differences between GPU
implementations; the comparison does not prove their cause or establish which
reading is physically correct.

The comparison applies the same source-validity mask to both paths. The older
narrow-field reference archives retain engine values in 34 copied-tail pixels
per frame while marking them invalid separately; the native API returns zero
there. Original reference files were preserved. Temperature cases change input
metadata on saved frames, so they check conversion arithmetic rather than
physical cold-to-warm accuracy.

A 1000-frame identical-input native replay completed in 8.72 seconds with no
output-hash changes. Median GPU processing was 2.06 ms and the 95th percentile
was 3.83 ms on the tested Apple M4. Replay throughput is not live camera FPS;
USB capture, pairing, application load and presentation also affect delivery.
No Linux process was used for this native validation. It establishes agreement
with the retained official outputs for one camera, not broad physical accuracy
or portability to other units.

A subsequent native live observation received 905 wide-field depth frames over
60.388 seconds. Across 61 status samples, delivered depth rate had a median of
15.01 FPS (14.91–15.08 FPS), with no reported drops, converter restarts or errors.
Median frame age was 54.57 ms and the maximum was 91.48 ms. Narrow-field output
also reached 15 FPS. Stop/start and recovery after a deliberately terminated
native worker were checked; recovery took 1.27 seconds. No camera conversion
container was running. This is a bounded observation on one installation, not
a long-duration or physical-accuracy guarantee. The RGB scene was nearly black
in this run, so it did not validate RGB registration.

Requested sensor FPS, delivered depth FPS, frame age, dropped frames, encoding,
and per-stage timing are separate metrics. Higher camera specifications do not
establish application throughput. The installed protected commands request
15 FPS and do not authorize a different frame rate or unbinned mode; changes
to those commands require a separately configured capture path.

### Optional Linux reference backend

Select `--conversion-backend docker` explicitly and omit
`--native-profile-dir` to use the official Linux ARM64 engine in a local
container. This backend requires a local Docker engine and the SDK checkout.
It retains its persistent worker, acknowledged transport, optional lossless LZ4
and bounded recovery. It is useful for generating independent reference outputs;
it is not required for the native workflow above.

Earlier reference-backend tests completed 10,000 saved-frame conversions without
stalls or depth/amplitude differences. Paused and killed workers, truncated
output, corrupt compression and cancellation were tested separately. Those
results describe the container implementation, not native live performance.

## Standalone preview

The standalone `experimental.femto_macos.live_view` service connects a native
RGB/raw-depth capture helper to one persistent local depth engine. Its browser
view places the actual color sensor and native 640 × 576 depth next to each
other, with capture ages, conversion timing, frame counters and pixel distance
readout. The service is separate from the main vision service and robot control.

Start the server as the logged-in user, with the same camera's saved NVRAM:

```bash
python -B -m experimental.femto_macos.live_view serve \
  --serial YOUR_CAMERA_SERIAL \
  --nvram /path/to/saved/nvram \
  --conversion-backend native \
  --native-profile-dir .venv/femto-macos-build/native-profiles/YOUR_CAMERA_SERIAL \
  --work .venv/femto-live-preview \
  --socket /private/tmp/pybravo-femto/frames.sock
```

Open `http://127.0.0.1:8127/`. In a separate terminal, pipe the native helper's
binary output through the unprivileged relay:

```bash
sudo .venv/femto-macos-build/bin/femto_live_capture \
  --serial YOUR_CAMERA_SERIAL --fps 15 \
  | .venv/bin/python -B -m experimental.femto_macos.live_view relay \
      --socket /private/tmp/pybravo-femto/frames.sock
```

Only capture needs elevated USB access with the current macOS transport. The
web server, image processing and native Metal worker run under the normal account.
The Unix socket is accessible only to that account. Keep its parent directory
private and use a short socket pathname to fit macOS's Unix-socket limit.

RGB and depth retain their complete native fields of view and are not aligned
pixel-for-pixel. Pairing uses the nearest host arrival timestamp, not established
hardware synchronization. A disconnected, old or excessively separated pair
is never marked live. Pending raw frames are replaced by newer ones when the
converter falls behind; the displayed frame rate is measured conversion
throughput, not the requested sensor rate. The display-range control only
changes the depth color scale. Invalid depth remains zero and cannot supply a
distance measurement.

The live path also supports `--depth-mode wfov-binned`: native 512 × 512 depth,
120° × 120° field of view, and a nominal minimum operating distance of 250 mm.
This mode selects the SDK's 8192 × 290 raw transport and engine mode 7; those
transport dimensions are not image dimensions. The server and capture helper
must both select the same mode. Capture identity, raw packet dimensions, sensor
header, engine handshake and output dimensions are checked before a frame can
be displayed. Point measurements use the selected native dimensions.

Wide-field acquisition has been verified on the attached camera. Eight distinct
original payloads reported mode 7, 512 × 512 and nine captures; their prepared
engine inputs exactly matched the published SDK byte operations. An independent
conversion of one retained payload produced 512 × 512 depth with the expected
circular coverage. These observations establish acquisition and conversion,
not independent distance accuracy. The native comparison above covers both
wide-field and narrow-field modes; measure live FPS in the running interface.

To select wide mode, add `--depth-mode wfov-binned` to both the `serve` command
and the native capture command above. Optional `--record-frames 8` on `serve`
retains the first eight original raw payloads and their identities in the private
work directory for verification; capture retention is off by default and bounded
to at most 32 frames. Existing files are not replaced.

Tests also cover the wire protocol, color decoding, camera identity, pairing,
stale frames and disconnects. Saved-frame tests do not establish indefinite live
operation; verify advancing live counters and review independent deck accuracy
on each installation.

### One-time permission for passwordless capture

For repeated use, `prepare_usb_access` stages an installer without changing
system permissions:

```bash
python -B -m experimental.femto_macos.prepare_usb_access \
  --binary .venv/femto-macos-build/bin/femto_live_capture \
  --output-dir .venv/femto-usb-access \
  --username YOUR_MAC_ACCOUNT --serial YOUR_CAMERA_SERIAL
```

Review the generated `sudoers.txt` and `manifest.json`, then run the generated
`install.sh` once with `sudo /bin/sh`. This administrator step installs a
root-owned standalone helper and a rule limited to the selected account,
camera serial, 15 FPS argument string and executable SHA256. No Python command,
shell, Docker command or general USB access is authorized by the rule.

The installer requires protected parent directories, validates its binary and
sudo policy, rejects adjacent SDK configuration, and refuses to replace a
different installation. The helper uses only system dynamic libraries and
changes to `/` before SDK initialization. The installed command can then be
used with `sudo -n` in place of the build-directory helper. Removing
`/private/etc/sudoers.d/pybravo-femto-camera` with administrator access revokes
this grant. Updating the binary requires a new reviewed installation; a digest
mismatch does not silently inherit the previous permission.

For passwordless wide-field capture, pass `--mode wfov-binned` to
`prepare_usb_access`. It stages a separate
`/Library/PrivilegedHelperTools/org.pybravo.femto-wide-capture` executable and
`/private/etc/sudoers.d/pybravo-femto-wide-camera` rule. The exact authorized
arguments are `--serial YOUR_CAMERA_SERIAL --fps 15 --depth-mode wfov-binned`.
The existing narrow-field helper remains available. The wide helper requires
its own one-time administrator installation because the previous permission
was pinned to a different executable and argument string.

## SDK support and implementation evidence

The Femto Bolt sends modulated infrared measurements to its host for depth
processing. The supported SDK release examined here, **v2.10.6**, explicitly
excludes the Bolt from macOS support because its proprietary depth engine has
no macOS build. The SDK's macOS transport code and public source are available;
the missing component is the conversion of sensor measurements into calibrated
depth. [Release support matrix](https://github.com/orbbec/OrbbecSDK_v2/releases/tag/v2.10.6),
[maintainer explanation](https://github.com/orbbec/OrbbecSDK_v2/issues/119).

All SDK source references below are pinned to that release. The acquisition
prototype uses published source interfaces and device data. The optional offline
reference helper loads the unmodified official engine through its public plugin
API. The native path instead executes locally translated compute shaders with
private unit-specific tables. Neither those shaders nor the engine binary is
redistributed here. The public core and binary extensions have different
licensing terms. [Source and extension licenses](https://github.com/orbbec/OrbbecSDK_v2/blob/v2.10.6/LICENSE.txt).

| Area | Established so far | Remaining work |
|---|---|---|
| Transport | The native probe receives firmware data and raw sensor payloads. The live helper also receives simultaneous RGB and raw depth with 15 FPS profiles. | Long-term throughput, higher rates and reliable mode changes. |
| Reconstruction | The native Metal worker converts narrow and wide captures using provisioned unit profiles; retained outputs have been compared independently with the official reference. | Broader long-term stability, independent scene accuracy and provisioning for other physical units. |
| Capture metadata | Verified saved payloads reproduce the public SDK input adapter, including temperature inputs and input-tail handling. | Additional raw modes remain unsupported until separately validated. |
| Calibration | Same-camera NVRAM supplies native per-frame thermal corrections and the illumination mask; profile tables are bound to its hash. Factory RGB registration and automatic held-out deck checks are available. | Resolve failed/occluded physical checks and collect wider-range independent evidence before accepting production robot coordinates. |

The device registers raw-phase streaming lazily. Enumeration and basic device
information do not themselves establish that depth can start. Standard depth
sensor requests create `RawPhaseStreamer`, whose constructor requires the
missing engine. Direct access to the SDK's underlying `IVideoStreamPort` can
instead receive transport frames without constructing that class. This is a
source-supported acquisition path. Firmware-data and raw sensor-payload
delivery have both been observed on this Mac.
[Device initialization](https://github.com/orbbec/OrbbecSDK_v2/blob/v2.10.6/src/device/femtobolt/FemtoBoltDevice.cpp#L129),
[raw streamer](https://github.com/orbbec/OrbbecSDK_v2/blob/v2.10.6/src/device/femtobolt/rawphase/RawPhaseStreamer.cpp#L63).

## Raw-format investigation evidence

The observations below describe the original format investigation. The current
native path supports only the validated narrow and binned-wide layouts; these
notes are not permission to treat other raw modes as depth.

The public sensor header contains `frameNum`, capture counts and identifiers,
`phaseStep`, `nPhaseSteps`, `freqId`, a phase-shift numerator and denominator,
and `modFreqVal` in **10 kHz units**. It also describes dimensions, output-format
flags, exposure timing and temperature fields. These fields provide a basis for
discovering the actual acquisition sequence; they do not justify assuming a
fixed frequency list or evenly spaced phase samples.
[Header definitions](https://github.com/orbbec/OrbbecSDK_v2/blob/v2.10.6/src/device/femtobolt/rawphase/depthengine/YeatsFrameHdr.h).

The published streamer maps processed image modes to larger transport rasters:

| Intended processed image | Transport raster in the source |
|---|---|
| 640 × 576 or 320 × 288 | 7680 × 434 |
| 512 × 512 | 8192 × 290 |
| 1024 × 1024 | 8192 × 130, with separate passive-IR handling |

These are container dimensions, not depth-image dimensions. Enumerate the
connected device's profiles before selecting one. The source distinguishes
8-bit compressed input for one mode from 16-bit raw input for others, and
handles header padding. A `uint16` array of transport bytes must not be labelled
millimetres. Sample encoding, signedness, gain representation, ordering and
compression still need explicit validation. Preserve the complete payload so
later decoding can be repeated without another capture.

In the recorded mode-4 burst, all little-endian words in bytes
`[320, 6635520)` have their upper five bits clear. This supports an 11-bit
code carried in a 16-bit word; it does not establish signedness, gain or a
floating-point conversion. The public plugin interface distinguishes
`16BIT_RAW` (MIPI-unpacked raw data) from `16BIT_LINEAR`. The streamer's
floating-point comment is insufficient to justify interpreting the bytes as
IEEE binary16. Only one full sensor header per transport payload was recognized;
the other frequency and phase settings are not established by the first header.
[Plugin input types](https://github.com/orbbec/OrbbecSDK_v2/blob/575347ca742d219ef61b1e214e97043f17f48d23/src/device/femtobolt/rawphase/depthengine/k4aplugin.h).

Applying the published engine-input preparation and comparing planar,
per-pixel-interleaved and per-row-interleaved arrangements strongly favors
nine separate 640 × 576 planes in this recording. Their raw-code plots show
coherent laboratory hardware, and both horizontal and vertical neighbor
differences are smaller than the interleaved alternatives across all eight
frames. This is empirical layout evidence for the observed mode, not a
validated general format or a depth image. Keep diagnostic plots labelled
as uncalibrated code values; brightness has no established distance meaning.

## Calibration and temperature

NVRAM is retrieved through a **1024 × 512 at 5 FPS** firmware-data profile. A
transport header supplies the payload size; the blob is then passed unchanged
to engine initialization. Reading this blob does not require the reconstruction
algorithm. The SDK also registers a calibration-JSON read property, but that
JSON has not been established as a substitute for the NVRAM information.
[NVRAM acquisition](https://github.com/orbbec/OrbbecSDK_v2/blob/v2.10.6/src/device/femtobolt/rawphase/RawPhaseStreamer.cpp#L477),
[calibration property](https://github.com/orbbec/OrbbecSDK_v2/blob/v2.10.6/src/device/femtobolt/FemtoBoltDevice.cpp#L402).

Keep each blob with its camera identity, firmware version, capture mode and a
content hash. Never substitute another camera's calibration. Raw captures,
calibration blobs and laboratory reference measurements remain local and
untracked; synthetic fixtures may be committed.

The upstream adapter supplies both laser and sensor temperatures to the engine.
Its conversion includes fixed constants. Retain the original metadata as well
as any derived temperature, and verify the interpretation on real recordings.
Repeat distance measurements from cold start to thermal steady state before
accepting a temperature correction.
[Temperature inputs](https://github.com/orbbec/OrbbecSDK_v2/blob/v2.10.6/src/device/femtobolt/rawphase/RawPhaseStreamer.cpp#L281).

The offline `unit_calibration` inspector checks the complete record chain and
bounded grayscale PNG data before reporting named fields. The published CCB
types identify the optical fields, row/column phase-offset coefficient layout,
and illumination profile. The PNG contains an illumination profile, not a
phase-offset or depth image. Record identifiers, versions and calibration
versions are retained separately. Extracted field names do not establish the
projection model or the complete physical correction equations.
[Published CCB layouts](https://github.com/analogdevicesinc/ToF/blob/d2861d674386f287b6dcd9ae41d6192e1c6bcc7f/sdk/common/adi/ccb/include/TOF_Calibration_Types.h).

```bash
python -B -m experimental.femto_macos.unit_calibration \
  .venv/femto-captures-nvram-001 \
  --output .venv/femto-unit-calibration-001.json
```

The inspector requires consistent, hash-verified reads and creates a new output
file. Its report is private per-unit calibration data. The optional Linux
reference passes the original complete blob to the engine. Native conversion
uses its own bounded calibration reader for temperature coefficients and the
illumination mask, alongside the calibration-bound private profile; the
inspector's report is not a replacement for the original blob.

## Optional reference conversion of recorded raw data

The `offline_depth` reference runner is separate from native live conversion.
It requires a local Linux ARM64 Docker engine and the SDK
checkout produced by the acquisition build. It uses software rendering inside
the container and requires no camera connection or elevated USB access:

```bash
python -B -m experimental.femto_macos.offline_depth \
  .venv/femto-captures-raw-001 \
  .venv/femto-captures-nvram-001 \
  .venv/femto-depth-001
```

The output directory must be new. The first run builds a local helper image;
subsequent runs reuse it. The runner refuses remote Docker endpoints and checks
that both recordings identify the same camera. It verifies capture hashes,
prepares the supported mode-4 input, and calls the unmodified engine using the
published plugin header. No engine binary or camera calibration is redistributed
with this repository or added to the image layers. Conversion runs without
network access. The report retains input, engine, helper and image identities.
[Public engine interface](https://github.com/orbbec/OrbbecSDK_v2/blob/575347ca742d219ef61b1e214e97043f17f48d23/src/device/femtobolt/rawphase/depthengine/k4aplugin.h).

Each output `.npz` contains `z_mm` (optical-axis distance), `radial_mm` (distance
along the camera ray), `amplitude` and `valid`, all on the 640 × 576 depth grid.
Zero depth is invalid. The validity mask also excludes source pixels affected
by the published adapter's copied input tail; the original engine outputs remain
available for inspection. `depth_report.json` records per-frame coverage,
processing outcomes and provenance. Reported millimetres use the factory engine
and the selected unit's calibration; they are not a declaration that independent
accuracy testing has passed.

The retained burst has passed both axial and radial conversion using engine
version 2.2.0. This closes the saved-raw-to-depth conversion milestone. It does
not yet establish live frame rate, broad scene accuracy, color registration or
safe robot coordinates. The helper never changes production calibration or
opens a robot connection.

## Remaining qualification

Native acquisition, raw-input preparation, thermal correction and metric depth
conversion now have saved-frame evidence in both supported modes. Native
runtime does not depend on the reference container. The implementation remains
experimental: its private shaders are vendor-derived, and profile provisioning
has been demonstrated only for the tested unit.

Further qualification should cover:

1. Sustained live capture, mode changes and recovery under concurrent RGB and
   depth viewing; report delivered rate and frame age separately.
2. Independent physical distances, planar edges and materials across the field
   and temperature range, using held-out targets and sessions.
3. The three observed validity-boundary disagreements and additional recordings
   near weak-signal, saturation and mixed-depth boundaries.
4. Reproducible private provisioning and held-out validation for other units
   using each unit's own calibration. Never copy another camera's profile.
5. Explicit decoding and validation before enabling any additional raw mode.

Multiple reflected light paths can produce plausible but wrong phase-derived
depth. Frequency agreement alone is not a universal guarantee. Published work
demonstrates the importance of modelling multiple paths, while the camera's
documentation identifies saturation, weak signal, illumination boundaries and
mixed foreground/background returns as reasons to invalidate pixels.
[Primary multipath study](https://arxiv.org/abs/1404.1116),
[depth measurement and invalidations](https://doc.orbbec.com/documentation/Orbbec%20Femto%20Bolt%20Documentation/Depth%20Camera%20%28Femto%20Bolt%29).

## Hardware validation

Use a measured target fixture, with its reference uncertainty recorded, to
evaluate static planes at several distances and tilts across the image. Keep
calibration sessions separate from validation sessions: hold out distances,
target materials, camera warm-up runs and acquisition days. Splitting adjacent
frames from one recording between training and testing is insufficient.

Include dark and bright matte surfaces, shiny labware, transparent containers,
water, corners, occlusion edges and moving targets. Record failures rather than
removing difficult cases from the report. Initial qualification applies only to
the tested camera; portability requires held-out physical units with their own
calibration. The published operating ranges begin at 0.25 m in wide modes and
0.5 m in narrow modes, so close-range operation requires separate evidence.
[Hardware specifications](https://doc.orbbec.com/documentation/Orbbec%20Femto%20Bolt%20Documentation/Femto%20Bolt%20Hardware%20Specifications).

Report at least:

- Median signed error, absolute-error percentiles and worst supported error,
  by distance, image region, material and temperature.
- Temporal noise, drift, coverage and the rate of confidently wrong readings.
- Confidence versus observed error, including both accepted and rejected pixels.
- Phase-unwrapping failures, mixed-depth edges and motion artefacts.
- Acquisition rate, processing rate, end-to-end latency, dropped frames and
  reconnection behaviour under concurrent color and depth viewing.

Set numerical acceptance limits from the intended deck-measurement task before
examining the held-out results. Vendor accuracy specifications describe the
supported processing system under stated conditions; they are not performance
claims for this prototype. Reject saturated, ambiguous, unsupported and stale
measurements with explicit reasons. Spatial or temporal filling may be useful
for display, but synthesized pixels must retain their provenance and must not
be counted as measured coverage.

## Build and use the acquisition prototype

The experimental source is in [`experimental/femto_macos`](../experimental/femto_macos/).
It has compiled natively on Apple Silicon; the executable links only to macOS
system libraries and does not load the proprietary depth engine. Running
`--list` with no Bolt connected returned `no_matching_accessible_device` and exit code 2.
After correcting device-table initialization and the SDK's macOS enumeration
exclusion, a connected Bolt was identified by serial on USB 3.1. Opening its
video interface without elevated access returned `UVC_ERROR_ACCESS` (-3).
With elevated access, the native probe opened that interface and enumerated
18 transport profiles, including the firmware-data mode and raw modes at up to
30 FPS. A subsequent hardware test received four 1 MiB firmware-data payloads
at an observed short-burst rate of 4.92 FPS for the requested 5 FPS mode.
All saved payload and metadata hashes verified. Each payload contained the same
485,616-byte blob within the published 26-byte envelope's bounds. The envelope's
counter, timestamp and dimensions were zero; they were not used as timing or
image geometry. The standalone calibration inspector can now identify selected
published record layouts; the depth engine consumes the full blob unchanged.

The immediately following raw-capture process failed during USB descriptor
enumeration, before opening a stream. The same camera later enumerated again.
The pinned macOS USB backend reenumerates the device when
its last claimed interface is released; an immediate reopen during recovery
is the leading explanation, rather than evidence of an unsupported raw mode.
Retain one port across mode changes in a future persistent acquisition session.
For separate processes, wait for the selected serial to enumerate again and
retain each failed attempt's logs.

A subsequent raw-only test received eight distinct 6,666,240-byte payloads at
an observed short-burst rate of 5.02 FPS for the requested 5 FPS mode. Saved
payload and metadata hashes verified. All first headers used alternating-byte
encoding with magic `0x5931`, revision 2, dimensions 640 × 576, mode 4 and nine
declared captures. Their counters advanced consecutively from 2 through 9.
These capture checks establish raw acquisition and recognizable first-header
data. The separate offline conversion described above now establishes engine
processing of the retained frames. Later replay evidence is reported above;
these original short bursts alone do not establish sustained live throughput.
The SDK logged a transfer-queue exhaustion error about 2.8 ms after the last
saved callback. The macOS stop path clears the endpoint before the underlying
stream marks itself stopped; Apple's interface specifies that clearing the
pipe returns outstanding transactions and invokes their callbacks. Queue
retirement during that interval can therefore be reported as a running-stream
error. This mechanism and the timing strongly support shutdown classification
for this occurrence, but the log does not contain individual transfer statuses.
Retain the error with the capture evidence; consecutive saved counters do not
prove lossless transport outside the retained burst.
This standalone raw probe is separate from the live bridge consumed by
the vision service. Automated-test results do not replace a device
capture.

From the repository root, with the macOS command-line developer tools, Git and
CMake 3.16 or newer available:

```bash
./scripts/build_femto_macos.sh
.venv/femto-macos-build/bin/femto_raw_probe --check-build
.venv/femto-macos-build/bin/femto_raw_probe --list
.venv/femto-macos-build/bin/femto_raw_probe --profiles
```

The build script retrieves official source release v2.10.6 at commit
`575347ca742d219ef61b1e214e97043f17f48d23` into `.venv/src/orbbec-sdk-v2`.
Build products stay in `.venv/femto-macos-build`; the script also runs the
hardware-free capture-core tests. The build does not install a
system driver, open a camera, or alter the running vision service.

The direct transport path explicitly initializes the SDK device table.
`--check-build` verifies that the Bolt USB ID is supported without opening USB.
For this experimental target only, CMake generates a copy of the USB enumerator
with its macOS Bolt exclusion removed. The pinned SDK checkout is not modified;
the production depth API retains its unsupported-device behaviour. Manifests
record this change as `transport_patch: bolt_raw_enumeration_v1`.
Regression tests require exactly the known exclusion block and preserve all
surrounding platform logic.

If `--profiles` reports `uvc_open` return code -3, repeat that command with
`sudo` to test elevated USB access. Device discovery alone does not establish
permission to open the video interface. This does not install a system driver.

When the Bolt is connected, inspect `--profiles`, then replace `N` below with
the index of the intended **raw transport profile**. Use `--serial SERIAL` on
the probe commands if multiple matching devices are present. Each capture
requires a new directory whose parent already exists:

```bash
.venv/femto-macos-build/bin/femto_raw_probe \
  --nvram .venv/femto-captures-nvram-001 --frames 4 --timeout 10

.venv/femto-macos-build/bin/femto_raw_probe \
  --capture .venv/femto-captures-raw-001 --profile-index N \
  --frames 4 --timeout 10
```

`--nvram` selects the unique 1024 × 512 at 5 FPS firmware-data profile. It
saves **opaque SDK-delivered UVC payloads**; extraction and interpretation
are separate offline steps. `--capture` saves
the selected raw stream. Both produce binary frame files and a manifest marked
`RAW_NOT_DEPTH`, including device identity, profile, capture metadata and
SHA-256 hashes for each payload and metadata file. Each capture directory
contains an ignore-all `.gitignore`; keep these directories local and untracked.

This is not a USB packet recorder. The upstream backend retains at most 12
bytes of UVC payload header and 255 bytes of additional metadata before the
callback. The saved payload bytes are preserved, but complete USB headers and
frames rejected by the backend are not available to this tool. The SDK sequence
number is a callback counter, so consecutive numbers do not prove that the
sensor dropped no frames.

The manifest distinguishes host timestamps in nanoseconds from unverified
low-level SDK timestamps. Do not use the latter as a calibrated device clock.
`complete: true` means the requested number of callback payloads was saved;
it does not validate their internal structure, decode calibration, or establish
metric depth. Acquisition failures and interruption retain accepted payloads
with `complete: false` and a reason. Limits are 120 frames, a 30-second maximum
frame-wait setting, and 256 MiB of payload and metadata per recording.
The frame-wait limit does **not** establish
a hard deadline for the underlying SDK's stream-start or stream-stop calls.

An incomplete provenance manifest is written before streaming begins. The final
manifest replaces it atomically after payload writes succeed. If writing fails,
the initial record remains marked incomplete; individual files may be partial
and must not be treated as a completed recording.

## Inspect a saved capture offline

The standalone inspector needs Python, with no SDK, camera or elevated access:

```bash
python -B experimental/femto_macos/inspect_capture.py .venv/femto-captures-raw-001
```

It checks frame and metadata lengths and SHA-256 hashes against the native
manifest. It also reports repeated payloads, observed first-header counters,
and the short burst's host callback rate. Firmware-data captures expose the
26-byte envelope's declared blob bounds and a hash of the opaque blob, allowing
repeated reads to be compared without interpreting calibration.

For raw captures, it checks the first header's `0x5931` magic in contiguous and
alternating-byte layouts, then reports the published fields. Header revision
semantics, subsequent headers and sensor sample packing remain unvalidated.
It does not reshape transport bytes into an image or calculate depth.

Exit code 0 and `file_integrity_verified: true` mean only that the saved files
match their manifest. Inspect `source_capture_complete`, `header_evidence`,
warnings and per-frame header errors separately. An incomplete capture may
contain intact files; an intact file may contain an unrecognized sensor header.
The inspector always reports calibrated depth and decoded calibration as
unavailable. It does not modify the recording or its manifest.

## Automatically align the visible printed labels

`experimental/femto_macos/deck_reference.py` builds a self-contained browser
page from a verified raw capture and an existing pyBravo profile. It uses the
same canonical pad geometry as `/api/vision/scene` and the printed marker layout
in `pybravo/vision/deck_cards.py`. All nine XYZ teachpoints must be explicit and
finite in the profile; missing values never fall back to simulation geometry.
Only a subset of the deck needs to be visible. Automatic alignment needs at
least three stable flat markers, which may come from fewer than three cards.

```bash
python -B -m experimental.femto_macos.deck_reference \
  --capture .venv/femto-captures-raw-001 \
  --profile profiles/your-profile.yaml \
  --output .venv/femto-deck-review-001 --automatic
```

Open the generated `index.html` in a browser. Detection runs locally with
NumPy, OpenCV and SciPy; no agent, manual clicks or camera access is required.
It checks each distinct saved payload, searches two fixed contrast mappings
across nine candidate slices, and gives each distinct frame one temporal vote.
Standing markers, conflicting same-ID detections and unstable corners are
excluded with recorded reasons. A marker must recur in at least three distinct
frames and at least half the distinct verified frames.

The solver compares a planar homography with a bounded one-term radial model
using the fitting error. Each complete marker is then withheld in turn and
predicted from the remaining markers. The fixed acceptance limits are 3 pixels
RMS for the fit and each withheld marker, and 6 pixels maximum for each
withheld marker. The report retains both models and every diagnostic; it does
not discard a difficult marker to improve the score. These checks measure
internal prediction consistency, not independent physical accuracy.

The page opens with the automatic result, detected corners and projected card
outlines. Solid green outlines are measured marker corners; dashed amber
outlines are predictions, including any portions outside the measured area.
Download the report to retain the model, diagnostics, accepted and rejected
evidence, capture hashes, camera identity and frozen geometry references.
An enhanced contrast view and the original nine raw-code slices are available
for inspection. Contrast processing does not establish numeric sample meaning.

In the retained eight-frame recording, four stable flat markers identify
positions 1, 2 and 5. The radial model fits their 16 corners at about 0.9 pixels
RMS, compared with 2.2 pixels for the plain homography. The worst withheld-marker
RMS remains about 5.7 pixels, so the result is correctly marked `limited`.
The same recording informed model development; these are diagnostic results,
not an independent accuracy benchmark.

Manual pad-corner tools remain optional, hidden by default in automatic mode.
Without `--automatic`, the page opens directly in manual review mode. Manual
points refer to the pad's outside top corner, not the smaller printed card.

Drafts can be reviewed, changed, exported and imported. They retain camera
serial, stream profile, capture and frame hashes, image coordinates, slice,
and the frozen profile/geometry reference. Browser storage is a convenience;
export retains a portable JSON copy. Imports refuse a different recording,
reference snapshot or out-of-bounds point. The page makes no network requests.

This estimates image alignment on the deck plane. It assumes flat, unturned
cards at their configured positions and does not establish factory intrinsics,
metric depth, height above the deck or a robot motion target. The radial model
has a fixed assumed image center; it is not a measured lens calibration and
cannot be used as a plain production camera projection. No calibration is
written to the running vision service. Generated bundles and exported reports
contain local geometry and recordings and must remain untracked.

## Estimate distance references from the labels

Add `--metric-reference` to the automatic review command to fit a provisional
camera pose and estimate the straight-line distance from its optical center to
each detected marker center. This uses the known three-dimensional marker
coordinates, square pixels, a fixed image center and one bounded radial term.
It searches both image senses while retaining the machine frame's handedness.
Only positive-depth, monotonic projections from above the deck are retained.
The optional `vision` dependencies include the required NumPy, OpenCV, SciPy
and Pillow packages.

The browser shows these ranges, their variation across alternate fits and a
downloadable `metric_reference.json`. It also retains axial camera Z, which is
different from straight-line range. The projected physical marker center is
used; averaging image corner coordinates would introduce perspective error.
Inter-marker distances are calculated directly from the configured geometry.

For the retained recording, the provisional camera-to-marker ranges are about
244 mm for marker 2, 340 mm for marker 5, 195 mm for marker 12 and 255 mm for
marker 23. Whole-marker holdouts and principal-point perturbations span about
11–12 mm per marker. These spans are sensitivity diagnostics, not confidence
intervals or accuracy specifications. The main image fit is about 0.9 pixels
RMS, but withholding marker 12 raises its prediction error to about 11 pixels.
The result therefore remains provisional. A nearly frontal planar view also
triggers an explicit focal-length/distance ambiguity flag.

These ranges can supply reference candidates for a depth-decoder experiment.
They do not calibrate the distance sensor by themselves: the sensor's phase
measurements still need a verified interpretation and unit-specific corrections.
Fitting a separate correction at every pixel in this one stationary view would
reproduce the known deck without establishing that a changed scene is measured
correctly. The report always leaves sensor calibration and production writes
false; incomplete reference fits leave the image review available with a reason.

An offline test of a signed, companded raw-code interpretation found repeatable
candidate phase signals at the projected marker centers across all eight
frames. This hypothesis follows a
[public sample-decoding experiment](https://github.com/LukeSchoen/OpenK4A/blob/f192ef34b3df2845d944c7065ce6d1ec4b7bdb7a/src/openk4a_frame.c#L200-L276);
it is not a verified Bolt format specification. Candidate phase repeatability
was about 0.002–0.011 radians, but using the first header's 198 MHz value and a
common phase offset left about 1.23 radians RMS disagreement with the inferred
marker ranges. Allowing a free slope still left about 1.04 radians RMS. That
simple conversion is rejected. Frequency/phase assignments, spatial corrections
and the optical reference all remain subjects of validation. No foreign-unit
calibration tables or scene-specific per-pixel corrections were applied.

## Add known pad edges as calibration constraints

An annotated screenshot can supply larger geometric references than the small
printed markers. `experimental/femto_macos/edge_reference.py` detects separate
red and orange strokes and registers the underlying screenshot to the verified
raw recording using image features. Colored annotations are masked out of that
registration. Crop and resize are estimated from the images; deck dimensions
never determine the screenshot-to-sensor transform. Refused registrations do
not emit native endpoint coordinates.

`experimental/femto_macos/edge_calibration.py` combines the registered endpoints
with explicit canonical world-edge coordinates. Its edge input is a JSON list
with `id`, `world_endpoints_mm` (two XYZ points), `pixel_endpoints_px` (two native
image points) and `sigma_px`. The image endpoints are observations; world
coordinates are model references. A shared physical corner is counted once,
without gaining precision merely because two strokes touch it. The declared
3-pixel annotation allowance is separate from screenshot registration error.
It is an optimization weight, not a measured standard deviation.

The long pad edges are 133.22 mm and the short edges 90.93 mm in the canonical
model. The detailed pad mesh corroborates those dimensions within 0.02 mm.
Small locating features extend above the seating face; do not use their tips
as the continuous top-edge endpoints. Printed-card dimensions are smaller and
must not be substituted for pad dimensions.

On the retained annotated image, screenshot registration has 0.276 native-pixel
RMS over 581 image-feature matches. Adding two long edges and one short edge
reduces the worst whole-marker prediction RMS from 11.08 to 5.51 pixels. This is
a material improvement, but it still exceeds the unchanged 3-pixel criterion.
The report retains baseline and combined fits, whole-marker and whole-edge
holdouts, endpoint uncertainty, model ranges and false sensor-calibration flags.

A separate raw-signal experiment fitted a common phase slope and offset
directly to those three physical lengths. With a fixed 5×5 sampling patch,
the candidate selected by training error reproduced the lengths at about
1.10% relative RMS. Six marker spacings excluded from that range-conversion
fit disagreed by about 39.2% relative RMS. The camera-ray model still uses the
printed-marker geometry, so this is a consistency diagnostic rather than
independent hardware validation. Known lengths can constrain a conversion;
matching those training lengths alone does not establish calibrated depth.

## Survey other visible pads without refitting the camera

The offline `pad_edge_survey` uses a saved combined edge-calibration model and
the frozen `reference.json` scene to identify search strips around all pad
boundaries. It searches actual raw-image gradients across each strip without
favoring the model's predicted position. Each distinct saved payload contributes
one temporal observation; the nine candidate slices are combined into one fixed
contrast image and do not count as nine independent frames.

```bash
python -B -m experimental.femto_macos.pad_edge_survey \
  .venv/femto-captures-raw-001 \
  --scene .venv/femto-deck-review-001/reference.json \
  --model .venv/femto-edge-calibration.json \
  --output .venv/femto-pad-edge-survey.json

python -B -m experimental.femto_macos.range_signal_survey \
  .venv/femto-captures-raw-001 \
  .venv/femto-deck-review-001/reference.json \
  .venv/femto-edge-calibration.json \
  .venv/femto-pad-edge-survey.json \
  --output .venv/femto-range-signal-survey.json
```

These commands require existing input reports and create new output files.
The raw recording, scene and optical model are tied together by hashes. Neither
command opens hardware or writes production calibration.

The edge report retains competing gradient peaks, clipping, invalid lens-domain
sections and reasons for refusal. It requires at least three distinct frames,
three-quarters temporal support, sufficient visible edge length and a dominant
gradient peak. Missing boundaries remain unresolved: weak contrast and occlusion
cannot reliably be distinguished. Partial edge sections are never joined across
invalid rays or image boundaries. Corners are excluded, so accepted samples do
not constitute a fully observed polygon. A printed-card border and a nearby
molded rim can still be indistinguishable at this resolution. Half-pixel search
steps and repeatable contrast do not imply half-pixel physical accuracy.

The signal report compares candidate phase repeatability and return amplitude
inside inset pad regions, near accepted edges and on printed-marker regions.
Regions remain model projections supported by observed boundaries; they are
not independently measured surface polygons. Near/far associations require
support on adjacent edge directions and exclude overlapping projected pads.
The candidate raw-code decoding and phase grouping remain unvalidated. A flat
marker can return light; ink, surface material and angle can change that return.
Boundary pixels can also mix the foreground and background, which is why
interior and edge-adjacent statistics are kept separate.

For an optional optical position estimate, `pad_position_fit.fit_pad_position`
accepts the fixed camera model, a pad's nominal center and the edge report's
`observations`. It fits only planar XY displacement at the configured pad height,
requires independent edge directions and refuses underconstrained fits. The
result may absorb camera-model error or a card/rim mismatch rather than physical
pad displacement. Camera-to-pad range remains an optical estimate, not a depth
sensor reading. Model distances, image residuals and short-burst phase stability
do not establish sensor accuracy or its change with distance. Keep all generated
reports and capture-specific geometry untracked.
