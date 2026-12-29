"""L298N motor driver: GPIO control of the two wheel H-bridge channels.

Each motor is wired directly to two direction pins on the L298N (IN1/IN2
for the left motor, IN3/IN4 for the right motor). ENA/ENB are not driven
by the Pi: speed is controlled by applying PWM directly to whichever
direction pin is active for the current motion (forward or backward),
instead of the enable pin. Direction is selected simply by choosing which
of the two pins receives the PWM signal, while the other stays at 0% duty
(effectively LOW):
  * forward:  IN1/IN3 = PWM(duty), IN2/IN4 = 0%
  * backward: IN1/IN3 = 0%,        IN2/IN4 = PWM(duty)
  * stopped:  both pins = 0%  (L298N brakes the motor)

Each motor also has an encoder. Only one trigger per motor is needed
since the commanded direction is already known; the driver counts rising
edges on that pin to track how far each wheel has turned.

Per-wheel tick limits (see :meth:`MotorDriver.begin_motion`) are enforced
inside the encoder callback itself: the moment a wheel reaches its limit,
its PWM is cut and it stays latched off until the next motion. This stops
each wheel within one tick of its target instead of waiting for the
scheduler's next control-loop iteration.

``RPi.GPIO`` is imported lazily inside :meth:`MotorDriver.setup` so that
this module can be imported (and the rest of the app tested) on machines
without Raspberry Pi GPIO support.
"""

import logging
import threading
from typing import Optional

from . import constants

log = logging.getLogger(__name__)

SIDES = ("left", "right")


class MotorDriver:
    """Drives the left and right wheels through an L298N module."""

    def __init__(self, pins=None, pwm_frequency: int = constants.PWM_FREQUENCY_HZ):
        self._pins = pins or constants.GPIO_PINS
        self._pwm_frequency = pwm_frequency
        self._gpio = None
        self._pwm = {}
        self._last_duty = {}
        self._setup_done = False
        # Lock order, where both are held: _pwm_lock, then _ticks_lock.
        self._pwm_lock = threading.Lock()
        self._ticks_lock = threading.Lock()
        self._ticks = {"left": 0, "right": 0}
        self._limits: dict = {"left": None, "right": None}
        self._halted = {"left": False, "right": False}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def setup(self) -> None:
        """Initialize GPIO pins, PWM channels and encoder inputs. Call once before use."""
        if self._setup_done:
            return
        import RPi.GPIO as gpio  # lazy: not available off the Pi

        self._gpio = gpio
        gpio.setmode(gpio.BCM)
        gpio.setwarnings(False)

        try:
            for side, pins in self._pins.items():
                fwd_role, rev_role = self._direction_roles(side)
                for role in (fwd_role, rev_role):
                    pin = pins[role]
                    gpio.setup(pin, gpio.OUT, initial=gpio.LOW)
                    pwm = gpio.PWM(pin, self._pwm_frequency)
                    pwm.start(0.0)
                    self._pwm[(side, role)] = pwm
                    self._last_duty[(side, role)] = 0.0

                encoder_pin = pins["encoder"]
                gpio.setup(encoder_pin, gpio.IN, pull_up_down=gpio.PUD_UP)
                # rpi-lgpio rejects bouncetime <= 0; omitting it disables
                # debounce, which is what ENCODER_BOUNCE_MS = 0 means.
                debounce = {}
                if constants.ENCODER_BOUNCE_MS > 0:
                    debounce["bouncetime"] = constants.ENCODER_BOUNCE_MS
                gpio.add_event_detect(
                    encoder_pin,
                    gpio.RISING,
                    callback=self._make_tick_callback(side),
                    **debounce,
                )
        except Exception:
            # Leaving PWM channels running / edge detection registered on a
            # partial failure would make every crash-restart re-attempt setup
            # against already-claimed GPIO state, so it could never recover.
            for pwm in self._pwm.values():
                pwm.stop()
            self._pwm.clear()
            self._last_duty.clear()
            gpio.cleanup()
            raise

        self._setup_done = True

    def cleanup(self) -> None:
        """Stop the motors and release all GPIO resources."""
        if not self._setup_done:
            return
        try:
            self.stop()
            # Detach encoder callbacks first so none fires against
            # already-stopped PWM channels.
            for pins in self._pins.values():
                self._gpio.remove_event_detect(pins["encoder"])
            with self._pwm_lock:
                self._setup_done = False
                for pwm in self._pwm.values():
                    pwm.stop()
            for side, pins in self._pins.items():
                fwd_role, rev_role = self._direction_roles(side)
                for role in (fwd_role, rev_role):
                    self._gpio.cleanup(pins[role])
                self._gpio.cleanup(pins["encoder"])
        finally:
            self._pwm.clear()
            self._last_duty.clear()
            self._setup_done = False

    # ------------------------------------------------------------------
    # Motion primitives
    # ------------------------------------------------------------------

    @staticmethod
    def _direction_roles(side: str):
        return ("in1", "in2") if side == "left" else ("in3", "in4")

    def _change_duty(self, key, duty_pct: float) -> None:
        # Skip redundant writes: the control loop re-sends duties every
        # iteration, and restarting a PWM channel with the same value
        # needlessly is just jitter.
        if self._last_duty.get(key) != duty_pct:
            self._pwm[key].ChangeDutyCycle(duty_pct)
            self._last_duty[key] = duty_pct

    def _write(self, side: str, direction: int, duty: float) -> None:
        """Apply one wheel's direction/duty. Caller holds _pwm_lock."""
        fwd_role, rev_role = self._direction_roles(side)
        if constants.INVERT_DIRECTION:
            direction = -direction
        duty_pct = max(0.0, min(1.0, duty)) * 100.0
        if direction > 0 and duty_pct > 0:
            self._change_duty((side, rev_role), 0.0)
            self._change_duty((side, fwd_role), duty_pct)
        elif direction < 0 and duty_pct > 0:
            self._change_duty((side, fwd_role), 0.0)
            self._change_duty((side, rev_role), duty_pct)
        else:
            self._change_duty((side, fwd_role), 0.0)
            self._change_duty((side, rev_role), 0.0)

    def _set(self, left, right) -> None:
        """Set both wheels. Values are (direction, duty) pairs:
        +1 forward, -1 backward, 0 stopped; duty in 0.0-1.0.

        A wheel that has reached its tick limit stays off regardless.
        """
        if not self._setup_done:
            raise RuntimeError("MotorDriver.setup() has not been called")
        with self._pwm_lock:
            if not self._setup_done:
                return
            for side, (direction, duty) in (("left", left), ("right", right)):
                with self._ticks_lock:
                    halted = self._halted[side]
                if halted:
                    direction, duty = 0, 0.0
                self._write(side, direction, duty)

    def stop(self) -> None:
        """Stop both wheels immediately (PWM off)."""
        if not self._setup_done:
            return
        self._set((0, 0.0), (0, 0.0))

    def drive(
        self,
        left_direction: int,
        left_duty: float,
        right_direction: int,
        right_duty: float,
    ) -> None:
        """Command each wheel's direction/duty independently.

        Used by the scheduler's closed-loop controller. A wheel that has
        reached its tick limit (see :meth:`begin_motion`) is kept off.
        """
        self._set((left_direction, left_duty), (right_direction, right_duty))

    # ------------------------------------------------------------------
    # Encoders
    # ------------------------------------------------------------------

    def begin_motion(
        self,
        left_direction: int,
        right_direction: int,
        target_ticks: int,
        limits: Optional[dict] = None,
    ) -> None:
        """Prepare a new motion: zero tick counters and arm per-wheel limits.

        Must be called while the motors are stopped, before driving them,
        so no tick of the previous motion leaks into the new one. Once a
        wheel accumulates ``target_ticks`` it is switched off from the
        encoder callback and stays off until the next ``begin_motion``.
        The directions are informational (single-channel encoders can't
        observe direction). ``limits`` optionally gives each wheel its own
        cut-off (coast compensation), overriding ``target_ticks``.
        """
        limits = limits or {}
        with self._ticks_lock:
            self._ticks = {"left": 0, "right": 0}
            self._limits = {side: limits.get(side, target_ticks) for side in SIDES}
            self._halted = {"left": False, "right": False}

    def end_motion(self) -> None:
        """Disarm the tick limits (ticks keep being counted)."""
        with self._ticks_lock:
            self._limits = {"left": None, "right": None}
            self._halted = {"left": False, "right": False}

    def _make_tick_callback(self, side: str):
        def _callback(_channel):
            halt = False
            with self._ticks_lock:
                self._ticks[side] += 1
                limit: Optional[int] = self._limits[side]
                if (
                    limit is not None
                    and not self._halted[side]
                    and self._ticks[side] >= limit
                ):
                    self._halted[side] = True
                    halt = True
            if halt:
                try:
                    with self._pwm_lock:
                        if self._setup_done:
                            self._write(side, 0, 0.0)
                except Exception:  # never let a callback thread die silently
                    log.exception("failed to halt %s wheel at its tick limit", side)

        return _callback

    def reset_ticks(self) -> None:
        """Zero both wheels' accumulated encoder tick counts."""
        with self._ticks_lock:
            self._ticks = {"left": 0, "right": 0}

    def get_ticks(self) -> dict:
        """Return a snapshot of accumulated encoder ticks per wheel."""
        with self._ticks_lock:
            return dict(self._ticks)
