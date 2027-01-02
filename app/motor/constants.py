"""Hardware constants for the rnk-rpi platform.

This is the single source of truth for every physical and electrical
parameter of the robot. Edit the values marked "CALIBRATE" to match your
actual hardware, then re-run the calibration steps described in the README.

The platform is a 3-wheeled chassis:
  * two driven wheels (left and right), each controlled independently by
    one H-bridge channel of an L298N motor driver module;
  * one free-rolling caster wheel, which needs no control.

GPIO pin numbers use the BCM (board) numbering scheme used by RPi.GPIO.
"""

import math

# ---------------------------------------------------------------------------
# Mechanical parameters (CALIBRATE these to your platform)
# ---------------------------------------------------------------------------

#: Diameter of one driven wheel, in centimeters.
#: Measure with a tape across the wheel (or circumference / pi).
WHEEL_DIAMETER_CM = 11.0

#: Center-to-center distance between the two driven wheels, in centimeters.
#: Measure between the wheel axles. Used for rotation calculations:
#: a full 360-degree turn makes each wheel travel one full circle of
#: radius WHEEL_SEPARATION_CM / 2.
WHEEL_SEPARATION_CM = 35.0

# ---------------------------------------------------------------------------
# Motor / drive parameters (CALIBRATE these to your motors)
# ---------------------------------------------------------------------------

#: Encoder ticks per one revolution of the *motor* shaft (before the
#: gearbox reduction). Each driven wheel has one encoder trigger, which is
#: enough since the commanded direction is already known.
ENCODER_TICKS_PER_MOTOR_REV = 11

#: Gearbox reduction ratio between the motor shaft and the wheel axle.
#: One wheel revolution corresponds to GEAR_RATIO motor revolutions.
GEAR_RATIO = 21.3

#: Default speed for commands, as a fraction (0.0 - 1.0] of
#: MAX_WHEEL_SPEED_TPS. Can be overridden per request via "speed".
DEFAULT_SPEED = 0.4

# ---------------------------------------------------------------------------
# L298N wiring (BCM GPIO pin numbers)
# ---------------------------------------------------------------------------
#
# L298N module pinout (typical "L298N dual H-bridge" board):
#
#   IN1/IN2  -> one motor channel, IN3/IN4 -> the other (PWM speed +
#   direction); which channel drives which wheel is set in GPIO_PINS
#
# Each motor now has an encoder (one trigger per motor is enough since the
# commanded direction is already known):
#
#   left encoder  -> signal input, counts ticks while the left motor spins
#   right encoder -> signal input, counts ticks while the right motor spins
#
# ENA/ENB are no longer driven by the Pi: speed is controlled by applying
# PWM directly to whichever direction pin (IN1/IN2/IN3/IN4) is active,
# instead of the enable pin.
#
# Power: motor supply (7-12 V) to the module's + terminal, and the
# module GROUND must be connected to the Raspberry Pi GROUND.
# See the wiring table in the README before connecting anything.

# NOTE: on this platform the L298N's OUT1/OUT2 (driven by GPIO 17/27) go
# to the RIGHT motor and OUT3/OUT4 (GPIO 22/23) to the LEFT motor - verified
# by driving each channel alone and counting encoder ticks. The "in1".."in4"
# keys below are the driver's per-side role names, not L298N pin labels.

GPIO_PINS = {
    "left": {
        "in1": 22,      # forward (PWM) - L298N IN3
        "in2": 23,      # backward (PWM) - L298N IN4
        "encoder": 5,   # encoder signal
    },
    "right": {
        "in3": 17,      # forward (PWM) - L298N IN1
        "in4": 27,      # backward (PWM) - L298N IN2
        "encoder": 6,   # encoder signal
    },
}

#: PWM frequency in Hz. 1000 Hz is inaudible and smooth for DC motors.
PWM_FREQUENCY_HZ = 1000

#: Flip forward/backward for both wheels. Set to True when the wiring
#: (motor leads or IN1/IN2 / IN3/IN4 pairs) makes "forward" commands drive
#: the platform backward. Fixes direction without touching the pin map.
INVERT_DIRECTION = True

# ---------------------------------------------------------------------------
# Command limits (safety rails for the public API)
# ---------------------------------------------------------------------------

#: Maximum single movement length in centimeters.
MAX_MOVE_CM = 1000.0

#: Maximum single rotation in degrees.
MAX_ROTATE_DEG = 3600.0

#: Maximum number of commands allowed in the queue at once.
MAX_QUEUE_SIZE = 100

# ---------------------------------------------------------------------------
# Closed-loop motion control (encoder-based)
# ---------------------------------------------------------------------------
#
# Each command follows a trapezoidal speed profile: a virtual "planned
# position" (in encoder ticks) accelerates, cruises and decelerates toward
# the target. Each wheel runs its own PI controller that tracks that planned
# position, on top of a feedforward duty derived from the planned speed.
# The plan may never run more than MAX_LEAD_TICKS ahead of the slower
# wheel, so when one wheel is held back (load, obstacle, stall) the plan
# pauses and the other wheel waits instead of pivoting the platform.
# See README "Calibration" for how to tune these.

#: Control loop period, in seconds. Also bounds how quickly a stop
#: request takes effect.
CONTROL_INTERVAL_S = 0.02

#: Speed scale: the cruise speed (wheel encoder ticks/s) that "speed" 1.0
#: plans for. A choice, not a motor property - see FF_FULL_DUTY_TPS.
MAX_WHEEL_SPEED_TPS = 600.0

#: Rotations cruise at no more than this fraction of MAX_WHEEL_SPEED_TPS,
#: whatever "speed" was requested: the platform's turning momentum makes
#: fast rotations overshoot, and precision matters more than speed there.
ROTATE_MAX_SPEED = 0.6

#: CALIBRATE: feedforward motor model - duty -> wheel speed is assumed
#: linear from MIN_DUTY (0 ticks/s) to 100% duty (FF_FULL_DUTY_TPS), with
#: the platform on the floor. Too optimistic a model (FF_FULL_DUTY_TPS too
#: low) makes wheels run ahead of the plan and overshoot. Initial values
#: from measurements: 40% duty ~ 330 ticks/s with the wheels in the air,
#: ~35% held ~320 ticks/s on the floor.
FF_FULL_DUTY_TPS = 1100.0

#: CALIBRATE: lowest duty at which a wheel that's already turning keeps
#: turning on the floor. Feedforward never commands less than this while
#: the plan is moving, so the motors don't sit in their dead band.
MIN_DUTY = 0.2

#: Profile acceleration, in ticks per second squared. Lower = gentler
#: starts and less wheel slip.
ACCEL_TPS2 = 800.0

#: Profile deceleration, in ticks per second squared. Must not exceed what
#: the platform can actually brake to (its momentum keeps the wheels
#: turning even at 0% duty): if the wheels run ahead of the plan while
#: slowing down, they reach the target fast and coast far past it.
#: Measured coasting suggested ~350 for the weaker wheel during rotations.
DECEL_TPS2 = 300.0

#: "sport" motion profile (POST /rnk/schedule {"profile": "sport"}): for
#: games, where speed matters more than stopping on the exact tick. Brakes
#: about 3x harder than the platform can really stop, so it coasts a few cm
#: past the target (coast compensation learns sport moves separately), and
#: turns faster than the precise rotation cap. Short lunges get roughly
#: twice as fast: a 50 cm move peaks at ~78 cm/s instead of ~57.
SPORT_ACCEL_TPS2 = 1400.0
SPORT_DECEL_TPS2 = 900.0
SPORT_ROTATE_MAX_SPEED = 0.9

#: Creep speed (ticks/s): deceleration ends at this speed right at the
#: target, so wheels are cut off slowly and coast only a few ticks; also
#: the slowest planned speed, so the final approach doesn't crawl forever.
MIN_PROFILE_TPS = 60.0

#: How far (ticks) the plan may run ahead of the slower wheel.
MAX_LEAD_TICKS = 20

#: PI gains on per-wheel position error (planned - actual ticks):
#: duty per tick, and duty per tick*second.
POSITION_KP = 0.01
POSITION_KI = 0.02

#: Bound on the integral term's contribution to duty (anti-windup).
INTEGRAL_LIMIT = 0.25

#: Arrival speed governor: near its target each wheel's speed is capped at
#: what DECEL_TPS2 can still bring down to creep speed by the target. Duty
#: is limited to the feedforward for that cap plus GOVERNOR_DUTY_MARGIN, and
#: a wheel faster than GOVERNOR_OVERSPEED x cap is braked (0% duty).
GOVERNOR_DUTY_MARGIN = 0.05
GOVERNOR_OVERSPEED = 1.15

#: Governor relief: a wheel crawling below GOVERNOR_CRAWL_FRACTION x creep
#: speed while behind the plan needs more duty than the shared feedforward
#: model assumes (one wheel/direction with more friction - seen on the right
#: wheel driving forward, which crawled the last ~25 ticks at ~30% duty for
#: over a second). While it crawls, its duty cap rises by
#: GOVERNOR_RELIEF_RATE per second; it holds while the wheel is between
#: that and creep speed, and falls back at the same rate once it reaches
#: creep speed. The overspeed brake above still applies, so it can't sprint.
GOVERNOR_CRAWL_FRACTION = 0.5
GOVERNOR_RELIEF_RATE = 0.5

#: A wheel that should be moving but hasn't produced a tick for
#: KICK_AFTER_S is treated as standing still and gets at least
#: START_KICK_DUTY, to break static friction (start, or resuming after
#: waiting for the other wheel).
KICK_AFTER_S = 0.1
START_KICK_DUTY = 0.5

#: Per-wheel stall handling: no ticks for WHEEL_STALL_BOOST_S while the
#: wheel should be moving -> raise it to STALL_BOOST_DUTY; still nothing
#: after WHEEL_STALL_ABORT_S -> abort the command with a stall error.
WHEEL_STALL_BOOST_S = 0.3
STALL_BOOST_DUTY = 0.9
WHEEL_STALL_ABORT_S = 1.0

#: A wheel within this many ticks of its target that stalls is treated
#: as having arrived instead of raising a stall error.
COMPLETION_TOLERANCE_TICKS = 2

#: Wheels may legitimately differ by about MAX_LEAD_TICKS. A difference
#: beyond DIVERGENCE_ABORT_TICKS that lasts DIVERGENCE_TIMEOUT_S means one
#: wheel is turning without being driven (pushed, rolling, encoder noise)
#: and the command is aborted.
DIVERGENCE_ABORT_TICKS = 60
DIVERGENCE_TIMEOUT_S = 0.5

#: Backstop: abort if neither wheel's progress (the slower one) advances
#: for this long, whatever the per-wheel checks above concluded.
STALL_TIMEOUT_S = 3.0

#: After each command the motors are stopped and the next command waits
#: until no encoder tick has arrived for SETTLE_QUIET_S (wheels at rest),
#: or SETTLE_MAX_S at most. Keeps coasting ticks out of the next command
#: and avoids instant direction reversals.
SETTLE_QUIET_S = 0.1
SETTLE_MAX_S = 1.0

#: How often (seconds) the control loop logs its state while running.
CONTROL_LOG_INTERVAL_S = 0.5

#: Encoder edge debounce, in milliseconds (RPi.GPIO's add_event_detect
#: bouncetime); 0 = disabled (the argument is then omitted, since
#: rpi-lgpio rejects bouncetime <= 0). Prefer 0: rpi-lgpio implements it
#: via lgpio's gpio_set_debounce_micros ("level must be stable for this
#: long"), so a 1 ms debounce drops real ticks once a wheel exceeds
#: ~500 ticks/s (high/low phases shorter than 1 ms), which looks like a
#: stall. Filter encoder noise in hardware (pull-ups, RC filter) instead.
ENCODER_BOUNCE_MS = 0


def wheel_ticks_per_revolution() -> float:
    """Encoder ticks produced by one full revolution of the wheel."""
    return ENCODER_TICKS_PER_MOTOR_REV * GEAR_RATIO


def wheel_ticks_per_cm() -> float:
    """Encoder ticks produced per centimeter of wheel travel."""
    return wheel_ticks_per_revolution() / (math.pi * WHEEL_DIAMETER_CM)


# ----------------------------------------------------------------------
# Motion reports, contact detection, coast compensation
# ----------------------------------------------------------------------

#: Contact detection. A wheel that produces no tick for CONTACT_STILL_S
#: although it was driven at no less than MIN_DUTY + CONTACT_DUTY_MARGIN
#: all that time is a "mid-motion stall": something is blocking it. Only counted after the wheel has turned
#: CONTACT_MIN_TICKS and while more than CONTACT_MIN_REMAINING_TICKS are
#: left, so normal starts and the slow final approach don't count.
CONTACT_STILL_S = 0.08
CONTACT_MIN_TICKS = 10
CONTACT_MIN_REMAINING_TICKS = 20
CONTACT_DUTY_MARGIN = 0.05

#: A completed command that took more than this multiple of its planned
#: (unloaded) duration is also reported as a suspected contact.
CONTACT_DURATION_RATIO = 2.0

#: Rotations are judged differently. Turning in place scrubs the wheels
#: sideways, so on real floors they routinely need kicks and take 2-8x
#: their (often tiny, 0.2-0.6 s) planned time; field run 2026-12-29 flagged
#: 6 of 8 normal turns with the move rules. For rotations, mid-motion
#: stalls are not a contact reason, and the duration rule needs both a
#: larger ratio and a minimum absolute overrun. A turn truly blocked by an
#: obstacle still shows up as a stall abort ("motion aborted").
CONTACT_ROTATE_USE_STALLS = False
CONTACT_ROTATE_DURATION_RATIO = 5.0
CONTACT_ROTATE_MIN_EXTRA_S = 2.5

#: Coast compensation: each wheel keeps turning a few ticks after its PWM
#: is cut, differently per wheel and direction (the source of straight-move
#: drift). The scheduler learns the typical coast per (command kind, wheel,
#: direction) as an exponential moving average and cuts that wheel this
#: many ticks early. COAST_EMA_ALPHA = weight of the newest measurement;
#: compensation is capped at COAST_MAX_TICKS and at half the target.
COAST_COMPENSATION = True
COAST_EMA_ALPHA = 0.3
COAST_MAX_TICKS = 40

#: Where learned coast values are kept across restarts ("" = memory only).
#: Relative paths are relative to the repository root.
COAST_STATE_FILE = "state/coast.json"
