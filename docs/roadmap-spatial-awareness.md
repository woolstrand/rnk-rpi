# Roadmap: spatial awareness and control precision

Written 2026-12-29, after the closed-loop controller work and the first
field session (`rnk-agent/field_notes/2026-12-29-exploration/`). Every
item is tied to a problem that was observed or measured; items are
ordered by value per effort within each phase.

## Status

| Item | State |
|---|---|
| 1 motion report | done: `last_motion` in `GET /rnk/schedule`; agent passes `measured`/`drift`/`warning` to the LLM |
| 2 contact detection | done (report only, no stop): mid-motion stall while driven above `MIN_DUTY`+0.05, or > 2x planned duration. Rotations: stalls ignored, > 5x planned and > 2.5 s over (turns routinely need kicks on real floors). Thresholds need field tuning |
| 3 coast compensation | done: per kind/wheel/direction EMA in `state/coast.json` |
| 4 annotated snapshots | done: `rnk_agent/vision.py` (rotate scale, straight-ahead line, floor lines 25-200 cm, caption) |
| 5 look macros / scan | done: `look_floor`, `look_ahead`, `scan` (5-view panorama) |
| 6 odometry pose | done: `pose` in `GET /rnk/schedule`, shown in the prompt; agent resets it at start |
| 7 calibration script | partial: `rnk-agent/tools/fit_camera_model.py` fits the floor model from measured rows; FOV/pan/tilt scale and axis offset still measured by hand |

## Where we stand

| Problem | Evidence | Today's mitigation |
|---|---|---|
| The LLM can't tell whether it moved | Qwen 27B repeatedly concluded "the platform does not move"; low camera, ~90° FOV: distant objects change ~10-20% per 50 cm | prompt explanation; results now say `completed` |
| Distance judgment beyond ~1 m is guesswork | floor-contact row barely changes at 2-4 m | prompt rules of thumb (size change) |
| Straight moves drift 2-4° per move | left wheel coasts +7..+22 ticks forward, right wheel backward | prompt: re-aim after each move |
| Bumps go undetected | kick/boost pushes through light objects; move reports success | prompt: check the floor before driving |
| No sense of position or heading | the agent only has the current frame plus memory notes | none |
| Slip is undetectable | encoders measure wheel rotation, not motion over the ground | none |
| Camera settling is unreliable | `moving` flag false mid-pan | agent waits for the position to reach the target |

## Phase 1 - software only (days, no purchases)

1. **Motion report from the platform** *(rnk-rpi + agent, small)*.
   Keep the last finished command's outcome and expose it in
   `GET /rnk/schedule`: commanded vs actual ticks converted to cm/deg per
   wheel, duration vs planned duration, number of kicks/boosts, and
   resulting heading change from the wheel difference. The agent passes
   it as the action result ("moved 48 cm, heading drifted +3°, took 3.1 s
   instead of 1.0 s"). This gives the LLM proprioception it can trust
   more than the picture, and it's the base for items 2, 3 and 6.

2. **Contact detection** *(rnk-rpi, small)*. A command where a wheel
   needed kicks *after* it had been moving, or that took > 2x its
   planned time, is reported as `contact_suspected` (warning, not error),
   and optionally stops the command. Limit kicks to the start of a motion
   or after a deliberate pause. Fixes the silent bin push.

3. **Per-wheel, per-direction coast compensation** *(rnk-rpi, small)*.
   Learn each wheel's typical coast past the cut-off (EMA of the
   logged overshoot, per wheel and direction, scaled by cut-off speed)
   and lower that wheel's tick limit by it. Expected: drift from
   2-4° per move to ≤ 1°, and moves within ~1 cm. Pure data we already
   log.

4. **Annotated snapshots for the LLM** *(agent, small-medium; highest
   value for a local model)*. Draw onto each frame before sending it:
   a straight-ahead line at the measured axis (x ≈ 250), ground-distance
   lines (25 / 50 / 100 cm) computed from the calibration for the current
   tilt, heading ticks every 10° along the top, and a caption with
   pan/tilt in degrees. Small models read a ruler in the image far more
   reliably than numeric rules in the prompt. The calibration from the
   field notes is enough to start; refine with a small calibration script
   (item 7).

5. **Higher-level look actions** *(agent, small)*. `look_floor` (tilt
   -0.85), `look_ahead` (-0.5), and `scan`: 5-7 snapshots across the pan
   range stitched into one labeled panorama image. One `scan` replaces a
   long series of camera moves, and gives the "look from several
   directions" behavior the counting task needed.

6. **Pose estimate from odometry** *(rnk-rpi + agent, small)*. Integrate
   the wheel ticks into x, y, heading since start (reset on demand), report
   it in status, show it in the prompt, and attach it to notebook entries
   ("green bin: about 3.5 m ahead of start, heading 25°"). Drifts without
   an IMU, but already gives the agent a coordinate frame; becomes reliable
   with item 9.

7. **Calibration script** *(tooling, small)*. Turn today's manual
   procedure (FOV from a known rotation, tilt scale, distance table
   against a target) into a repeatable script that writes the numbers
   used by item 4 and the prompt. Needed after any camera/mount change.

## Phase 2 - cheap sensors (~50-70 EUR, I2C on the Pi)

8. **Forward distance sensors**: 2-3 × VL53L1X ToF (or one VL53L5CX 8×8
   zone sensor) on the front. Real distances to obstacles up to ~2-4 m,
   independent of the camera. Uses: stop before contact (hard safety in
   the controller), "distance ahead: 43 cm (left) / 1.2 m (center)" in
   each prompt, and a ground truth for item 4. Single most effective
   answer to "the LLM can't judge distance".

9. **IMU** (BNO085 or BNO055, gives fused heading directly).
   - Rotations end on gyro heading: exact even when a wheel slips or the
     caster drags.
   - Straight moves hold heading actively, removing the drift instead of
     compensating it.
   - Slip detection: encoder-implied vs measured yaw rate.
   - Bump detection from acceleration spikes; "picked up / tilted"
     detection.
   - Absolute heading makes item 6 usable for directions ("the door is
     at heading 140°").

10. **Front bumper switches** (two microswitches behind a bumper bar):
    last-resort contact signal for low obstacles the ToF beams miss
    (chair legs, cables). Trivial to wire, immediate stop in the controller.

## Phase 3 - drivetrain and camera hardware

11. **Pico (RP2040) motor controller + quadrature encoders**. Wire the
    encoders' second channel and move tick counting and the control loop
    to a Pico (PIO quadrature decoding, fixed 1 kHz loop), talking to the
    Pi over USB serial. Direction-aware ticks (backward roll, bounce),
    4× resolution, no Linux timing jitter. Also a natural home for the
    bumper/ToF hard-stop logic.

12. **Motor driver swap**: L298N → DRV8871/DRV8874 or TB6612 class
    MOSFET driver. More voltage at the motors (L298N loses 2-4 V), and
    explicit brake vs coast, which should shrink and equalize the coast
    asymmetry.

13. **Navigation camera**: either raise the PTZ camera (25-40 cm mount),
    which spreads far floor-contact points over many more image rows and
    makes floor-based distance work out to 2-3 m, or add a fixed
    wide-angle camera (e.g. Pi Camera Module 3 Wide on CSI) aimed at the
    floor ahead. A fixed camera has fixed, calibratable geometry (exact
    distance grid, no PTZ settling); the PTZ camera stays for looking
    around. Raising the mount is cheaper; the fixed camera is better.

14. **Optical flow sensor** (PMW3901 / PAA5100) under the chassis: true
    ground motion for slip detection and odometry on smooth floors.
    Lower priority once the IMU is in.

## Phase 4 - perception models (on the Mac)

15. **Object detection with bearings**: an open-vocabulary detector
    (OWLv2 / Grounding DINO) or YOLO on each frame, converted to "green
    chair at 15° right, ~1.2 m" using the camera calibration (+ ToF where
    available). Turns the image into facts a small LLM handles well.

16. **Monocular depth** (Depth Anything v2 small), scaled to metric
    using the floor plane / ToF readings: coarse depth for everything in
    view, feeding obstacle maps and item 15's distances.

17. **Landmark map**: combine pose (6 + 9) with detections (15) into a
    persistent list of landmarks with coordinates, shown to the agent as
    a short text map (and optionally a top-down sketch image). Enables
    "go back to the kitchen" and makes counting tasks reliable
    (deduplicate by position instead of by viewpoint).

## Suggested order

1. Phase 1 items 1, 2, 3 (one rnk-rpi change set), then 4 and 5.
2. Order IMU + ToF + switches now (Phase 2), they arrive while Phase 1 is
   built. Implement 9 → 8 → 10, then make 6 IMU-based.
3. Driver swap (12) when convenient; Pico (11) if timing/direction issues
   remain after the IMU.
4. Camera mount (13) after the annotated-frame work shows how much
   distance accuracy is still missing.
5. Perception models (15-17) last: they are most useful once pose and
   distance sensing are reliable.

Hardware list for phases 2-3 (indicative): BNO085 breakout, 2-3 ×
VL53L1X breakouts (or 1 × VL53L5CX), 2 × microswitches + bumper bar,
DRV8874 ×2 (or TB6612 board), Raspberry Pi Pico, optional Pi Camera
Module 3 Wide or a mast for the PTZ camera, optional PAA5100 flow sensor.
