"""Public API for the rnk-rpi platform.

Endpoints (mounted at ``/rnk``):

  POST /rnk/schedule      enqueue a motion command
  GET  /rnk/schedule      inspect the queue
  POST /rnk/stop          halt the motors and clear the queue
  POST /rnk/errors/reset  clear a recorded stall/obstacle error
  POST /rnk/pose/reset    zero the dead-reckoned pose
  GET  /rnk/coast         learned per-wheel coast compensation
  POST /rnk/coast/reset   forget it
"""

import math
import queue

from flask import Blueprint, current_app, jsonify, request

from ..motor import constants

rnk_bp = Blueprint("rnk", __name__, url_prefix="/rnk")


def _scheduler():
    return current_app.extensions["scheduler"]


def _error(message: str, status: int):
    return jsonify({"error": message}), status


def _parse_command(payload):
    """Validate a request payload and return (kind, value) or raise ValueError."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")

    if "move" in payload and "rotate" in payload:
        raise ValueError("provide exactly one of 'move' or 'rotate'")

    if "move" in payload:
        kind, limit = "move", constants.MAX_MOVE_CM
        unit = "cm"
    elif "rotate" in payload:
        kind, limit = "rotate", constants.MAX_ROTATE_DEG
        unit = "deg"
    else:
        raise ValueError("payload must contain 'move' (cm) or 'rotate' (deg)")

    value = payload[kind]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"'{kind}' must be a number")
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f"'{kind}' must be a finite number")
    if value == 0:
        raise ValueError(f"'{kind}' must not be zero")
    if abs(value) > limit:
        raise ValueError(f"'{kind}' must not exceed {limit} {unit} in magnitude")

    speed = payload.get("speed", constants.DEFAULT_SPEED)
    if isinstance(speed, bool) or not isinstance(speed, (int, float)):
        raise ValueError("'speed' must be a number")
    speed = float(speed)
    if not math.isfinite(speed) or not (0 < speed <= 1):
        raise ValueError("'speed' must be a finite number within (0, 1]")

    profile = payload.get("profile", "precise")
    if profile not in ("precise", "sport"):
        raise ValueError("'profile' must be \"precise\" or \"sport\"")

    return kind, value, speed, profile


@rnk_bp.post("/schedule")
def schedule():
    """Enqueue a motion command.

    Accepts ``{"move": <cm>}`` or ``{"rotate": <deg>}``, plus an optional
    ``"speed"`` (fraction of the calibrated max wheel speed, (0, 1],
    default 0.4) and ``"profile"``: "precise" (default) or "sport" (games:
    fast starts/stops and turns, a few cm of overshoot). Positive values
    move forward / rotate clockwise; negative values move backward /
    rotate counter-clockwise. Commands execute strictly one by one, in
    the order received.
    """
    payload = request.get_json(silent=True)
    if payload is None:
        return _error("request body must be valid JSON", 400)

    try:
        kind, value, speed, profile = _parse_command(payload)
    except ValueError as exc:
        return _error(str(exc), 400)

    scheduler = _scheduler()
    try:
        command_id, position = scheduler.submit(kind, value, speed, profile)
    except ValueError as exc:
        return _error(str(exc), 400)
    except RuntimeError as exc:
        return _error(str(exc), 409)
    except queue.Full:
        return _error("command queue is full", 503)

    return (
        jsonify(
            {
                "status": "queued",
                "id": command_id,
                "command": {"kind": kind, "value": value, "speed": speed, "profile": profile},
                "position": position,
                "queue_size": scheduler.queue_size,
            }
        ),
        202,
    )


@rnk_bp.get("/schedule")
def get_schedule():
    """Return the current queue (the running command, if any, and pending
    ones), the active error, the report of the last finished command
    (``last_motion``: actual wheel travel, heading change, duration vs
    plan, suspected contact) and the dead-reckoned ``pose``."""
    scheduler = _scheduler()
    return jsonify(
        {
            "busy": scheduler.is_busy,
            "queue_size": scheduler.queue_size,
            "queue": scheduler.pending(),
            "error": scheduler.error,
            "last_motion": scheduler.last_motion,
            "pose": scheduler.pose,
        }
    )


@rnk_bp.post("/stop")
def stop():
    """Halt the current command immediately and clear the pending queue."""
    scheduler = _scheduler()
    cleared = scheduler.stop()
    return jsonify({"status": "stopped", "cleared": cleared})


@rnk_bp.post("/errors/reset")
def reset_errors():
    """Clear a recorded stall/obstacle error, re-enabling new commands."""
    scheduler = _scheduler()
    scheduler.reset_errors()
    return jsonify({"status": "ok"})


@rnk_bp.post("/pose/reset")
def reset_pose():
    """Make the current position and heading the origin of ``pose``."""
    _scheduler().reset_pose()
    return jsonify({"status": "ok", "pose": _scheduler().pose})


@rnk_bp.get("/coast")
def get_coast():
    """Learned coast (ticks after cut-off) per command kind, wheel and direction."""
    return jsonify({"enabled": constants.COAST_COMPENSATION, "coast_ticks": _scheduler().coast.snapshot()})


@rnk_bp.post("/coast/reset")
def reset_coast():
    """Forget the learned coast compensation (e.g. after a drivetrain change)."""
    _scheduler().coast.reset()
    return jsonify({"status": "ok"})
