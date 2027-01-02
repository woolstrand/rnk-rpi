"""Shared test fixtures.

The fake driver implements the same interface as ``app.motor.driver.MotorDriver``
but records calls instead of touching GPIO, so the whole app (scheduler + API)
can be exercised on machines without a Raspberry Pi.
"""

import threading

import pytest

from app import create_app
from app.scheduler import CommandScheduler


@pytest.fixture(autouse=True)
def _no_camera_pan_zero(monkeypatch):
    """Tests see raw camera pan unless they set CAMERA_PAN_ZERO themselves
    (the real default corrects this platform's turned camera mount)."""
    monkeypatch.setenv("CAMERA_PAN_ZERO", "0")


class FakeMotorDriver:
    """Records calls and simulates wheels; never touches hardware.

    Each ``get_ticks()`` call advances every wheel by
    ``duty * TICKS_PER_CALL_AT_FULL_DUTY`` ticks (the last duty it was
    driven at), and a wheel stops at the tick limit armed by
    ``begin_motion()``, like the real driver's latch.
    """

    TICKS_PER_CALL_AT_FULL_DUTY = 2.0

    def __init__(self):
        self.calls = []
        self._lock = threading.Lock()
        self._pos = {"left": 0.0, "right": 0.0}
        self._duty = {"left": 0.0, "right": 0.0}
        self._limit = None
        self.limits = None

    def _record(self, name, *args):
        with self._lock:
            self.calls.append((name, args))

    def setup(self):
        self._record("setup")

    def cleanup(self):
        self._record("cleanup")

    def stop(self):
        with self._lock:
            self._duty = {"left": 0.0, "right": 0.0}
        self._record("stop")

    def drive(self, left_direction, left_duty, right_direction, right_duty):
        with self._lock:
            self._duty = {"left": left_duty, "right": right_duty}
        self._record("drive", left_direction, left_duty, right_direction, right_duty)

    def begin_motion(self, left_direction, right_direction, target_ticks, limits=None):
        with self._lock:
            self._pos = {"left": 0.0, "right": 0.0}
            self._limit = target_ticks
            self.limits = limits
            self.armed_limits = limits
        self._record("begin_motion", left_direction, right_direction, target_ticks)

    def end_motion(self):
        with self._lock:
            self._limit = None
            self.limits = None

    def reset_ticks(self):
        with self._lock:
            self._pos = {"left": 0.0, "right": 0.0}

    def get_ticks(self):
        with self._lock:
            for side in ("left", "right"):
                limit = self._limit
                if limit is not None and getattr(self, "limits", None):
                    limit = self.limits.get(side, limit)
                if limit is not None and int(self._pos[side]) >= limit:
                    continue
                self._pos[side] += self._duty[side] * self.TICKS_PER_CALL_AT_FULL_DUTY
            return {side: int(pos) for side, pos in self._pos.items()}

    def motion_calls(self):
        """``(left_direction, right_direction)`` of every started motion, in order.

        (1, 1) forward, (-1, -1) backward, (1, -1) clockwise, (-1, 1)
        counter-clockwise.
        """
        with self._lock:
            return [(args[0], args[1]) for name, args in self.calls if name == "begin_motion"]


#: Motion-control timing shrunk so scheduler/API tests run in milliseconds.
FAST_MOTION_TIMING = {
    "CONTROL_INTERVAL_S": 0.001,
    "SETTLE_QUIET_S": 0.003,
    "SETTLE_MAX_S": 0.03,
    "KICK_AFTER_S": 0.005,
    "WHEEL_STALL_BOOST_S": 0.01,
    "WHEEL_STALL_ABORT_S": 0.03,
    "DIVERGENCE_TIMEOUT_S": 0.02,
    "STALL_TIMEOUT_S": 0.2,
    "CONTROL_LOG_INTERVAL_S": 10.0,
    "COAST_STATE_FILE": "",
}


@pytest.fixture
def fast_motion_timing(monkeypatch):
    from app.motor import constants

    for name, value in FAST_MOTION_TIMING.items():
        monkeypatch.setattr(constants, name, value)


class FakePTZController:
    """Records PTZ calls and fakes a position; never touches a real camera."""

    def __init__(self, capabilities=None):
        self.calls = []
        self._capabilities = capabilities or {
            "absolute": True,
            "relative": True,
            "home": True,
        }
        self._position = {"pan": 0.0, "tilt": 0.0, "zoom": 0.0}

    def capabilities(self):
        return dict(self._capabilities)

    def absolute_move(self, pan, tilt, zoom=None):
        self.calls.append(("absolute_move", pan, tilt, zoom))
        self._position = {
            "pan": pan,
            "tilt": tilt,
            "zoom": zoom if zoom is not None else self._position["zoom"],
        }

    def relative_move(self, pan, tilt, zoom=None):
        self.calls.append(("relative_move", pan, tilt, zoom))

    def stop(self):
        self.calls.append(("stop",))

    def home(self):
        self.calls.append(("home",))
        self._position = {"pan": 0.0, "tilt": 0.0, "zoom": self._position["zoom"]}

    def status(self):
        return {**self._position, "moving": False}


#: Minimal valid JPEG (SOI + EOI markers), enough to exercise the snapshot API.
FAKE_JPEG_BYTES = b"\xff\xd8\xff\xd9"


@pytest.fixture
def fake_driver():
    return FakeMotorDriver()


@pytest.fixture
def fake_ptz():
    return FakePTZController()


@pytest.fixture
def fake_snapshot():
    calls = []

    def capture(scaled):
        calls.append(scaled)
        return capture.frame

    capture.calls = calls
    capture.frame = FAKE_JPEG_BYTES
    return capture


@pytest.fixture
def fake_audio_player():
    calls = []

    def play(data, volume=1.0):
        calls.append((data, volume))

    play.calls = calls
    return play


class FakeProc:
    """Stands in for a Popen: alive until killed."""

    def __init__(self):
        self.returncode = None

    def poll(self):
        return self.returncode

    def kill(self):
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


@pytest.fixture
def fake_test_tone():
    from app.audio.test_tone import TestTone

    spawned = []

    def spawn():
        procs = [FakeProc(), FakeProc()]
        spawned.append(procs)
        return procs

    tone = TestTone(spawn=spawn, max_s=60)
    tone.spawned = spawned
    return tone


@pytest.fixture
def app(fast_motion_timing, fake_driver, fake_ptz, fake_snapshot, fake_audio_player,
        fake_test_tone):
    """Flask app wired to a fake driver/camera and a started scheduler."""
    application = create_app(
        driver=fake_driver,
        ptz_controller=fake_ptz,
        snapshot_source=fake_snapshot,
        audio_player=fake_audio_player,
        audio_test_tone=fake_test_tone,
    )
    application.config["TESTING"] = True
    application.extensions["scheduler"].start()
    yield application
    application.extensions["scheduler"].shutdown()


@pytest.fixture
def client(app):
    return app.test_client()
