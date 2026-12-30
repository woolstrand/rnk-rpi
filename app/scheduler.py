"""Command scheduler: executes queued motion commands strictly one by one.

A single daemon worker thread pulls commands off a bounded, thread-safe
queue and executes each one to completion before starting the next. This
guarantees that the platform never receives conflicting motor commands.

Safety:
  * After every command (and on every stop/shutdown) the driver is
    explicitly stopped, and the next command only starts once the wheels
    have come to rest (see ``SETTLE_*`` constants), so coasting ticks never
    count toward the next command and direction never reverses instantly.
  * :meth:`stop` interrupts the currently running command within one
    control period and discards the pending queue. Every command carries
    the *generation* it was enqueued in; stop() bumps the generation, so a
    command the worker happened to be dequeuing at that very moment is
    dropped too. The worker thread itself keeps running.
  * While a command runs, :class:`~app.motor.control.MotionController`
    closes the loop on the wheel encoders (speed profile, wheel
    synchronization, per-wheel stall kick/boost). When it reports a stall
    or a divergence, the motors are stopped, the queue is cleared, and the
    failure is recorded until :meth:`reset_errors` is called.

Reporting: after every command the scheduler keeps a *motion report*
(:attr:`last_motion`) - what the wheels actually did, the resulting heading
change, duration against plan, and whether a contact is suspected - and
advances a dead-reckoning *pose* from the wheel travel. Each wheel's coast
after cut-off is learned (:mod:`app.motor.coast`) and compensated on the
next command.
"""

import logging
import queue
import itertools
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, Optional

from .motor import constants
from .motor import kinematics
from .motor.coast import CoastCompensator
from .motor.control import SIDES, MotionController, planned_duration_s

log = logging.getLogger(__name__)


@dataclass
class Command:
    """A single queued motion command.

    Attributes:
        kind: "move" (value in cm) or "rotate" (value in degrees).
        value: Magnitude of the command.
        speed: Fraction (0.0, 1.0] of MAX_WHEEL_SPEED_TPS to cruise at.
        added_at: Unix timestamp when the command was enqueued.
        generation: Scheduler stop-generation it was enqueued in.
    """

    kind: str
    value: float
    speed: float = constants.DEFAULT_SPEED
    added_at: float = field(default_factory=time.time)
    generation: int = field(default=0, repr=False)
    id: int = 0
    profile: str = "precise"

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "value": self.value,
            "speed": self.speed,
            "profile": self.profile,
            "added_at": self.added_at,
        }


@dataclass
class _Run:
    """Execution state of one command, for its motion report."""

    cmd: Command
    directions: Dict[str, int]
    limits: Dict[str, int]
    controller: MotionController
    outcome: str = "running"  # completed | stopped | error | failed
    error: Optional[str] = None


@dataclass(frozen=True)
class Profile:
    """How a command moves: "precise" (default: gentle braking, accurate
    stops, rotations capped) or "sport" (games: fast starts and stops,
    faster turns, a few cm of overshoot). See SPORT_* in constants."""

    accel_tps2: float
    decel_tps2: float
    rotate_max_speed: float
    coast_suffix: str  # sport moves coast differently: learned separately


PROFILES = {
    "precise": Profile(constants.ACCEL_TPS2, constants.DECEL_TPS2, constants.ROTATE_MAX_SPEED, ""),
    "sport": Profile(constants.SPORT_ACCEL_TPS2, constants.SPORT_DECEL_TPS2,
                     constants.SPORT_ROTATE_MAX_SPEED, "-sport"),
}


def effective_speed(cmd: Command) -> float:
    """Speed a command actually runs at: rotations are capped (for
    precision; less so in the sport profile)."""
    if cmd.kind == "rotate":
        return min(cmd.speed, PROFILES[cmd.profile].rotate_max_speed)
    return cmd.speed


class CommandScheduler:
    """Thread-safe FIFO executor for motion commands."""

    def __init__(
        self,
        driver,
        max_queue_size: int = constants.MAX_QUEUE_SIZE,
        coast: Optional[CoastCompensator] = None,
    ):
        self._driver = driver
        self._coast = coast if coast is not None else CoastCompensator()
        self._ids = itertools.count(1)
        self._last_motion: Optional[dict] = None
        self._pose = {"x_cm": 0.0, "y_cm": 0.0, "heading_deg": 0.0}
        self._max_queue_size = max_queue_size
        self._queue: "queue.Queue[Command]" = queue.Queue(maxsize=max_queue_size)
        # Ends the worker thread itself (set only by shutdown()).
        self._shutdown_event = threading.Event()
        # Guards _generation and _error, and makes enqueue/stop/abort atomic
        # with respect to each other.
        self._lock = threading.Lock()
        self._worker_lock = threading.Lock()
        self._generation = 0
        self._error: Optional[dict] = None
        self._worker: Optional[threading.Thread] = None
        self._current: Optional[Command] = None
        self._driver.setup()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Start the worker thread. Idempotent."""
        with self._worker_lock:
            if self._worker is not None and self._worker.is_alive():
                return
            self._shutdown_event.clear()
            self._worker = threading.Thread(
                target=self._run, name="rnk-scheduler", daemon=True
            )
            self._worker.start()

    def enqueue(
        self, kind: str, value: float, speed: float = constants.DEFAULT_SPEED,
        profile: str = "precise",
    ) -> int:
        """Add a command to the queue; returns its 1-based queue position.
        See :meth:`submit`."""
        return self.submit(kind, value, speed, profile)[1]

    def submit(
        self, kind: str, value: float, speed: float = constants.DEFAULT_SPEED,
        profile: str = "precise",
    ) -> tuple:
        """Add a command to the queue.

        Returns:
            ``(id, position)``: the command's id (matches ``last_motion["id"]``
            once it has run) and its 1-based position in the queue.

        Raises:
            ValueError: if ``kind`` is not "move"/"rotate", the value is
                zero or exceeds the configured limits in magnitude, or
                ``speed`` is not within (0, 1].
            RuntimeError: if a motion error is active.
            queue.Full: if the queue already holds MAX_QUEUE_SIZE commands.
        """
        if kind == "move":
            if value == 0 or abs(value) > constants.MAX_MOVE_CM:
                raise ValueError(
                    f"move value must be nonzero and within \u00b1{constants.MAX_MOVE_CM} cm, got {value}"
                )
        elif kind == "rotate":
            if value == 0 or abs(value) > constants.MAX_ROTATE_DEG:
                raise ValueError(
                    f"rotate value must be nonzero and within \u00b1{constants.MAX_ROTATE_DEG} deg, got {value}"
                )
        else:
            raise ValueError(f"unknown command kind: {kind!r}")

        if not (0 < speed <= 1):
            raise ValueError(f"speed must be within (0, 1], got {speed}")
        if profile not in PROFILES:
            raise ValueError(f"profile must be one of {sorted(PROFILES)}, got {profile!r}")

        with self._lock:
            if self._error is not None:
                raise RuntimeError(
                    "a motion error is active; call the errors-reset endpoint "
                    "before queuing new commands"
                )
            cmd = Command(
                kind=kind,
                value=float(value),
                speed=float(speed),
                generation=self._generation,
                id=next(self._ids),
                profile=profile,
            )
            self._queue.put_nowait(cmd)
            return cmd.id, self._queue.qsize()

    def stop(self) -> int:
        """Halt the current command and clear the pending queue.

        Returns:
            Number of pending commands that were discarded.
        """
        with self._lock:
            self._generation += 1
            cleared = self._drain_queue()
        log.info("stop requested; cleared %d pending command(s)", cleared)
        return cleared

    @property
    def error(self) -> Optional[dict]:
        """The last recorded stall/obstacle error, or None if healthy."""
        with self._lock:
            return dict(self._error) if self._error else None

    def reset_errors(self) -> None:
        """Clear a recorded motion error, re-enabling new commands."""
        with self._lock:
            self._error = None
        log.info("motion errors reset")

    @property
    def last_motion(self) -> Optional[dict]:
        """Report of the last command that ran (see :meth:`_report`)."""
        with self._lock:
            return dict(self._last_motion) if self._last_motion else None

    @property
    def pose(self) -> dict:
        """Dead-reckoned pose since start / the last :meth:`reset_pose`."""
        with self._lock:
            return {k: round(v, 1) for k, v in self._pose.items()}

    def reset_pose(self) -> None:
        with self._lock:
            self._pose = {"x_cm": 0.0, "y_cm": 0.0, "heading_deg": 0.0}

    @property
    def coast(self) -> CoastCompensator:
        return self._coast

    def pending(self) -> list:
        """Snapshot of the running command (if any) plus the queue, oldest first.

        Reads the queue's backing deque directly while holding its mutex,
        instead of dequeueing/re-enqueueing each item, which would race
        with the worker thread.
        """
        items = []
        current = self._current
        if current is not None:
            items.append({**current.to_dict(), "state": "running"})
        with self._queue.mutex:
            queued = list(self._queue.queue)
        items.extend({**cmd.to_dict(), "state": "queued"} for cmd in queued)
        return items

    @property
    def is_busy(self) -> bool:
        """True from enqueue until the command has finished *and* the
        wheels have settled. Based on the queue's unfinished-task count, so
        there's no gap between the worker dequeuing a command and starting
        it in which the platform would look idle."""
        with self._queue.mutex:
            return self._queue.unfinished_tasks > 0

    @property
    def queue_size(self) -> int:
        return self._queue.qsize()

    def shutdown(self) -> None:
        """Stop everything and release the driver. Safe to call twice."""
        self._shutdown_event.set()
        self.stop()
        with self._worker_lock:
            worker, self._worker = self._worker, None
        if worker is not None and worker.is_alive():
            worker.join(timeout=5)
        self._driver.cleanup()

    # ------------------------------------------------------------------
    # Worker internals
    # ------------------------------------------------------------------

    def _drain_queue(self) -> int:
        """Discard all pending commands. Returns the number discarded.

        Each discarded command is marked done, so is_busy stays accurate.
        """
        cleared = 0
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
            self._queue.task_done()
            cleared += 1
        return cleared

    def _abort_with_error(self, message: str) -> None:
        """Stop the motors, discard the queue, and record a motion error."""
        self._driver.stop()
        with self._lock:
            self._error = {"message": message, "at": time.time()}
            self._generation += 1
            self._drain_queue()
        log.error("motion error: %s", message)

    def _interrupted(self, cmd: Command) -> bool:
        return cmd.generation != self._generation or self._shutdown_event.is_set()

    def _run(self) -> None:
        while not self._shutdown_event.is_set():
            try:
                cmd = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                with self._lock:
                    runnable = cmd.generation == self._generation and self._error is None
                    if runnable:
                        self._current = cmd
                if not runnable:
                    log.info("dropping %r: superseded by a stop or a motion error", cmd)
                    continue
                run = None
                try:
                    run = self._prepare(cmd)
                    if run is not None:
                        self._execute(run)
                except Exception as exc:
                    log.exception("command %r failed", cmd)
                    if run is not None:
                        run.outcome, run.error = "failed", f"internal error: {exc}"
                finally:
                    self._driver.stop()
                    if not self._shutdown_event.is_set():
                        self._settle(run)
                    self._current = None
            finally:
                self._queue.task_done()

    def _prepare(self, cmd: Command) -> Optional[_Run]:
        if cmd.kind == "move":
            target_ticks = kinematics.move_ticks(cmd.value)
            left_dir = right_dir = 1 if cmd.value >= 0 else -1
        else:  # rotate
            target_ticks = kinematics.rotate_ticks(cmd.value)
            left_dir = 1 if cmd.value >= 0 else -1
            right_dir = -left_dir

        if target_ticks <= 0:
            log.info("skipping %s %s: below one encoder tick", cmd.kind, cmd.value)
            return None

        directions = {"left": left_dir, "right": right_dir}
        profile = PROFILES[cmd.profile]
        limits = self._coast.limits(cmd.kind + profile.coast_suffix, target_ticks, directions)
        speed = effective_speed(cmd)
        # Arm per-wheel limits and zero the counters while still stopped.
        self._driver.begin_motion(left_dir, right_dir, target_ticks, limits=limits)
        controller = MotionController(
            target_ticks, speed, time.monotonic(), limits=limits,
            accel_tps2=profile.accel_tps2, decel_tps2=profile.decel_tps2,
        )
        capped = f" (requested {cmd.speed:.2f}, capped)" if speed < cmd.speed else ""
        log.info(
            "executing %s %s at speed %.2f%s (cruise %.0f ticks/s) for %d encoder ticks "
            "(cut-off left %d, right %d)",
            cmd.kind, cmd.value, speed, capped, controller.cruise_tps, target_ticks,
            limits["left"], limits["right"],
        )
        return _Run(cmd=cmd, directions=directions, limits=limits, controller=controller)

    def _execute(self, run: _Run) -> None:
        cmd, controller, target_ticks = run.cmd, run.controller, run.controller.target
        left_dir, right_dir = run.directions["left"], run.directions["right"]

        last_log_time = 0.0
        while True:
            if self._interrupted(cmd):
                log.info("stop requested during %s", cmd.kind)
                run.outcome = "stopped"
                return

            now = time.monotonic()
            ticks = self._driver.get_ticks()
            result = controller.step(now, ticks)
            if result.error is not None:
                run.outcome, run.error = "error", result.error
                self._abort_with_error(f"{cmd.kind} {cmd.value} aborted: {result.error}")
                return
            if result.done:
                run.outcome = "completed"
                return

            self._driver.drive(
                left_dir, result.duties["left"], right_dir, result.duties["right"]
            )

            if now - last_log_time >= constants.CONTROL_LOG_INTERVAL_S:
                last_log_time = now
                log.info(
                    "%s: plan=%.0f/%d (%.0f ticks/s) left=%d right=%d "
                    "duty left=%.2f right=%.2f",
                    cmd.kind, controller.plan_pos, target_ticks, controller.plan_vel,
                    ticks["left"], ticks["right"],
                    result.duties["left"], result.duties["right"],
                )

            time.sleep(constants.CONTROL_INTERVAL_S)

    def _settle(self, run: Optional[_Run]) -> None:
        """Wait (motors off) until the wheels stop producing ticks, then
        record the motion report, update the pose and learn the coast."""
        started = time.monotonic()
        last = self._driver.get_ticks()
        quiet_since = started
        while not self._shutdown_event.is_set():
            time.sleep(constants.CONTROL_INTERVAL_S)
            now = time.monotonic()
            ticks = self._driver.get_ticks()
            if ticks != last:
                last, quiet_since = ticks, now
            elif now - quiet_since >= constants.SETTLE_QUIET_S:
                break
            if now - started >= constants.SETTLE_MAX_S:
                log.warning(
                    "wheels still turning %.1fs after stopping (ticks %s)",
                    constants.SETTLE_MAX_S, ticks,
                )
                break
        self._driver.end_motion()

        if run is None:
            return
        elapsed = started - run.controller.started_at
        report = self._report(run, last, elapsed)
        with self._lock:
            self._last_motion = report
            self._pose = kinematics.advance_pose(
                self._pose, report["left_cm"], report["right_cm"]
            )
        if run.outcome == "completed":
            stats = run.controller.wheel_stats()
            self._coast.update(
                run.cmd.kind + PROFILES[run.cmd.profile].coast_suffix,
                run.directions, run.limits, last,
                exclude=[side for side in SIDES if stats[side]["stalled_short"]],
            )

        controller, cmd = run.controller, run.cmd
        log.info(
            "%s %s %s in %.2fs (plan %.2fs): target=%d left=%d (%+d) right=%d (%+d), "
            "heading %+.1f deg%s; %s",
            cmd.kind, cmd.value, run.outcome, elapsed, report["planned_duration_s"],
            controller.target,
            last["left"], last["left"] - controller.target,
            last["right"], last["right"] - controller.target,
            report["heading_change_deg"],
            "; CONTACT SUSPECTED: " + "; ".join(report["contact_reasons"])
            if report["contact_suspected"] else "",
            controller.summary(),
        )

    def _report(self, run: _Run, ticks: Dict[str, int], elapsed: float) -> dict:
        """What the wheels actually did during ``run``."""
        cmd, controller = run.cmd, run.controller
        left_cm = kinematics.wheel_travel_cm(ticks["left"], run.directions["left"])
        right_cm = kinematics.wheel_travel_cm(ticks["right"], run.directions["right"])
        heading = kinematics.heading_change_deg(left_cm, right_cm)
        planned = planned_duration_s(controller.target, effective_speed(cmd),
                                     controller.accel_tps2, controller.decel_tps2)
        stats = controller.wheel_stats()

        reasons = []
        rotating = cmd.kind == "rotate"
        blocked = [side for side in SIDES if stats[side]["mid_motion_stalls"]]
        if blocked and (not rotating or constants.CONTACT_ROTATE_USE_STALLS):
            reasons.append(
                f"{' and '.join(blocked)} wheel stopped mid-motion while driven "
                f"and had to be kicked"
            )
        if run.outcome == "completed" and _overran(elapsed, planned, rotating):
            reasons.append(f"took {elapsed:.1f}s instead of about {planned:.1f}s")
        if run.outcome == "error":
            reasons.append("motion aborted: wheel stalled or diverged")

        return {
            "id": cmd.id,
            "kind": cmd.kind,
            "value": cmd.value,
            "speed": effective_speed(cmd),
            "profile": cmd.profile,
            "outcome": run.outcome,
            "error": run.error,
            "target_ticks": controller.target,
            "limits": dict(run.limits),
            "ticks": dict(ticks),
            "left_cm": round(left_cm, 1),
            "right_cm": round(right_cm, 1),
            "distance_cm": round((left_cm + right_cm) / 2.0, 1),
            "heading_change_deg": round(heading, 1),
            "duration_s": round(elapsed, 2),
            "planned_duration_s": round(planned, 2),
            "contact_suspected": bool(reasons),
            "contact_reasons": reasons,
            "wheels": stats,
            "finished_at": time.time(),
        }


def _overran(elapsed: float, planned: float, rotating: bool) -> bool:
    """Whether a completed command took suspiciously long (contact rule)."""
    if rotating:
        return (
            elapsed > constants.CONTACT_ROTATE_DURATION_RATIO * planned
            and elapsed - planned > constants.CONTACT_ROTATE_MIN_EXTRA_S
        )
    return elapsed > constants.CONTACT_DURATION_RATIO * planned
