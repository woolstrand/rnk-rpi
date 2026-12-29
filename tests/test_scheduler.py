"""Tests for the command scheduler (queue, ordering, stop, errors, shutdown).

The control law itself is covered deterministically in test_control.py;
these tests exercise the threading/queue behavior around it.
"""

import queue
import threading
import time

import pytest

import app.scheduler as scheduler_module
from app.motor import constants
from app.scheduler import CommandScheduler
from tests.conftest import FakeMotorDriver

FORWARD, BACKWARD, CLOCKWISE, COUNTER_CLOCKWISE = (1, 1), (-1, -1), (1, -1), (-1, 1)


@pytest.fixture(autouse=True)
def _fast(fast_motion_timing):
    pass


class FuncTicksDriver(FakeMotorDriver):
    """Fake driver whose ticks come from ``ticks_fn(call_index)``."""

    def __init__(self, ticks_fn):
        super().__init__()
        self._ticks_fn = ticks_fn
        self._calls_to_get = 0

    def get_ticks(self):
        with self._lock:
            self._calls_to_get += 1
            n = self._calls_to_get
        return dict(self._ticks_fn(n))


def wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


@pytest.fixture
def driver():
    return FakeMotorDriver()


@pytest.fixture
def scheduler(driver):
    sched = CommandScheduler(driver)
    sched.start()
    yield sched
    sched.shutdown()


def test_commands_execute_one_by_one_in_order(driver, scheduler):
    scheduler.enqueue("move", 1.0)
    scheduler.enqueue("rotate", 1.0)
    scheduler.enqueue("move", 2.0)

    assert wait_until(lambda: not scheduler.is_busy)
    assert driver.motion_calls() == [FORWARD, CLOCKWISE, FORWARD]
    assert driver.calls[-1][0] == "stop"
    assert scheduler.error is None


def test_negative_move_drives_backward(driver, scheduler):
    scheduler.enqueue("move", -1.0)
    assert wait_until(lambda: driver.motion_calls())
    assert driver.motion_calls()[0] == BACKWARD


def test_negative_rotate_drives_counter_clockwise(driver, scheduler):
    scheduler.enqueue("rotate", -1.0)
    assert wait_until(lambda: driver.motion_calls())
    assert driver.motion_calls()[0] == COUNTER_CLOCKWISE


def test_motion_is_armed_before_motors_are_driven(driver, scheduler):
    """Tick counters must be reset/armed while stopped, before any drive()."""
    scheduler.enqueue("move", 2.0)
    assert wait_until(lambda: not scheduler.is_busy)
    names = [name for name, _ in driver.calls]
    assert names.index("begin_motion") < names.index("drive")


def test_command_reaches_target_ticks(driver, scheduler):
    from app.motor import kinematics

    scheduler.enqueue("move", 5.0)
    assert wait_until(lambda: not scheduler.is_busy)
    assert scheduler.error is None
    target = kinematics.move_ticks(5.0)
    ticks = driver.get_ticks()
    assert ticks["left"] >= target and ticks["right"] >= target


def test_stop_halts_current_command_and_clears_queue(driver, scheduler):
    scheduler.enqueue("move", 300.0)
    assert wait_until(lambda: driver.motion_calls())
    assert scheduler.is_busy

    cleared = scheduler.stop()
    assert cleared == 0  # nothing else was queued

    assert wait_until(lambda: not scheduler.is_busy)
    assert driver.calls[-1][0] == "stop"
    assert scheduler.error is None


def test_stop_clears_pending_commands(driver, scheduler):
    scheduler.enqueue("move", 300.0)
    scheduler.enqueue("move", 1.0)
    scheduler.enqueue("rotate", 1.0)
    assert wait_until(lambda: driver.motion_calls())

    cleared = scheduler.stop()
    assert cleared == 2  # the two commands still in the queue
    assert scheduler.queue_size == 0
    assert wait_until(lambda: not scheduler.is_busy)
    assert scheduler.pending() == []
    assert len(driver.motion_calls()) == 1


def test_command_dequeued_concurrently_with_stop_is_dropped(driver):
    """Regression test: a command the worker takes off the queue at the same
    moment stop() runs must not execute (it was enqueued before the stop)."""
    sched = CommandScheduler(driver)
    try:
        sched.enqueue("move", 1.0)
        # Simulate the race: the worker has already dequeued the command...
        cmd = sched._queue.get_nowait()
        sched._queue.task_done()  # balance the re-put below
        # ...when stop() lands...
        sched.stop()
        # ...and only then does the worker get to run it.
        sched._queue.put_nowait(cmd)
        sched.start()
        assert wait_until(lambda: not sched.is_busy)
        assert driver.motion_calls() == []
    finally:
        sched.shutdown()


def test_is_busy_has_no_gap_between_dequeue_and_start(driver):
    """Regression test: busy must stay true once the worker has taken the
    command off the queue but not yet started it."""
    sched = CommandScheduler(driver)
    try:
        sched.enqueue("move", 1.0)
        sched._queue.get_nowait()  # worker took it, hasn't started yet
        assert sched.queue_size == 0
        assert sched.is_busy
        sched._queue.task_done()
        assert not sched.is_busy
    finally:
        sched.shutdown()


def test_pending_reflects_queue(driver, scheduler):
    scheduler.enqueue("move", 300.0)
    scheduler.enqueue("rotate", 45.0)
    assert wait_until(lambda: driver.motion_calls())

    pending = scheduler.pending()
    assert [item["state"] for item in pending] == ["running", "queued"]
    assert [item["kind"] for item in pending] == ["move", "rotate"]
    scheduler.stop()


def test_enqueue_rejects_invalid_values(driver, scheduler):
    with pytest.raises(ValueError):
        scheduler.enqueue("move", 0)
    with pytest.raises(ValueError):
        scheduler.enqueue("move", constants.MAX_MOVE_CM + 1)
    with pytest.raises(ValueError):
        scheduler.enqueue("move", -(constants.MAX_MOVE_CM + 1))
    with pytest.raises(ValueError):
        scheduler.enqueue("rotate", 0)
    with pytest.raises(ValueError):
        scheduler.enqueue("rotate", constants.MAX_ROTATE_DEG + 1)
    with pytest.raises(ValueError):
        scheduler.enqueue("teleport", 1)
    with pytest.raises(ValueError):
        scheduler.enqueue("move", 1.0, speed=0)
    with pytest.raises(ValueError):
        scheduler.enqueue("move", 1.0, speed=1.5)
    assert scheduler.queue_size == 0


def test_enqueue_returns_position(driver):
    sched = CommandScheduler(driver)  # not started: nothing is consumed
    try:
        assert sched.enqueue("move", 1.0) == 1
        assert sched.enqueue("rotate", -10.0) == 2
        assert sched.enqueue("move", -2.0) == 3
    finally:
        sched.shutdown()


def test_queue_is_bounded(driver):
    sched = CommandScheduler(driver, max_queue_size=2)  # not started
    try:
        sched.enqueue("move", 1.0)
        sched.enqueue("move", 1.0)
        with pytest.raises(queue.Full):
            sched.enqueue("move", 1.0)
    finally:
        sched.shutdown()


def test_rotation_speed_is_capped_moves_are_not():
    from app.scheduler import Command, effective_speed

    assert effective_speed(Command("rotate", 90.0, speed=1.0)) == constants.ROTATE_MAX_SPEED
    assert effective_speed(Command("rotate", 90.0, speed=0.3)) == 0.3
    assert effective_speed(Command("move", 50.0, speed=1.0)) == 1.0


def test_shutdown_stops_driver(driver, scheduler):
    scheduler.shutdown()
    names = [name for name, _ in driver.calls]
    assert "cleanup" in names


def test_wheel_stall_records_error_and_blocks_queue(monkeypatch):
    monkeypatch.setattr(scheduler_module.kinematics, "move_ticks", lambda v: 10_000)
    driver = FuncTicksDriver(lambda n: {"left": 0, "right": 0})
    sched = CommandScheduler(driver)
    sched.start()
    try:
        sched.enqueue("move", 10.0)
        sched.enqueue("move", 10.0)  # must be discarded by the abort
        assert wait_until(lambda: sched.error is not None)
        assert "stalled" in sched.error["message"]
        assert wait_until(lambda: not sched.is_busy)
        assert len(driver.motion_calls()) == 1
        assert driver.calls[-1][0] == "stop"

        # Before giving up, the controller boosted the stuck wheels.
        boosted = [
            args for name, args in driver.calls
            if name == "drive" and args[1] >= constants.STALL_BOOST_DUTY
        ]
        assert boosted

        with pytest.raises(RuntimeError):
            sched.enqueue("move", 1.0)

        sched.reset_errors()
        assert sched.error is None
        sched.enqueue("move", 1.0)
    finally:
        sched.shutdown()


def test_one_wheel_stall_names_the_wheel(monkeypatch):
    monkeypatch.setattr(scheduler_module.kinematics, "move_ticks", lambda v: 10_000)
    # Right wheel turns slowly (a tick every other control period, so the
    # divergence check can't fire first), left never does.
    driver = FuncTicksDriver(lambda n: {"left": 0, "right": n // 2})
    sched = CommandScheduler(driver)
    sched.start()
    try:
        sched.enqueue("move", 10.0)
        assert wait_until(lambda: sched.error is not None)
        assert "left wheel stalled" in sched.error["message"]
    finally:
        sched.shutdown()


def test_divergence_records_error(monkeypatch):
    monkeypatch.setattr(scheduler_module.kinematics, "move_ticks", lambda v: 10_000)
    # Left wheel races ahead on its own (pushed / slipping), right turns slowly.
    driver = FuncTicksDriver(lambda n: {"left": 3 * n, "right": n})
    sched = CommandScheduler(driver)
    sched.start()
    try:
        sched.enqueue("move", 10.0)
        assert wait_until(lambda: sched.error is not None)
        assert "diverged" in sched.error["message"]
    finally:
        sched.shutdown()


def test_enqueue_and_abort_do_not_interleave(monkeypatch):
    """Commands accepted while an abort is in progress must not survive it
    and run after the error is recorded."""
    monkeypatch.setattr(scheduler_module.kinematics, "move_ticks", lambda v: 10_000)
    driver = FuncTicksDriver(lambda n: {"left": 0, "right": 0})
    sched = CommandScheduler(driver)
    sched.start()
    accepted = []
    stop_flag = threading.Event()

    def spam():
        while not stop_flag.is_set():
            try:
                sched.enqueue("move", 1.0)
                accepted.append(1)
            except (RuntimeError, queue.Full):
                pass
            time.sleep(0.001)

    t = threading.Thread(target=spam)
    try:
        sched.enqueue("move", 10.0)
        t.start()
        assert wait_until(lambda: sched.error is not None)
        stop_flag.set()
        t.join()
        assert wait_until(lambda: not sched.is_busy)
        # Only the first (stalling) command ever started.
        assert len(driver.motion_calls()) == 1
    finally:
        stop_flag.set()
        sched.shutdown()
