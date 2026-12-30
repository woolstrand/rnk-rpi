"""Motion reports, contact detection, coast compensation and pose."""

import json

import pytest

from app.motor import constants, kinematics
from app.motor.coast import CoastCompensator
from app.motor.control import MotionController, planned_duration_s
from app.scheduler import CommandScheduler
from tests.conftest import FakeMotorDriver
from tests.test_control import make_plant, simulate
from tests.test_scheduler import wait_until

# --- controller ---------------------------------------------------------


def test_wheels_stop_at_their_own_limits():
    ctl = MotionController(100, 0.5, 0.0, limits={"left": 90, "right": 100})
    r = ctl.step(0.1, {"left": 90, "right": 95})
    assert not r.done and ctl.wheels["left"].done and r.duties["left"] == 0.0
    assert ctl.step(0.2, {"left": 92, "right": 100}).done


def test_limits_are_clamped_to_the_target():
    ctl = MotionController(100, 0.5, 0.0, limits={"left": 150, "right": -5})
    assert ctl.limits == {"left": 100, "right": 1}


def test_nominal_move_has_no_mid_motion_stalls():
    out = simulate(500, make_plant())
    stats = out["controller"].wheel_stats()
    assert all(s["mid_motion_stalls"] == 0 for s in stats.values())


def test_start_kick_is_not_a_contact():
    out = simulate(300, make_plant(breakaway_duty=0.45))
    stats = out["controller"].wheel_stats()
    assert out["result"].done
    assert all(s["kicks"] >= 1 for s in stats.values())
    assert all(s["mid_motion_stalls"] == 0 for s in stats.values())


def test_wheel_blocked_mid_way_then_pushing_through_is_a_mid_motion_stall():
    # Right wheel jams at tick 150 and only breaks free at a high duty
    # (like starting to push a light object out of the way).
    state = {"jammed": True}

    def plant(side, duty, was_moving, ticks):
        base = make_plant()(side, duty, was_moving, ticks)
        if side == "right" and ticks >= 150 and state["jammed"]:
            if duty >= 0.8:
                state["jammed"] = False
                return base
            return 0.0
        return base

    out = simulate(400, plant)
    assert out["result"].done
    assert out["controller"].wheel_stats()["right"]["mid_motion_stalls"] == 1
    assert out["controller"].wheel_stats()["left"]["mid_motion_stalls"] == 0


def test_planned_duration_matches_the_simulated_unloaded_move():
    out = simulate(500, make_plant())
    planned = planned_duration_s(500, constants.DEFAULT_SPEED)
    assert planned == pytest.approx(out["time"], rel=0.25)


# --- kinematics ---------------------------------------------------------


def test_pose_forward_turn_forward():
    pose = {"x_cm": 0.0, "y_cm": 0.0, "heading_deg": 0.0}
    pose = kinematics.advance_pose(pose, 100.0, 100.0)
    assert pose["y_cm"] == pytest.approx(100.0) and pose["x_cm"] == pytest.approx(0.0)
    arc = kinematics.rotate_ticks(90) / constants.wheel_ticks_per_cm()
    pose = kinematics.advance_pose(pose, arc, -arc)  # clockwise
    assert pose["heading_deg"] == pytest.approx(90.0, abs=0.5)
    pose = kinematics.advance_pose(pose, 50.0, 50.0)
    assert pose["x_cm"] == pytest.approx(50.0, abs=0.5)
    assert pose["y_cm"] == pytest.approx(100.0, abs=0.5)


def test_heading_change_from_unequal_travel():
    # left wheel 1 cm further forward -> slight clockwise (right) turn
    assert kinematics.heading_change_deg(51.0, 50.0) > 0
    assert kinematics.wheel_travel_cm(68, -1) < 0


def test_heading_wraps():
    pose = {"x_cm": 0.0, "y_cm": 0.0, "heading_deg": 170.0}
    arc = kinematics.rotate_ticks(20) / constants.wheel_ticks_per_cm()
    assert kinematics.advance_pose(pose, arc, -arc)["heading_deg"] == pytest.approx(-170, abs=0.5)


# --- coast compensation -------------------------------------------------


def test_coast_is_learned_per_wheel_and_direction(tmp_path):
    path = tmp_path / "coast.json"
    coast = CoastCompensator(str(path))
    fwd = {"left": 1, "right": 1}
    assert coast.limits("move", 300, fwd) == {"left": 300, "right": 300}
    coast.update("move", fwd, {"left": 300, "right": 300}, {"left": 315, "right": 303})
    assert coast.limits("move", 300, fwd) == {"left": 285, "right": 297}
    # other direction / kind unaffected
    assert coast.limits("move", 300, {"left": -1, "right": -1}) == {"left": 300, "right": 300}
    assert coast.limits("rotate", 300, {"left": 1, "right": -1}) == {"left": 300, "right": 300}
    # EMA toward the newer measurement, and persisted
    coast.update("move", fwd, {"left": 285, "right": 297}, {"left": 290, "right": 297})
    reloaded = CoastCompensator(str(path))
    assert reloaded.snapshot()["move:left:fwd"] == pytest.approx(15 + 0.3 * (5 - 15), abs=0.1)
    assert json.loads(path.read_text())


def test_coast_compensation_is_capped(tmp_path):
    coast = CoastCompensator("")
    fwd = {"left": 1, "right": 1}
    coast.update("move", fwd, {"left": 10, "right": 10}, {"left": 500, "right": 10})
    assert coast.limits("move", 1000, fwd)["left"] == 1000 - constants.COAST_MAX_TICKS
    assert coast.limits("move", 20, fwd)["left"] == 10  # at most half the target


def test_wheel_that_stalled_short_is_not_learned():
    coast = CoastCompensator("")
    fwd = {"left": 1, "right": 1}
    coast.update("move", fwd, {"left": 100, "right": 100}, {"left": 99, "right": 104})
    assert coast.snapshot() == {"move:right:fwd": 4.0}


# --- scheduler ----------------------------------------------------------


@pytest.fixture
def sched(fast_motion_timing):
    driver = FakeMotorDriver()
    s = CommandScheduler(driver, coast=CoastCompensator(""))
    s.start()
    yield s, driver
    s.shutdown()


def test_motion_report_and_pose_after_a_move(sched):
    s, _ = sched
    cmd_id, _ = s.submit("move", 10)
    assert wait_until(lambda: s.last_motion is not None and not s.is_busy)
    report = s.last_motion
    assert report["id"] == cmd_id
    assert report["outcome"] == "completed"
    assert report["distance_cm"] == pytest.approx(10, abs=0.3)
    assert report["heading_change_deg"] == pytest.approx(0, abs=1)
    assert report["contact_suspected"] is False
    assert s.pose["y_cm"] == pytest.approx(10, abs=0.3)
    s.reset_pose()
    assert s.pose == {"x_cm": 0.0, "y_cm": 0.0, "heading_deg": 0.0}


def test_rotation_updates_heading(sched):
    s, _ = sched
    s.submit("rotate", -45)
    assert wait_until(lambda: s.last_motion is not None and not s.is_busy)
    assert s.pose["heading_deg"] == pytest.approx(-45, abs=1.0)


def test_learned_coast_lowers_the_wheel_limit(fast_motion_timing):
    driver = FakeMotorDriver()
    coast = CoastCompensator("")
    coast.update("move", {"left": 1, "right": 1}, {"left": 100, "right": 100}, {"left": 110, "right": 100})
    s = CommandScheduler(driver, coast=coast)
    s.start()
    try:
        s.submit("move", 20)
        assert wait_until(lambda: s.last_motion is not None and not s.is_busy)
        target = kinematics.move_ticks(20)
        assert driver.armed_limits == {"left": target - 10, "right": target}
        assert s.last_motion["limits"] == {"left": target - 10, "right": target}
    finally:
        s.shutdown()


def test_stopped_command_is_reported_as_stopped(sched):
    s, driver = sched
    s.submit("move", 100)
    assert wait_until(lambda: s.pending() and s.pending()[0]["state"] == "running")
    s.stop()
    assert wait_until(lambda: s.last_motion is not None and not s.is_busy)
    assert s.last_motion["outcome"] == "stopped"


# --- rotation contact rules (field run 2026-12-29: turns flagged falsely) --

from app.scheduler import Command, _Run, _overran


class _StubController:
    def __init__(self, target, stalls):
        self.target = target
        self._stalls = stalls
        self.accel_tps2, self.decel_tps2 = constants.ACCEL_TPS2, constants.DECEL_TPS2

    def wheel_stats(self):
        return {
            side: {"mid_motion_stalls": n, "kicks": n, "boosts": 0,
                   "cutoff_tps": 0, "stalled_short": False}
            for side, n in self._stalls.items()
        }


def _report_for(kind, value, elapsed, stalls):
    sched = CommandScheduler(FakeMotorDriver(), coast=CoastCompensator(""))
    try:
        target = kinematics.rotate_ticks(value) if kind == "rotate" else kinematics.move_ticks(value)
        cmd = Command(kind=kind, value=value, speed=1.0)
        directions = {"left": 1, "right": -1} if kind == "rotate" else {"left": 1, "right": 1}
        run = _Run(cmd=cmd, directions=directions, limits={"left": target, "right": target},
                   controller=_StubController(target, stalls), outcome="completed")
        return sched._report(run, {"left": target, "right": target}, elapsed)
    finally:
        sched.shutdown()


def test_rotation_kicks_are_not_a_contact():
    report = _report_for("rotate", 45, elapsed=0.7, stalls={"left": 3, "right": 2})
    assert report["contact_suspected"] is False


def test_move_kicks_are_still_a_contact():
    report = _report_for("move", 50, elapsed=1.0, stalls={"left": 0, "right": 2})
    assert report["contact_suspected"] is True


@pytest.mark.parametrize(
    "elapsed, planned, expected",
    [
        (2.4, 0.3, False),   # 8x but only 2.1 s over: sluggish turn, seen in the field
        (2.7, 0.6, False),   # 4.5x
        (1.5, 0.5, False),
        (3.5, 0.6, True),    # 5.8x and 2.9 s over
        (6.0, 1.2, False),   # exactly 5x is not over
        (6.5, 1.2, True),
    ],
)
def test_rotation_duration_rule(elapsed, planned, expected):
    assert _overran(elapsed, planned, rotating=True) is expected


def test_move_duration_rule_unchanged():
    assert _overran(2.1, 1.0, rotating=False) is True
    assert _overran(1.9, 1.0, rotating=False) is False


# --- sport profile ----------------------------------------------------------

from app.scheduler import PROFILES, effective_speed


def test_sport_profile_is_faster_for_short_moves():
    ticks = kinematics.move_ticks(50)
    precise = planned_duration_s(ticks, 1.0)
    sport = planned_duration_s(ticks, 1.0, constants.SPORT_ACCEL_TPS2, constants.SPORT_DECEL_TPS2)
    assert sport < precise * 0.75


def test_controller_uses_profile_limits():
    c = MotionController(500, 1.0, 0.0, accel_tps2=1400.0, decel_tps2=900.0)
    assert (c.accel_tps2, c.decel_tps2) == (1400.0, 900.0)
    d = MotionController(500, 1.0, 0.0)
    assert (d.accel_tps2, d.decel_tps2) == (constants.ACCEL_TPS2, constants.DECEL_TPS2)


def test_sport_rotations_are_capped_higher():
    from app.scheduler import Command
    precise = Command(kind="rotate", value=90, speed=1.0)
    sport = Command(kind="rotate", value=90, speed=1.0, profile="sport")
    assert effective_speed(precise) == constants.ROTATE_MAX_SPEED
    assert effective_speed(sport) == constants.SPORT_ROTATE_MAX_SPEED > constants.ROTATE_MAX_SPEED


def test_sport_move_reports_profile_and_learns_coast_separately(sched):
    s, _ = sched
    cmd_id, _ = s.submit("move", 10, 1.0, "sport")
    assert wait_until(lambda: s.last_motion is not None and not s.is_busy)
    assert s.last_motion["id"] == cmd_id and s.last_motion["profile"] == "sport"
    assert all(k.startswith("move-sport:") for k in s.coast.snapshot())


def test_unknown_profile_rejected(sched):
    s, _ = sched
    with pytest.raises(ValueError):
        s.submit("move", 10, 1.0, "turbo")
