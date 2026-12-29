"""Closed-loop wheel controller for a single move/rotate command.

Pure logic, no I/O or threads: the scheduler feeds it the time and encoder
tick counts every control period, and applies the per-wheel duties it
returns. That keeps it deterministic and testable with simulated time.

How it works:
  * A virtual *planned position* (ticks) follows a trapezoidal speed
    profile toward the target: accelerate at ACCEL_TPS2, cruise at
    ``speed * MAX_WHEEL_SPEED_TPS``, decelerate so it reaches the target at
    (almost) zero speed.
  * Synchronization: the plan may never run more than MAX_LEAD_TICKS ahead
    of the slower wheel. When a wheel is held back, the plan pauses and the
    other wheel catches up with it and waits, instead of pivoting the
    platform around the stuck wheel.
  * Each wheel's duty = feedforward (from the planned speed, starting at
    MIN_DUTY to skip the motor dead band) + PI on its position error
    (planned - actual ticks), with integral clamping (anti-windup). Duty
    is never negative: single-channel encoders can't observe direction,
    so wheels are only ever driven in the commanded direction.
  * Stall handling per wheel: a wheel that should be moving but produces
    no ticks gets a kick (START_KICK_DUTY), then a boost
    (STALL_BOOST_DUTY), and is reported as stalled after
    WHEEL_STALL_ABORT_S.
  * Sanity checks: sustained divergence beyond DIVERGENCE_ABORT_TICKS (a
    wheel turning without being driven) and a global no-progress backstop.
"""

import math
from dataclasses import dataclass, field
from typing import Dict, NamedTuple, Optional

from . import constants

SIDES = ("left", "right")


class StepResult(NamedTuple):
    duties: Dict[str, float]
    done: bool = False
    error: Optional[str] = None


@dataclass
class _Wheel:
    last_ticks: int
    last_tick_time: float
    integral: float = 0.0
    wanting_since: Optional[float] = None
    done: bool = False
    duty: float = 0.0
    peak_duty: float = 0.0
    duty_sum: float = 0.0
    duty_samples: int = 0
    notes: list = field(default_factory=list)


class MotionController:
    """Per-command closed-loop controller. Create one per command."""

    def __init__(self, target_ticks: int, speed: float, now: float):
        self.target = int(target_ticks)
        self.cruise_tps = max(
            constants.MIN_PROFILE_TPS, speed * constants.MAX_WHEEL_SPEED_TPS
        )
        self.plan_pos = 0.0
        self.plan_vel = 0.0
        self.started_at = now
        self._last_time = now
        self._progress = 0
        self._progress_time = now
        self._diverged_since: Optional[float] = None
        self.wheels = {side: _Wheel(last_ticks=0, last_tick_time=now) for side in SIDES}

    # ------------------------------------------------------------------

    def step(self, now: float, ticks: Dict[str, int]) -> StepResult:
        dt = max(0.0, now - self._last_time)
        self._last_time = now

        for side in SIDES:
            w = self.wheels[side]
            t = ticks[side]
            if t != w.last_ticks:
                w.last_ticks = t
                w.last_tick_time = now
            if not w.done and t >= self.target:
                w.done = True

        if all(w.done for w in self.wheels.values()):
            return self._result(done=True)

        slowest = min(ticks.values())
        left, right = ticks["left"], ticks["right"]

        # --- global no-progress backstop ---
        if slowest > self._progress:
            self._progress, self._progress_time = slowest, now
        elif now - self._progress_time > constants.STALL_TIMEOUT_S:
            return self._result(
                error=(
                    f"no encoder progress for {constants.STALL_TIMEOUT_S}s "
                    f"(left={left}, right={right}, target={self.target}); "
                    f"possible stall or obstacle"
                )
            )

        # --- divergence: a wheel turning without being driven ---
        diff = left - right
        if abs(diff) > constants.DIVERGENCE_ABORT_TICKS:
            if self._diverged_since is None:
                self._diverged_since = now
            elif now - self._diverged_since > constants.DIVERGENCE_TIMEOUT_S:
                return self._result(
                    error=(
                        f"wheel encoders diverged by {diff:+d} ticks "
                        f"(left={left}, right={right}) for over "
                        f"{constants.DIVERGENCE_TIMEOUT_S}s; a wheel is turning "
                        f"without being driven (pushed, slipping or encoder noise)"
                    )
                )
        else:
            self._diverged_since = None

        self._advance_plan(dt, slowest)
        return self._compute_duties(now, dt, ticks)

    # ------------------------------------------------------------------

    def _advance_plan(self, dt: float, slowest: int) -> None:
        remaining = self.target - self.plan_pos
        if remaining <= 0:
            self.plan_vel = 0.0
            return
        accel = constants.ACCEL_TPS2
        v_stop = math.sqrt(2.0 * accel * remaining)
        v = min(self.plan_vel + accel * dt, self.cruise_tps, v_stop)
        v = max(v, min(constants.MIN_PROFILE_TPS, self.cruise_tps))
        new_pos = min(self.plan_pos + v * dt, float(self.target))

        # Synchronization: never let the plan run away from the slower wheel.
        cap = slowest + constants.MAX_LEAD_TICKS
        if new_pos > cap:
            new_pos = max(self.plan_pos, float(cap))
            v = (new_pos - self.plan_pos) / dt if dt > 0 else 0.0

        self.plan_pos = new_pos
        self.plan_vel = v

    def _compute_duties(self, now: float, dt: float, ticks: Dict[str, int]) -> StepResult:
        # Plan already at the target but a wheel hasn't arrived: keep it
        # creeping at the final-approach speed instead of dropping to zero
        # feedforward (which would leave it stuck a tick or two short).
        if self.plan_pos >= self.target:
            v_ff = min(constants.MIN_PROFILE_TPS, self.cruise_tps)
        else:
            v_ff = self.plan_vel
        if v_ff > 0:
            frac = min(1.0, v_ff / constants.MAX_WHEEL_SPEED_TPS)
            ff = constants.MIN_DUTY + (1.0 - constants.MIN_DUTY) * frac
        else:
            ff = 0.0

        ki = constants.POSITION_KI
        integral_cap = constants.INTEGRAL_LIMIT / ki if ki > 0 else 0.0
        stalled = []

        for side in SIDES:
            w = self.wheels[side]
            t = ticks[side]
            if w.done:
                w.duty, w.integral, w.wanting_since = 0.0, 0.0, None
                continue

            err = self.plan_pos - t
            duty = ff + constants.POSITION_KP * err + ki * w.integral

            # Anti-windup: don't integrate further into saturation.
            if not ((duty >= 1.0 and err > 0) or (duty <= 0.0 and err < 0)):
                w.integral = max(-integral_cap, min(integral_cap, w.integral + err * dt))
            duty = max(0.0, min(1.0, duty))

            if err >= 1.0:  # behind plan: this wheel should be turning
                if w.wanting_since is None:
                    w.wanting_since = now
                still_for = now - max(w.last_tick_time, w.wanting_since)
                if still_for >= constants.WHEEL_STALL_ABORT_S:
                    if self.target - t <= constants.COMPLETION_TOLERANCE_TICKS:
                        w.done = True
                        w.notes.append(f"stalled {self.target - t} tick(s) short; accepted")
                        w.duty = 0.0
                        continue
                    stalled.append(side)
                elif still_for >= constants.WHEEL_STALL_BOOST_S:
                    duty = max(duty, constants.STALL_BOOST_DUTY)
                elif still_for >= constants.KICK_AFTER_S:
                    duty = max(duty, constants.START_KICK_DUTY)
            else:
                w.wanting_since = None

            w.duty = duty
            w.peak_duty = max(w.peak_duty, duty)
            w.duty_sum += duty
            w.duty_samples += 1

        if stalled:
            return self._result(
                error=(
                    f"{' and '.join(stalled)} wheel stalled: no encoder ticks for "
                    f"{constants.WHEEL_STALL_ABORT_S}s despite up to "
                    f"{constants.STALL_BOOST_DUTY:.0%} duty "
                    f"(left={ticks['left']}, right={ticks['right']}, target={self.target})"
                )
            )

        if all(w.done for w in self.wheels.values()):
            return self._result(done=True)
        return self._result()

    def _result(self, done: bool = False, error: Optional[str] = None) -> StepResult:
        if done or error:
            duties = {side: 0.0 for side in SIDES}
        else:
            duties = {side: self.wheels[side].duty for side in SIDES}
        return StepResult(duties=duties, done=done, error=error)

    # ------------------------------------------------------------------

    def summary(self) -> str:
        """One-line per-wheel duty statistics, for calibration logs."""
        parts = []
        for side in SIDES:
            w = self.wheels[side]
            mean = w.duty_sum / w.duty_samples if w.duty_samples else 0.0
            note = f" [{'; '.join(w.notes)}]" if w.notes else ""
            parts.append(f"{side}: mean duty {mean:.2f}, peak {w.peak_duty:.2f}{note}")
        return ", ".join(parts)
