"""Closed-loop wheel controller for a single move/rotate command.

Pure logic, no I/O or threads: the scheduler feeds it the time and encoder
tick counts every control period, and applies the per-wheel duties it
returns. That keeps it deterministic and testable with simulated time.

How it works:
  * A virtual *planned position* (ticks) follows a trapezoidal speed
    profile toward the target: accelerate at ACCEL_TPS2, cruise at
    ``speed * MAX_WHEEL_SPEED_TPS``, decelerate at the (gentler) DECEL_TPS2
    so it reaches the target at creep speed (MIN_PROFILE_TPS).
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
  * Per-wheel cut-off: each wheel may stop at its own limit (target minus
    its learned coast, see app/motor/coast.py); the plan still runs to the
    nominal target.
  * Contact detection: a wheel that stops mid-motion although it is being
    driven well above MIN_DUTY is counted as a mid-motion stall;
    together with the duration against the planned duration this lets the
    scheduler report a suspected contact even when the kick pushed through.
"""

import math
from dataclasses import dataclass, field
from typing import Dict, NamedTuple, Optional

from . import constants

SIDES = ("left", "right")


def _feedforward(v_tps: float) -> float:
    """Duty the motor model expects to hold ``v_tps`` (0 for standstill)."""
    if v_tps <= 0:
        return 0.0
    frac = min(1.0, v_tps / constants.FF_FULL_DUTY_TPS)
    return constants.MIN_DUTY + (1.0 - constants.MIN_DUTY) * frac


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
    speed_tps: float = 0.0
    cutoff_tps: Optional[float] = None
    peak_duty: float = 0.0
    duty_sum: float = 0.0
    duty_samples: int = 0
    notes: list = field(default_factory=list)
    kicks: int = 0
    boosts: int = 0
    mid_motion_stalls: int = 0
    min_duty_since_tick: Optional[float] = None
    in_kick: bool = False
    in_contact: bool = False
    in_boost: bool = False
    stalled_short: bool = False
    governor_relief: float = 0.0
    peak_governor_relief: float = 0.0


class MotionController:
    """Per-command closed-loop controller. Create one per command."""

    def __init__(
        self,
        target_ticks: int,
        speed: float,
        now: float,
        limits: Optional[Dict[str, int]] = None,
        accel_tps2: float = None,
        decel_tps2: float = None,
    ):
        self.target = int(target_ticks)
        self.accel_tps2 = constants.ACCEL_TPS2 if accel_tps2 is None else accel_tps2
        self.decel_tps2 = constants.DECEL_TPS2 if decel_tps2 is None else decel_tps2
        # Tick count at which each wheel is cut off (<= target).
        self.limits = {
            side: max(1, min(self.target, int((limits or {}).get(side, self.target))))
            for side in SIDES
        }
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
            if dt > 0:
                # Smoothed wheel speed; only used for logging the speed a
                # wheel had when it was cut off (what determines coasting).
                inst = (t - w.last_ticks) / dt
                w.speed_tps += 0.5 * (inst - w.speed_tps)
            if t != w.last_ticks:
                w.last_ticks = t
                w.last_tick_time = now
                w.in_kick = w.in_boost = w.in_contact = False
                w.min_duty_since_tick = None
            if not w.done and t >= self.limits[side]:
                w.done = True
                w.cutoff_tps = w.speed_tps

        if all(w.done for w in self.wheels.values()):
            return self._result(done=True)

        # Progress and synchronization follow the slower of the wheels still
        # running: a wheel cut off early at its coast-compensated limit
        # must not hold the plan back or look like a stall.
        slowest = min(ticks[side] for side in SIDES if not self.wheels[side].done)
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
        v_min = min(constants.MIN_PROFILE_TPS, self.cruise_tps)
        # Fastest speed from which DECEL_TPS2 still gets down to creep
        # speed by the target.
        v_stop = math.sqrt(v_min * v_min + 2.0 * self.decel_tps2 * remaining)
        v = min(self.plan_vel + self.accel_tps2 * dt, self.cruise_tps, v_stop)
        v = max(v, v_min)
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
        ff = _feedforward(v_ff)
        v_min = min(constants.MIN_PROFILE_TPS, self.cruise_tps)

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
            # The integral only ever pushes a wheel toward the plan: once the
            # wheel has passed the plan, accumulated "catch up" is dropped
            # instead of slowly unwinding while it drives the wheel further.
            if (err < 0 < w.integral) or (err > 0 > w.integral):
                w.integral = 0.0
            duty = ff + constants.POSITION_KP * err + ki * w.integral

            # Anti-windup: don't integrate further into saturation.
            if not ((duty >= 1.0 and err > 0) or (duty <= 0.0 and err < 0)):
                w.integral = max(-integral_cap, min(integral_cap, w.integral + err * dt))
            duty = max(0.0, min(1.0, duty))

            # Arrival speed governor, per wheel and based on the wheel's own
            # remaining distance: however far behind the plan a wheel is, it
            # must still be able to slow down to creep speed at DECEL_TPS2
            # by its target. Otherwise a lagging wheel sprints to catch up
            # and coasts far past the target after being cut off.
            limit = self.limits[side]
            v_cap = math.sqrt(v_min * v_min + 2.0 * self.decel_tps2 * max(0, limit - t))
            duty_cap = _feedforward(v_cap) + constants.GOVERNOR_DUTY_MARGIN
            # Hysteresis, since the speed estimate is noisy at crawl speed:
            # grow while crawling, hold in between, drain once it clearly
            # moves at creep speed or more.
            step = constants.GOVERNOR_RELIEF_RATE * dt
            if (
                err >= 1.0
                and duty > duty_cap + w.governor_relief
                and w.speed_tps < v_min * constants.GOVERNOR_CRAWL_FRACTION
            ):
                w.governor_relief = min(1.0, w.governor_relief + step)
            elif err < 1.0 or w.speed_tps >= v_min:
                w.governor_relief = max(0.0, w.governor_relief - step)
            w.peak_governor_relief = max(w.peak_governor_relief, w.governor_relief)
            duty = min(duty, duty_cap + w.governor_relief)
            if w.speed_tps > v_cap * constants.GOVERNOR_OVERSPEED:
                duty = 0.0  # brake (L298N inputs both low)
            # Lowest regular (non-kick) duty since this wheel's last tick:
            # tells "stopped although driven" from "stopped because the
            # controller let it" (waiting for the other wheel, final creep).
            if w.min_duty_since_tick is None or duty < w.min_duty_since_tick:
                w.min_duty_since_tick = duty

            # Contact: the wheel stopped although it was driven, ever since
            # its last tick, well above the duty that keeps a turning wheel
            # turning. A start, a resume after waiting for the other wheel
            # (duty was ~0) and the slow final approach don't qualify. Counted
            # even when the extra push (PI, kick, boost) then gets it going.
            if (
                not w.in_contact
                and now - w.last_tick_time >= constants.CONTACT_STILL_S
                and w.min_duty_since_tick >= constants.MIN_DUTY + constants.CONTACT_DUTY_MARGIN
                and t >= constants.CONTACT_MIN_TICKS
                and limit - t > constants.CONTACT_MIN_REMAINING_TICKS
            ):
                w.in_contact = True
                w.mid_motion_stalls += 1

            if err >= 1.0:  # behind plan: this wheel should be turning
                if w.wanting_since is None:
                    w.wanting_since = now
                still_for = now - max(w.last_tick_time, w.wanting_since)
                if still_for >= constants.WHEEL_STALL_ABORT_S:
                    if limit - t <= constants.COMPLETION_TOLERANCE_TICKS:
                        w.done = True
                        w.stalled_short = True
                        w.notes.append(f"stalled {limit - t} tick(s) short; accepted")
                        w.duty = 0.0
                        continue
                    stalled.append(side)
                elif still_for >= constants.WHEEL_STALL_BOOST_S:
                    duty = max(duty, constants.STALL_BOOST_DUTY)
                    if not w.in_boost:
                        w.in_boost = True
                        w.boosts += 1
                elif still_for >= constants.KICK_AFTER_S:
                    duty = max(duty, constants.START_KICK_DUTY)
                    if not w.in_kick:
                        w.in_kick = True
                        w.kicks += 1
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

    def wheel_stats(self) -> Dict[str, dict]:
        """Per-wheel counters for the motion report."""
        return {
            side: {
                "kicks": w.kicks,
                "boosts": w.boosts,
                "mid_motion_stalls": w.mid_motion_stalls,
                "cutoff_tps": None if w.cutoff_tps is None else round(w.cutoff_tps),
                "stalled_short": w.stalled_short,
                "governor_relief": round(w.peak_governor_relief, 2),
            }
            for side, w in self.wheels.items()
        }

    def summary(self) -> str:
        """One-line per-wheel duty statistics, for calibration logs."""
        parts = []
        for side in SIDES:
            w = self.wheels[side]
            mean = w.duty_sum / w.duty_samples if w.duty_samples else 0.0
            note = f" [{'; '.join(w.notes)}]" if w.notes else ""
            cutoff = f", cut off at {w.cutoff_tps:.0f} ticks/s" if w.cutoff_tps is not None else ""
            parts.append(f"{side}: mean duty {mean:.2f}, peak {w.peak_duty:.2f}{cutoff}{note}")
        return ", ".join(parts)


def planned_duration_s(target_ticks: int, speed: float, accel_tps2: float = None,
                       decel_tps2: float = None) -> float:
    """How long the speed profile alone takes to reach ``target_ticks``:
    the duration of an unloaded, perfectly tracking move. Used to flag
    commands that took far longer (something was in the way)."""
    accel = constants.ACCEL_TPS2 if accel_tps2 is None else accel_tps2
    decel = constants.DECEL_TPS2 if decel_tps2 is None else decel_tps2
    cruise = max(constants.MIN_PROFILE_TPS, speed * constants.MAX_WHEEL_SPEED_TPS)
    v_min = min(constants.MIN_PROFILE_TPS, cruise)
    dt = 0.01
    pos = vel = t = 0.0
    while pos < target_ticks and t < 600.0:
        remaining = target_ticks - pos
        v_stop = math.sqrt(v_min * v_min + 2.0 * decel * remaining)
        vel = max(v_min, min(vel + accel * dt, cruise, v_stop))
        pos += vel * dt
        t += dt
    return t
