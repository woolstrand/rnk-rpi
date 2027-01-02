"""Deterministic tests for the closed-loop MotionController.

A tiny wheel model stands in for the platform: speed is linear in duty
above MIN_DUTY (matching the feedforward's assumption) times a per-wheel
"strength" factor, optional breakaway friction requires a higher duty to
start from standstill, and a wheel stops at its target like the real
driver's tick-limit latch. Time is simulated, so no sleeps or threads.
"""

from app.motor import constants
from app.motor.control import SIDES, MotionController

DT = 0.02


def linear_speed(duty):
    if duty <= constants.MIN_DUTY:
        return 0.0
    return (duty - constants.MIN_DUTY) / (1.0 - constants.MIN_DUTY) * constants.FF_FULL_DUTY_TPS


def make_plant(strength=None, breakaway_duty=None, blocked_at=None, free_running=None):
    """Return ``plant(side, duty, was_moving) -> ticks/s``.

    strength: {side: factor} on top of the linear model (1.0 = nominal).
    breakaway_duty: duty needed to start a wheel from standstill.
    blocked_at: {side: tick} where that wheel jams for good.
    free_running: {side: ticks/s} the wheel turns at regardless of duty.
    """
    strength = strength or {}
    blocked_at = blocked_at or {}
    free_running = free_running or {}

    def plant(side, duty, was_moving, ticks):
        if side in free_running:
            return free_running[side]
        if side in blocked_at and ticks >= blocked_at[side]:
            return 0.0
        if not was_moving and breakaway_duty is not None and duty < breakaway_duty:
            return 0.0
        return linear_speed(duty) * strength.get(side, 1.0)

    return plant


def simulate(target, plant, speed=constants.DEFAULT_SPEED, max_time=20.0):
    ctl = MotionController(target, speed, 0.0)
    pos = {side: 0.0 for side in SIDES}
    moving = {side: False for side in SIDES}
    t = 0.0
    max_diff = 0
    peak = {side: 0.0 for side in SIDES}
    while t < max_time:
        ticks = {side: int(pos[side]) for side in SIDES}
        max_diff = max(max_diff, abs(ticks["left"] - ticks["right"]))
        result = ctl.step(t, ticks)
        if result.done or result.error:
            return {
                "result": result,
                "ticks": ticks,
                "time": t,
                "max_diff": max_diff,
                "peak": peak,
                "controller": ctl,
            }
        for side in SIDES:
            peak[side] = max(peak[side], result.duties[side])
            if int(pos[side]) >= target:  # driver latch: wheel stays off
                moving[side] = False
                continue
            v = plant(side, result.duties[side], moving[side], int(pos[side]))
            moving[side] = v > 0
            # The driver cuts the wheel at the target tick (coasting ignored).
            pos[side] = min(pos[side] + v * DT, float(target))
        t += DT
    raise AssertionError(f"command did not finish within {max_time}s (ticks={ticks})")


def test_nominal_move_reaches_target_on_time():
    target = 500
    run = simulate(target, make_plant())
    assert run["result"].error is None
    assert run["result"].done
    assert run["ticks"] == {"left": target, "right": target}
    cruise = constants.DEFAULT_SPEED * constants.MAX_WHEEL_SPEED_TPS
    # Ideal trapezoid time plus slack for ramps and control lag.
    assert run["time"] < target / cruise + 1.5
    assert run["max_diff"] <= 2


def test_wheels_arrive_at_creep_speed():
    """Gentle stop: wheels must reach the target slowly, so the coasting
    after the cut-off stays small however fast the cruise was."""
    run = simulate(800, make_plant(), speed=1.0)
    assert run["result"].done and run["result"].error is None
    for side in SIDES:
        cutoff = run["controller"].wheels[side].cutoff_tps
        assert cutoff is not None
        assert cutoff < 2 * constants.MIN_PROFILE_TPS


def test_lagging_wheels_do_not_sprint_into_the_target():
    """Regression: wheels that fall behind the plan (more load than the
    feedforward model expects, e.g. caster scrub while pivoting) must not be
    driven to catch up at the end and hit the target fast."""
    run = simulate(186, make_plant(strength={"left": 0.55, "right": 0.6}), speed=0.6)
    assert run["result"].done and run["result"].error is None
    for side in SIDES:
        assert run["controller"].wheels[side].cutoff_tps < 2 * constants.MIN_PROFILE_TPS


def test_short_command_completes():
    run = simulate(5, make_plant())
    assert run["result"].done and run["result"].error is None
    assert run["time"] < 1.0


def test_weak_wheel_gets_more_power_and_wheels_stay_in_step():
    run = simulate(500, make_plant(strength={"left": 0.6}))
    assert run["result"].done and run["result"].error is None
    assert run["peak"]["left"] > run["peak"]["right"]
    # Synchronization keeps the strong wheel from running away.
    assert run["max_diff"] <= constants.MAX_LEAD_TICKS + 5


def test_breakaway_friction_is_overcome_by_kick():
    # Wheels need 0.45 duty to start from standstill, more than the
    # feedforward gives at the start of the profile.
    run = simulate(300, make_plant(breakaway_duty=0.45))
    assert run["result"].done and run["result"].error is None


def test_blocked_wheel_stops_the_platform_instead_of_pivoting():
    run = simulate(1000, make_plant(blocked_at={"left": 0}))
    error = run["result"].error
    assert error is not None and "left wheel stalled" in error
    assert "right" not in error.split("wheel stalled")[0]
    # The healthy wheel only got as far as the sync window allows.
    assert run["ticks"]["right"] <= constants.MAX_LEAD_TICKS + 5
    # Kick -> boost -> abort happened within the per-wheel stall budget.
    assert run["time"] <= constants.WHEEL_STALL_ABORT_S + 1.0
    assert run["peak"]["left"] >= constants.STALL_BOOST_DUTY


def test_wheel_blocked_mid_way_aborts_quickly():
    run = simulate(1000, make_plant(blocked_at={"right": 200}))
    assert "right wheel stalled" in run["result"].error
    # One control period of travel at cruise speed beyond the sync window.
    assert run["ticks"]["left"] <= 200 + constants.MAX_LEAD_TICKS + 10


def test_stall_within_tolerance_of_target_counts_as_arrived():
    target = 300
    jam = target - constants.COMPLETION_TOLERANCE_TICKS
    run = simulate(target, make_plant(blocked_at={"left": jam}))
    assert run["result"].done and run["result"].error is None
    assert "accepted" in run["controller"].summary()


def test_wheel_turning_without_drive_is_reported_as_divergence():
    # Left wheel spins at 500 ticks/s whatever duty it gets (pushed,
    # slipping freely, encoder noise).
    run = simulate(10_000, make_plant(free_running={"left": 500.0}))
    assert "diverged" in run["result"].error


def test_duties_stay_within_bounds():
    ctl = MotionController(1000, 1.0, 0.0)
    for i in range(1, 200):
        # Wheels far behind and far ahead of plan in turn.
        ticks = {"left": 0, "right": i * 3}
        result = ctl.step(i * DT, ticks)
        if result.error:
            break
        for duty in result.duties.values():
            assert 0.0 <= duty <= 1.0


def _draggy_right_plant(extra_dead_band=0.12):
    """Right wheel needs extra duty to turn at all (more friction one way),
    like the right wheel driving forward after the axle was re-tightened."""
    nominal = make_plant()

    def plant(side, duty, was_moving, ticks):
        if side == "right":
            return linear_speed(max(0.0, duty - extra_dead_band))
        return nominal(side, duty, was_moving, ticks)

    return plant


def test_governor_relief_gets_a_draggy_wheel_to_its_target(monkeypatch):
    monkeypatch.setattr(constants, "GOVERNOR_RELIEF_RATE", 0.0)
    without = simulate(200, _draggy_right_plant(), speed=0.6)
    monkeypatch.undo()
    with_relief = simulate(200, _draggy_right_plant(), speed=0.6)

    assert with_relief["result"].done and with_relief["ticks"] == {"left": 200, "right": 200}
    assert with_relief["controller"].wheel_stats()["right"]["governor_relief"] > 0
    # the crawl at the end is what relief removes
    assert with_relief["time"] < without["time"] - 0.2


def test_governor_relief_stays_off_for_a_nominal_wheel():
    out = simulate(500, make_plant())
    stats = out["controller"].wheel_stats()
    assert all(s["governor_relief"] == 0 for s in stats.values())
