# rnk-rpi

RPi part of the infamous ROBOT NA KOLYOSEEKAKH project.

A Raspberry Pi service that controls a **motorized 3-wheeled platform**
(2 independently driven wheels + 1 free-rolling caster wheel) through an
**L298N dual H-bridge motor driver module**, and acts as a **control proxy**
for a separate **ONVIF/RTSP IP camera** (pan/tilt/zoom + JPEG snapshots).

The service exposes a small HTTP API:

| Method | Path                    | Description                                                  |
|--------|-------------------------|---------------------------------------------------------------|
| POST   | `/rnk/schedule`         | Enqueue a command: `{"move": <cm>}` or `{"rotate": <deg>}`, optional `"speed"` |
| GET    | `/rnk/schedule`         | Queue, active error, last motion report and odometry pose     |
| POST   | `/rnk/stop`             | Halt the motors immediately and clear the queue                |
| POST   | `/rnk/errors/reset`     | Clear a recorded stall/obstacle error                          |
| POST   | `/rnk/pose/reset`       | Make the current position the odometry origin                  |
| GET    | `/rnk/coast`            | Learned per-wheel coast compensation                           |
| POST   | `/rnk/coast/reset`      | Forget the learned coast compensation                          |
| POST   | `/rnk/camera/ptz/absolute` | Move the camera to an absolute pan/tilt/zoom position       |
| POST   | `/rnk/camera/ptz/relative` | Move the camera by a pan/tilt/zoom delta                    |
| POST   | `/rnk/camera/ptz/stop`  | Stop any in-progress camera movement                           |
| POST   | `/rnk/camera/home`      | Point the camera straight ahead (body axis), tilt 0            |
| GET    | `/rnk/camera/status`    | Current camera PTZ position + capabilities                     |
| GET    | `/rnk/camera/snapshot`  | Capture a single JPEG frame from the camera's RTSP stream (`?overlay=true`: with distance marks) |
| GET    | `/rnk/camera/overlay`   | Distance/direction marks (JSON) for drawing over the video      |
| POST   | `/rnk/audio/play`       | Upload an audio file and play it immediately on the default output |
| GET    | `/rnk/audio/output`     | Which output playback goes to (Bluetooth speaker or built-in) |
| GET/POST | `/rnk/audio/test`     | Speaker test sound: `{"playing": true\|false}` starts/stops a beep pattern (auto-stops after 2 min) |

It also runs a plain TCP server (default port `5001`, not part of the HTTP
API above) that continuously streams captured microphone audio to
whichever client connects — see [Audio capture](#audio-capture-continuous-mic-stream).

Commands are executed **strictly one by one**, in the order received, by a
single worker thread. After every command the motors are stopped, so the
platform is never left moving on its own.

## How it works

```
HTTP client ──> Flask API (POST /rnk/schedule)
                    │ enqueue
                    ▼
              CommandScheduler (thread-safe queue)
                    │ one command at a time
                    ▼
              MotorDriver (RPi.GPIO: PWM + direction pins)
                    │
                    ▼
              L298N module ──> left wheel motor / right wheel motor
```

* **`move`** — both wheels run in the same direction until each wheel's
  encoder reports enough ticks to cover the distance (cm). Positive =
  forward.
* **`rotate`** — wheels run in opposite directions (pivot in place) until
  each wheel's encoder reports enough ticks for the angle (degrees).
  Positive = clockwise (viewed from above).
* **`speed`** — optional cruise speed as a fraction of the calibrated
  `MAX_WHEEL_SPEED_TPS`, (0, 1], default 0.4.

Motion is closed-loop on the wheel encoders (`app/motor/control.py`):

* **Speed profile** — each command follows a trapezoidal profile
  (accelerate, cruise, decelerate) instead of a step in power, which
  reduces wheel slip and overshoot.
* **Per-wheel PI control** — each wheel tracks the planned position with
  a feedforward duty (from the planned speed) plus PI correction, so a
  wheel under load gets *more* power rather than slowing down or stalling.
* **Synchronization** — the plan never runs more than `MAX_LEAD_TICKS`
  ahead of the slower wheel. If one wheel is held back, the other waits
  for it instead of pivoting the platform around it.
* **Stall handling** — a wheel that should be turning but produces no
  ticks gets a kick (`START_KICK_DUTY`), then a boost
  (`STALL_BOOST_DUTY`), and after `WHEEL_STALL_ABORT_S` the command is
  aborted: motors stop, the queue is cleared, and the failure is reported
  by `GET /rnk/schedule` until cleared with `POST /rnk/errors/reset`. A
  sustained divergence between the wheels (one turning without being
  driven) is reported the same way.
* **Precise stop** — each wheel is switched off from the encoder callback
  the moment it reaches its cut-off tick, and the next command waits until
  both wheels have come to rest.
* **Coast compensation** (`app/motor/coast.py`) — wheels keep turning a
  few ticks after cut-off, unequally (forward the left wheel coasts more,
  backward the right one), which made straight moves drift. The coast is
  measured after every completed command and learned per command kind,
  wheel and direction (moving average, kept in `state/coast.json`); the
  next command cuts each wheel that much earlier. `GET /rnk/coast` shows
  the values; `POST /rnk/coast/reset` after drivetrain changes.
* **Motion report** — after each command `GET /rnk/schedule` reports what
  the wheels actually did (`last_motion`): travel per wheel, heading
  change, duration against the planned duration, and whether a **contact
  is suspected** (a wheel stopped mid-motion although driven well above
  `MIN_DUTY`, or the command took over `CONTACT_DURATION_RATIO` times its
  plan). Rotations need kicks routinely on real floors, so for them stalls
  don't count and the time rule is looser (`CONTACT_ROTATE_*`: over 5x the
  plan and at least 2.5 s over). Contact is reported, not acted on: a kick or the PI controller
  often pushes a light obstacle away, which used to go unnoticed.
* **Odometry pose** — wheel travel is integrated into `pose`
  (`x_cm` right, `y_cm` forward of the origin, `heading_deg` clockwise),
  reset with `POST /rnk/pose/reset`.

Note: the encoders measure wheel rotation, not ground motion — if *both*
wheels slip, the platform can't tell. That needs an extra sensor (IMU /
optical flow).

All physical parameters (wheel diameter, wheel separation, encoder ticks
per revolution, gear ratio, PWM duty, GPIO pins, limits) live in
**[`app/motor/constants.py`](app/motor/constants.py)** — see
[Calibration](#calibration) before first use.

## Hardware

* Raspberry Pi (any model with GPIO; tested against Raspberry Pi OS)
* L298N dual H-bridge motor driver module
* 2× DC gear motors (one per driven wheel)
* Motor power supply: **7–12 V** (e.g. a 2S 7.4 V or 3S 11.1 V Li-ion
  pack, matched to the motors' rated voltage) — **do not** power the motors from the Pi's 5 V rail
* 3-wheeled chassis with a free-rolling caster wheel
* An ONVIF-compatible PTZ IP camera on the same network, reachable from the
  Pi over HTTP (ONVIF control) and RTSP (video) — connected over Wi-Fi/PoE,
  not wired to the Pi's GPIO

### Wiring

| L298N pin | Raspberry Pi (BCM GPIO) | Purpose                    |
|-----------|-------------------------|----------------------------|
| IN1       | 17                      | right wheel direction A (PWM) |
| IN2       | 27                      | right wheel direction B (PWM) |
| IN3       | 22                      | left wheel direction A (PWM)  |
| IN4       | 23                      | left wheel direction B (PWM)  |
| GND       | any GND pin             | **must** be connected      |
| + (motor supply) | 7–12 V battery   | **not** the Pi's 5 V       |

| Encoder signal | Raspberry Pi (BCM GPIO) | Purpose                |
|----------------|-------------------------|------------------------|
| left encoder   | 5                       | left wheel tick count   |
| right encoder  | 6                       | right wheel tick count  |

Motor outputs: `OUT1/OUT2` → **right** motor, `OUT3/OUT4` → **left** motor
(as wired on this platform). The channel ↔ wheel mapping lives in
`GPIO_PINS`; each wheel's motor channel and its encoder must be on the same
side there. If they're crossed, the controller's corrections go to the
wrong motor: one wheel runs away while the other stops, and commands abort
with a "diverged" error. To check: drive each channel alone and see which
encoder pin counts.

`ENA`/`ENB` are **not** wired to the Pi: speed is controlled by driving
PWM directly on whichever direction pin (`IN1`/`IN2`/`IN3`/`IN4`) is
active for the current motion, so `ENA`/`ENB` should be jumpered to a
fixed "always enabled" voltage on the L298N board itself.

Each motor has one encoder. Only a single trigger signal per motor is
needed (no quadrature A/B channels), since the commanded direction is
already known — the driver just counts pulses while a motor is driving.

> ⚠️ **Shared ground is mandatory.** The battery GND must be connected to
> the Pi GND, otherwise the GPIO signals have no common reference and the
> motors will behave erratically (or damage the Pi).
>
> ⚠️ If your L298N board's pin layout differs, update `GPIO_PINS` in
> `app/motor/constants.py` to match.

## Setup & deployment (on the Raspberry Pi)

```bash
# 1. Get the code
git clone <repo-url> rnk-rpi
cd rnk-rpi

# 2. One-shot setup:
#    - apt deps (python3-venv, python3-pip)
#    - .venv + pip install -r requirements.txt
#    - adds your user to the "gpio" group (needed for /dev/gpiomem)
#    - installs, enables and starts the rnk-rpi systemd service
./scripts/setup.sh
```

The service binds to `0.0.0.0:5000` (configurable in `app/config.py`), so
you can command the robot from any device on the local network.

`setup.sh` also installs `ffmpeg` (used to grab camera snapshots) and
`alsa-utils` (used to play audio via `aplay`), and creates a `.env` file
from `.env.example` if one doesn't already exist — edit it with the
camera's real IP address and credentials (see [Camera
control](#camera-control)) and restart the service.

### Service management

`setup.sh` also installs a sudoers drop-in that lets your user run the
service's `systemctl`/`journalctl` commands **without a password prompt**.
Use the `scripts/rnk-rpi` wrapper for this:

```bash
./scripts/rnk-rpi status          # is it running?
./scripts/rnk-rpi logs            # live logs (Ctrl-C to stop)
./scripts/rnk-rpi logs-once       # last 50 log lines
./scripts/rnk-rpi restart         # after editing code/constants
./scripts/rnk-rpi stop            # stop the service (motors halt)
```

(Plain `systemctl`/`sudo systemctl` still work too, but may prompt for a
password since they aren't covered by the sudoers rule.)

The service restarts automatically on crash (`Restart=always`) and starts
automatically on boot (`systemctl enable`, done by `setup.sh`). On any
shutdown the driver is cleaned up, so the motors are never left energized.

## API reference

### `POST /rnk/schedule`

Enqueue a motion command. The body must be a JSON object with **exactly
one** of `move`/`rotate`, plus an optional `speed`:

```bash
# Move forward 70 cm
curl -X POST http://<pi-ip>:5000/rnk/schedule \
  -H 'Content-Type: application/json' \
  -d '{"move": 70}'

# Rotate 35 degrees clockwise (in place) at a custom speed
curl -X POST http://<pi-ip>:5000/rnk/schedule \
  -H 'Content-Type: application/json' \
  -d '{"rotate": 35, "speed": 0.6}'

# Lunge 50 cm, fast (games)
curl -X POST http://<pi-ip>:5000/rnk/schedule \
  -H 'Content-Type: application/json' \
  -d '{"move": 50, "speed": 1.0, "profile": "sport"}'
```

`profile` (optional): `"precise"` (default) brakes gently (`DECEL_TPS2`)
so moves stop on target, and caps rotations at `ROTATE_MAX_SPEED`.
`"sport"` is for games: about 3x harder starts and stops
(`SPORT_ACCEL_TPS2`/`SPORT_DECEL_TPS2`) and faster turns
(`SPORT_ROTATE_MAX_SPEED`), so short moves are roughly twice as fast, at
the price of a few cm of overshoot. Coast compensation learns sport moves
separately (`move-sport:*`, `rotate-sport:*`). The motion report carries
`"profile"`.

Response `202`:

```json
{
  "status": "queued",
  "id": 12,
  "command": {"kind": "move", "value": 70.0, "speed": 0.4},
  "position": 1,
  "queue_size": 1
}
```

Validation (all return `400` with an `error` message):

* both `move` and `rotate` present, or neither
* non-numeric, non-finite, or non-positive values
* `move` above `MAX_MOVE_CM` (default 1000 cm)
* `rotate` above `MAX_ROTATE_DEG` (default 3600 deg)
* `speed` not within (0, 1]

A `503` is returned when the queue is full (`MAX_QUEUE_SIZE`, default 100).
A `409` is returned when a stall/obstacle error is active — see
[`POST /rnk/errors/reset`](#post-rnkerrorsreset).

### `GET /rnk/schedule`

```bash
curl http://<pi-ip>:5000/rnk/schedule
```

```json
{
  "busy": true,
  "queue_size": 2,
  "queue": [
    {"kind": "move", "value": 70.0, "speed": 0.4, "added_at": 1756680000.123, "state": "running"},
    {"kind": "rotate", "value": 35.0, "speed": 0.4, "added_at": 1756680001.456, "state": "queued"}
  ],
  "error": null,
  "last_motion": {
    "id": 11, "kind": "move", "value": 50.0, "speed": 0.4,
    "outcome": "completed", "error": null,
    "target_ticks": 339, "limits": {"left": 325, "right": 334},
    "ticks": {"left": 340, "right": 338},
    "left_cm": 50.1, "right_cm": 49.8, "distance_cm": 50.0,
    "heading_change_deg": 0.5,
    "duration_s": 2.2, "planned_duration_s": 1.9,
    "contact_suspected": false, "contact_reasons": [],
    "wheels": {"left": {"kicks": 1, "boosts": 0, "mid_motion_stalls": 0, "cutoff_tps": 64, "stalled_short": false}, "right": {"...": "..."}},
    "finished_at": 1756680003.9
  },
  "pose": {"x_cm": 0.4, "y_cm": 50.0, "heading_deg": 0.5}
}
```

`error` is `null` when healthy, or `{"message": ..., "at": <unix ts>}` when
a stall/obstacle was detected (see below). `last_motion` is the report of
the last command that ran (`outcome`: `completed`, `stopped`, `error` or
`failed`; match it to a command by the `id` returned when it was queued);
`null` before the first command. `pose` is the dead-reckoned position since
start or the last `POST /rnk/pose/reset`.

### `POST /rnk/stop`

```bash
curl -X POST http://<pi-ip>:5000/rnk/stop
```

Stops the currently running command within ~50 ms and discards all pending
commands. Response: `{"status": "stopped", "cleared": 2}`. The worker
keeps running, so commands enqueued afterward execute normally.

### `POST /rnk/errors/reset`

```bash
curl -X POST http://<pi-ip>:5000/rnk/errors/reset
```

Clears a recorded stall/obstacle error (see [How it
works](#how-it-works)), re-enabling `POST /rnk/schedule`. Response:
`{"status": "ok"}`.

## Camera control

The Pi acts as a **control proxy** for a separate ONVIF/RTSP IP camera: it
is not wired to the Pi at all, just reachable on the same network. The
service talks **ONVIF** (SOAP over HTTP) to the camera for pan/tilt/zoom
control, and shells out to **ffmpeg** to grab single JPEG frames from its
**RTSP** video stream.

### Configuration (`.env`)

The camera's IP address and credentials are read from a `.env` file at the
repo root (never committed — see `.gitignore`). Copy the template and edit
it:

```bash
cp .env.example .env
```

| Variable                 | Default     | Description                                      |
|---------------------------|-------------|---------------------------------------------------|
| `CAMERA_IP`               | *(required)*| Camera's IP address. If unset, all `/rnk/camera/*` endpoints return `503`. |
| `CAMERA_ONVIF_PORT`       | `80`        | ONVIF (SOAP/HTTP) port                             |
| `CAMERA_USERNAME`         | *(empty)*   | ONVIF/RTSP username                                |
| `CAMERA_PASSWORD`         | *(empty)*   | ONVIF/RTSP password                                |
| `CAMERA_ONVIF_TIMEOUT_S`  | `5`         | Timeout for ONVIF SOAP calls                       |
| `CAMERA_ONVIF_WSDL_DIR`   | *(auto-detected)* | Path to onvif-zeep's WSDL folder; only needed if auto-detection fails (see Troubleshooting) |
| `CAMERA_RTSP_URL`         | *(built from the vars below)* | Full RTSP URL override, e.g. `rtsp://user:pass@ip:554/stream1` |
| `CAMERA_RTSP_PORT`        | `554`       | RTSP port (used only if `CAMERA_RTSP_URL` is unset)|
| `CAMERA_RTSP_PATH`        | `stream1`   | RTSP path (used only if `CAMERA_RTSP_URL` is unset)|

After editing `.env`: `./scripts/rnk-rpi restart`.

### Pan/tilt/zoom coordinates

Pan/tilt/zoom use ONVIF's normalized **generic PTZ space**, since every
ONVIF PTZ camera supports it (camera-specific degree/mm spaces often
aren't exposed):

* **pan**, **tilt**: `-1.0` to `1.0` (one extreme to the other; `0.0` is center)
* **zoom**: `0.0` (wide) to `1.0` (tele)

Whether **absolute** moves are supported depends on the camera; if not,
use **relative** moves instead (deltas in the same `-1.0..1.0` range).
Check `GET /rnk/camera/status` → `capabilities` to see what your camera
supports. A `501` is returned if you call an unsupported operation.

### `POST /rnk/camera/ptz/absolute`

```bash
curl -X POST http://<pi-ip>:5000/rnk/camera/ptz/absolute \
  -H 'Content-Type: application/json' \
  -d '{"pan": 0.5, "tilt": -0.2, "zoom": 0.3}'
```

`zoom` is optional. Response `200`: `{"status": "ok", "pan": 0.5, "tilt": -0.2, "zoom": 0.3}`.

### `POST /rnk/camera/ptz/relative`

Same body shape, but values are **deltas** from the current position:

```bash
curl -X POST http://<pi-ip>:5000/rnk/camera/ptz/relative \
  -H 'Content-Type: application/json' \
  -d '{"pan": -0.1, "tilt": 0.1}'
```

### `POST /rnk/camera/ptz/stop`

```bash
curl -X POST http://<pi-ip>:5000/rnk/camera/ptz/stop
```

Stops any in-progress pan/tilt/zoom movement.

### `POST /rnk/camera/home`

```bash
curl -X POST http://<pi-ip>:5000/rnk/camera/home
```

Points the camera straight ahead along the platform (body pan 0, tilt 0):
an absolute move to the pan-zero correction (below). With the correction
set to 0 it uses the ONVIF `GotoHomePosition` preset if the camera has one,
otherwise an absolute move to pan=0/tilt=0. Returns `501` if neither is
supported.

#### Pan zero (camera mount correction)

Pan in this API is **body-relative**: pan 0 looks straight along the
platform's axis. The camera mount on this platform is turned ~9.6° to the
right (at the camera's own pan 0 the centred, forward-pointing arrow on
the platform edge appears at x ≈ 250 of 640 instead of 320), so the
service adds `PAN_ZERO = 0.053` (camera units, positive = left; 1.0 =
180°) to absolute moves, subtracts it from `status`, and `home` goes to
it. Relative moves are unaffected. Set `CAMERA_PAN_ZERO` in `.env` after
re-mounting the camera (0 disables the correction). To measure it: tilt
down until the arrow is visible at body pan 0 and adjust until it sits on
the image's centre column.

### `GET /rnk/camera/status`

```bash
curl http://<pi-ip>:5000/rnk/camera/status
```

```json
{
  "pan": 0.5,
  "tilt": -0.2,
  "zoom": 0.3,
  "moving": false,
  "capabilities": {"absolute": true, "relative": true, "home": true}
}
```

### `GET /rnk/camera/snapshot`

Captures a single JPEG frame from the RTSP stream.

```bash
# Full resolution
curl http://<pi-ip>:5000/rnk/camera/snapshot -o frame.jpg

# Scaled down to 640x480
curl 'http://<pi-ip>:5000/rnk/camera/snapshot?scaled=true' -o frame.jpg
```

Returns `200` with `Content-Type: image/jpeg` on success, or `502` (JSON
error body) if ffmpeg couldn't pull a frame (camera offline, wrong
credentials, stream timeout, etc).

Add `overlay=true` to get the frame with the distance overlay drawn on it
(see below), for the camera's position at capture time. The response then
carries `X-Overlay: drawn` (or `unavailable`: position unknown or Pillow
missing; the plain frame is served) and `X-Camera-Pan`/`X-Camera-Tilt`.

```bash
curl 'http://<pi-ip>:5000/rnk/camera/snapshot?scaled=true&overlay=true' -o frame.jpg
```

### Distance overlay and `GET /rnk/camera/overlay`

Marks that help people and vision models judge distance and direction in a
frame (`app/camera/overlay.py`):

* **floor lines** at 25 / 50 / 100 / 200 cm in front of the platform's
  front edge (only while the camera looks within 60° of straight ahead);
* a **rotate scale** along the top: a label is the `rotate` value (degrees,
  clockwise positive) that turns the platform to face that column;
* a cyan **straight-ahead line** (the body axis), and a caption such as
  "looking 45 deg left, 6 deg up".

The geometry comes from one lens model (equidistant, 418 px/rad at
640x480; camera 18.8 cm above the floor, 7.5 cm behind the front edge,
level at tilt -0.507; `OVERLAY_*` in `app/camera/constants.py`, fitted to
field measurements with rnk-agent's `tools/fit_camera_model.py`). Distances
are good to a few cm within 1 m; beyond 2 m they are rough (a few pixels
of error is tens of cm at this camera height).

`GET /rnk/camera/overlay` returns the marks as JSON for the camera's
current position, or for `?pan=..&tilt=..` (e.g. a target it is moving
to). Positions are fractions of the frame (0..1), so they fit any
resolution; the web control panel draws them as SVG over its live video:

```json
{"pan": 0.0, "tilt": -0.5, "yaw_deg": 0.0, "pitch_deg": 0.4,
 "caption": "looking ahead, level", "ahead_x": 0.5, "scale_y": 0.05,
 "floor_lines": [{"distance_cm": 50, "y": 0.68, "label": "50 cm"}, ...],
 "scale": [{"x": 0.5, "deg": 0, "major": true, "label": "0"}, ...]}
```

All `/rnk/camera/*` endpoints return `503` if no camera is configured
(`CAMERA_IP` unset in `.env`).

## Audio playback

### `POST /rnk/audio/play`

Upload an audio file and play it immediately on the Pi's default ALSA
audio output. The file is decoded by `ffmpeg` (so wav/mp3/ogg/... all
work) and piped straight into `aplay`.

```bash
curl -X POST http://<pi-ip>:5000/rnk/audio/play -F 'audio=@sound.mp3'
```

Response `200` once playback has started (it does not wait for playback
to finish):

```json
{"status": "playing", "bytes": 123456}
```

Validation/errors:

* `400` — no `audio` file field, or the uploaded file is empty
* `413` — file exceeds `MAX_AUDIO_BYTES` (default 20 MB)
* `502` — `ffmpeg`/`aplay` isn't installed on the Pi

### `GET /rnk/audio/output`

Reports PipeWire's default sink, i.e. where `/rnk/audio/play` will sound:

```json
{"name": "Mini BT speaker", "node": "bluez_output.30_21_A9_11_9C_E9.1",
 "bluetooth": true, "profile": "a2dp-sink", "codec": "sbc",
 "address": "30:21:A9:11:9C:E9"}
```

`bluetooth: false` means playback fell back to the built-in output. `503`
when PipeWire/WirePlumber (`wpctl`) isn't available.

### Bluetooth speaker

Playback goes through PipeWire: `aplay` uses ALSA's default device, which
`pipewire-alsa` turns into PipeWire's default sink. A connected Bluetooth
speaker becomes that sink automatically; when it disconnects, audio falls
back to the built-in output. `scripts/setup.sh` installs `pipewire-alsa`,
enables lingering for the user (so PipeWire runs without a login, and the
service can reach it: the player fills in `XDG_RUNTIME_DIR`), and installs
`scripts/wireplumber-rnk.conf` (never switches to the low-quality headset
profile). The speaker's audio link opens only when a sound starts and needs
a few hundred ms, and small speakers mute their amplifier on digital
silence, so the player puts `LEAD_IN_S` (0.8 s) of very quiet pink noise
(`LEAD_IN_NOISE_AMPLITUDE`, about -46 dBFS) before every sound; without it
the first syllable is lost.

Pair a speaker once (put it in pairing mode first):

```bash
bluetoothctl --timeout 20 scan on
bluetoothctl pair <MAC> && bluetoothctl trust <MAC> && bluetoothctl connect <MAC>
```

Trusted speakers reconnect by themselves when switched on. A speaker can
also drop the link while it stays on (the SC-NA30 did, with "Failure in
Bluetooth audio transport", and nothing reconnected it: speech then went
silently to the built-in output). So the service runs a keeper
(`app/audio/bt_keeper.py`): every 15 s, if the default output isn't a
Bluetooth speaker, it connects the paired, trusted audio sinks, the last
connected one first. New outputs start at full volume
(`device.routes.default-sink-volume`; WirePlumber's default of 0.4 is about
-24 dB); WirePlumber remembers each device's volume afterwards. The Pi
offers the speaker A2DP only: with the Hands-Free roles the old speaker
tried Hands-Free, failed and dropped the link.

Notes from bring-up:

* The adapter may start soft-blocked: `rfkill unblock bluetooth`.
* Use a Bluetooth 4.x/5.x dongle. A "CSR 4.0" clone that really was
  Bluetooth 2.0 stuttered heavily and logged `link tx timeout`; a
  Bluetooth 5.1 (Barrot) dongle plays cleanly.
* Keep the Pi's Wi-Fi on 5 GHz: 2.4 GHz Wi-Fi next to the dongle competes
  with Bluetooth for airtime.
* Use A2DP (output only). The headset profile (speaker microphone) carried
  no audio on the old dongle and is 8-16 kHz mono anyway; the camera's
  microphone is the platform's input.

## Audio capture (continuous mic stream)

The Pi has no microphone of its own yet, so audio is captured by
extracting the audio track from the ONVIF camera's RTSP stream via
`ffmpeg` (see `app/audio/source.py`). This is **not** an HTTP endpoint —
it's a plain TCP server (default port `5001`, see
`app/audio/capture_constants.py`) that continuously streams raw PCM audio
(16 kHz mono 16-bit signed little-endian) to whichever client connects —
in practice, rnk-agent's speech pipeline (see its README).

At startup, the service probes the camera's RTSP stream for an audio
track (`ffprobe`). If the camera has no audio track or is unreachable
(it usually finishes booting after the Pi), port 5001 stays closed and
the probe is retried every `PROBE_RETRY_S` (10 s), with a warning logged
about once a minute; the rest of the service (motor control, camera
PTZ/snapshot, audio playback) is unaffected. If the camera isn't
configured at all, audio streaming stays off.

Once streaming, a watchdog kills ffmpeg when no audio arrives for
`STALL_TIMEOUT_S` (5 s): the camera has been seen to keep the RTSP
session open but stop sending. That closes the client's connection, and
its reconnect starts a fresh capture.

The capture side is deliberately decoupled from the streaming server
(`AudioStreamServer` only depends on the `AudioSource` interface in
`app/audio/source.py`), so a different source (e.g. a real USB
microphone, once one is wired up) can be swapped in later without
touching the streaming code.

### Troubleshooting

* `RuntimeError: Failed to add edge detection` (raised from
  `MotorDriver.setup()`, wheel encoders) — recent Raspberry Pi OS kernels
  (Bookworm and later) dropped the legacy sysfs GPIO interface that
  `RPi.GPIO`'s `add_event_detect()` relies on; plain GPIO output (motor
  direction/PWM pins) keeps working, only edge detection breaks, which is
  why this only surfaced once encoder support was added. Fixed by
  switching to `rpi-lgpio` (see `requirements.txt`), a drop-in replacement
  for `RPi.GPIO` built on the modern `/dev/gpiochip` interface. If you're
  updating an existing checkout, re-run `./scripts/setup.sh` (it now
  uninstalls `RPi.GPIO` before installing `rpi-lgpio`, since the two
  can't coexist in the same venv) rather than just `pip install -r
  requirements.txt`.

A `502 camera communication failed` means the request reached the service
but the ONVIF/RTSP call to the camera itself failed. The API only returns
a generic message (to avoid leaking the camera URL/credentials in an HTTP
response), but the full exception is logged — check it on the Pi:

```bash
./scripts/rnk-rpi logs-once   # last 50 lines
./scripts/rnk-rpi logs        # live tail
```

To check ONVIF login/reachability directly, independent of the Flask app
(run on the Pi, inside its venv):

```bash
.venv/bin/python -c "
from onvif import ONVIFCamera
cam = ONVIFCamera('<camera-ip>', <onvif-port>, '<username>', '<password>')
print(cam.devicemgmt.GetDeviceInformation())
"
```

* `onvif.exceptions.ONVIFError: ... No such file: .../wsdl/devicemgmt.wsdl`
  → onvif-zeep's install script computes where to copy its `wsdl/` folder
  itself (via `distutils`/`sysconfig`) instead of shipping it as normal
  package data, and that computation is unreliable — notably, on
  Debian-based distros (Raspberry Pi OS included) it can report the wrong
  Python version (e.g. copying to a `python3.4` directory inside a venv
  that's actually running `python3.13`). The app auto-detects this at
  startup by searching every `lib/python*/site-packages/wsdl` under the
  venv, so this should now resolve itself. If it still doesn't, locate the
  files and point the app at them manually:
  ```bash
  find .venv -iname devicemgmt.wsdl
  ```
  then set `CAMERA_ONVIF_WSDL_DIR` in `.env` to the directory that file is
  in (not the file itself), and `./scripts/rnk-rpi restart`. To test
  manually, pass it as the 5th argument: `ONVIFCamera(ip, port, user,
  password, '<that-directory>')`.
* `Fault: Sender not Authorized` / similar → wrong username or password.
* Connection refused/timeout → wrong IP or ONVIF port (many cameras use
  `8080`, `2020`, or `8899`, not `80` — check the camera's own web UI/ONVIF
  settings), or a firewall blocking it.
* Auth failing with credentials you've verified are correct → check for
  **clock skew**: ONVIF's WS-Security scheme timestamps every request and
  cameras commonly reject requests if the Pi's and camera's clocks differ
  by more than a few minutes (`timedatectl` on the Pi; make sure NTP is
  enabled).

To check the RTSP stream/credentials separately (snapshot uses a
different code path than PTZ):

```bash
ffmpeg -loglevel error -rtsp_transport tcp \
  -i 'rtsp://<username>:<password>@<camera-ip>:554/<path>' \
  -frames:v 1 -f image2 -vcodec mjpeg test.jpg
```

If that produces a valid `test.jpg`, the RTSP side is fine even if ONVIF
PTZ isn't (and vice versa) — they're independent connections/credentials
on many cameras.

## Calibration

The constants in [`app/motor/constants.py`](app/motor/constants.py) ship
with **placeholder values**. Before trusting the robot, calibrate:

1. **`WHEEL_DIAMETER_CM`** — measure the wheel diameter (or measure the
   circumference with a tape and divide by π).
2. **`WHEEL_SEPARATION_CM`** — measure center-to-center distance between
   the two driven wheel axles.
3. **`ENCODER_TICKS_PER_MOTOR_REV`** and **`GEAR_RATIO`** — from your
   motor/encoder datasheet. Distance and angle are computed directly
   from encoder ticks, so these two numbers (plus the wheel dimensions
   above) fully determine accuracy — there's no timing to calibrate.
4. **`MIN_DUTY`** — with the platform on the floor, find the lowest duty
   at which a wheel that's already turning keeps turning. Feedforward
   never goes below it while moving.
5. **`FF_FULL_DUTY_TPS`** — the feedforward's motor model: wheel encoder
   ticks per second at 100% duty, on the floor. During the cruise phase
   the controller logs `plan=... (N ticks/s) left=… right=… duty left=D
   right=D`. When the wheels are close to the plan, compare D with the
   feedforward `MIN_DUTY + (1 - MIN_DUTY) * N / FF_FULL_DUTY_TPS`: if the
   real duty is lower (wheels run ahead of the plan, then overshoot at the
   end), raise `FF_FULL_DUTY_TPS`; if it's higher, lower it. The PI loop
   covers the rest, so this only needs to be roughly right.
6. **`MAX_WHEEL_SPEED_TPS`** / **`DEFAULT_SPEED`** — the speed scale
   ("speed" 1.0 = `MAX_WHEEL_SPEED_TPS` ticks/s) and the default fraction
   of it, `0.4`; override per request via `"speed"`, (0, 1]. Rotations
   are capped at `ROTATE_MAX_SPEED` for precision.
   `ACCEL_TPS2` sets how gently commands start (lower it if the wheels
   slip at the start). `DECEL_TPS2` sets how gently they stop, and must
   stay below what the platform can brake to: if the finish log shows a
   large `(+N)` overshoot with a high "cut off at … ticks/s", the wheels
   were still fast at the target - lower `DECEL_TPS2`.
7. **Verify**: command a 100 cm move, measure the actual distance, and
   adjust `WHEEL_DIAMETER_CM` (or `GEAR_RATIO`, if the datasheet value is
   imprecise) until the error is within ~10%. Do the same for a 360°
   rotation using `WHEEL_SEPARATION_CM` (the effective value for pivots is
   often a bit larger than the measured one, due to tire scrub and caster
   drag). The `(+N)` overshoot in the finish log should be a few ticks;
   larger values mean the wheels coast a lot — lower `ACCEL_TPS2` or
   `MIN_PROFILE_TPS`.
8. **`POSITION_KP`** / **`POSITION_KI`** — PI gains. If a wheel's duty in
   the logs oscillates or the motion is jerky, lower `POSITION_KP`; if a
   loaded wheel keeps falling behind the plan, raise `POSITION_KI`.
9. **Stall handling** — `KICK_AFTER_S` / `START_KICK_DUTY` (breaking
   static friction), `WHEEL_STALL_BOOST_S` / `STALL_BOOST_DUTY`,
   `WHEEL_STALL_ABORT_S` (how long a wheel may get no ticks before the
   command is aborted), `DIVERGENCE_ABORT_TICKS` /
   `DIVERGENCE_TIMEOUT_S`. If a stall error appears where the wheel
   actually turns, check the encoder wiring/noise first; don't raise
   `ENCODER_BOUNCE_MS` (see the comment in `constants.py`).

After editing constants: `./scripts/rnk-rpi restart`.

## Project layout

```
├── main.py                  # entry point: starts scheduler, runs Flask
├── app/
│   ├── __init__.py          # create_app() factory
│   ├── config.py            # HOST / PORT
│   ├── api/schedule.py      # the /rnk endpoints
│   ├── scheduler.py         # queue + single worker thread + stop
│   └── motor/
│       ├── constants.py     # ← all hardware parameters (calibrate here)
│       ├── control.py       # closed-loop controller (profile, PI, sync, stall)
│       ├── driver.py        # L298N GPIO control (PWM on direction pins + encoders)
│       └── kinematics.py    # cm/deg → encoder tick conversions
├── scripts/
│   ├── setup.sh             # one-shot Pi setup (deps, venv, systemd, sudoers)
│   ├── rnk-rpi              # passwordless start/stop/restart/status/logs wrapper
│   ├── rnk-rpi.service      # systemd unit template
│   └── rnk-rpi.sudoers      # sudoers drop-in template (passwordless systemctl)
├── tests/                   # pytest suite (runs without hardware)
└── requirements.txt
```

## Running the tests (any machine, no Pi required)

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt pytest
.venv/bin/pytest
```

The tests use a fake motor driver, so no GPIO hardware is needed.

## Troubleshooting

* **`ImportError: RPi.GPIO` on the Pi** — make sure you run inside the
  project's `.venv` (setup.sh does this for the service).
* **`PermissionError` / `OSError` on `/dev/gpiomem`** — your user must be
  in the `gpio` group: `sudo usermod -aG gpio $USER`, then **log out and
  back in**. (The systemd service already runs with `SupplementaryGroups=gpio`.)
* **Motors don't move but no error** — check the battery is connected and
  the shared ground; check `GPIO_PINS` matches your board; verify with
  `journalctl -u rnk-rpi -f` that commands are being executed.
* **Motors spin the wrong way** — swap the two motor leads on the L298N
  output, or swap `in1`/`in2` (and `in3`/`in4`) in `GPIO_PINS`.
* **Command fails with "wheel stalled" right away** — the encoder isn't
  wired or isn't producing pulses; check the encoder signal wiring and
  `GPIO_PINS["..."]["encoder"]`, and confirm ticks accumulate with a
  logic probe or `journalctl -u rnk-rpi -f`.
* **Robot drifts sideways on `move`** — the controller keeps both wheels'
  tick counts in step, so drift with matched counts means the wheels
  differ physically (diameter, tire pressure/wear) or one is slipping.
  Check the logged per-wheel ticks at the end of a move first.
* **`RPi.GPIO` deprecation warnings** — RPi.GPIO is in maintenance mode
  but fully functional on current Raspberry Pi OS. If you prefer, the
  driver can be ported to `lgpio` (a drop-in replacement with the same
  pin semantics); the rest of the code is unaffected.
* **Port already in use** — change `PORT` in `app/config.py`, then
  `./scripts/rnk-rpi restart`.

## Security note

The API has **no authentication** — anyone on your network can command
the robot. Keep the Pi on a trusted network, or put it behind a reverse
proxy / firewall if it must be reachable beyond your LAN.
