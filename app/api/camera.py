"""Camera control API: ONVIF PTZ + RTSP snapshot proxy.

Endpoints (mounted at ``/rnk/camera``):

  POST /rnk/camera/ptz/absolute  move to an absolute pan/tilt/zoom position
  POST /rnk/camera/ptz/relative  move by a pan/tilt/zoom delta
  POST /rnk/camera/ptz/stop      stop any in-progress PTZ move
  POST /rnk/camera/home          reset to the camera's home/center position
  GET  /rnk/camera/status        current PTZ position + capabilities
  GET  /rnk/camera/snapshot      capture a single JPEG frame from the stream
                                 (?overlay=true draws the distance overlay)
  GET  /rnk/camera/overlay       overlay marks (JSON) for the current or a
                                 given pan/tilt, for drawing over video

All endpoints return 503 if no camera is configured (see ``.env.example``).

Pan is body-relative: 0 is straight along the platform's axis, whatever
the camera mount's own zero is (``constants.PAN_ZERO`` /
``CAMERA_PAN_ZERO``). Absolute moves and status are converted; relative
moves need no conversion.
"""

import logging
import math
import os

from flask import Blueprint, Response, current_app, jsonify, request

from ..camera import constants, overlay
from ..camera.ptz import PTZError
from ..camera.snapshot import SnapshotError

log = logging.getLogger(__name__)

camera_bp = Blueprint("camera", __name__, url_prefix="/rnk/camera")


def _ptz():
    return current_app.extensions.get("ptz_controller")


def _snapshot():
    return current_app.extensions.get("snapshot_source")


def pan_zero() -> float:
    """Camera pan that faces straight along the body (see PAN_ZERO)."""
    raw = os.environ.get("CAMERA_PAN_ZERO")
    return float(raw) if raw not in (None, "") else constants.PAN_ZERO


def _wrap_pan(pan: float) -> float:
    """Wrap into [-1, 1]: pan +-1 is the same direction (behind)."""
    if pan > constants.PAN_MAX:
        pan -= 2.0
    elif pan < constants.PAN_MIN:
        pan += 2.0
    return pan


def body_to_camera_pan(pan: float) -> float:
    return _wrap_pan(pan + pan_zero())


def camera_to_body_pan(pan):
    if pan is None:
        return None
    return round(_wrap_pan(pan - pan_zero()), 6)


def _error(message: str, status: int):
    return jsonify({"error": message}), status


def _parse_axis(payload, key, low, high, required):
    if key not in payload:
        if required:
            raise ValueError(f"'{key}' is required")
        return None
    value = payload[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"'{key}' must be a number")
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f"'{key}' must be a finite number")
    if not (low <= value <= high):
        raise ValueError(f"'{key}' must be between {low} and {high}")
    return value


def _parse_ptz_payload(payload, low, high):
    """Validate a PTZ request body and return (pan, tilt, zoom)."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    pan = _parse_axis(payload, "pan", low, high, required=True)
    tilt = _parse_axis(payload, "tilt", low, high, required=True)
    zoom = _parse_axis(
        payload, "zoom", constants.ZOOM_MIN, constants.ZOOM_MAX, required=False
    )
    return pan, tilt, zoom


@camera_bp.post("/ptz/absolute")
def ptz_absolute():
    """Move to an absolute pan/tilt (and optional zoom) position.

    Body: ``{"pan": -1..1, "tilt": -1..1, "zoom": 0..1 (optional)}``
    (ONVIF's normalized generic PTZ space; 0/0 is center).
    """
    controller = _ptz()
    if controller is None:
        return _error("camera is not configured", 503)

    payload = request.get_json(silent=True)
    if payload is None:
        return _error("request body must be valid JSON", 400)
    try:
        pan, tilt, zoom = _parse_ptz_payload(
            payload, constants.PAN_MIN, constants.PAN_MAX
        )
    except ValueError as exc:
        return _error(str(exc), 400)

    try:
        controller.absolute_move(body_to_camera_pan(pan), tilt, zoom)
    except PTZError as exc:
        return _error(str(exc), 501)
    except Exception:
        log.exception("absolute PTZ move failed")
        return _error("camera communication failed", 502)

    return jsonify({"status": "ok", "pan": pan, "tilt": tilt, "zoom": zoom}), 200


@camera_bp.post("/ptz/relative")
def ptz_relative():
    """Move by a pan/tilt (and optional zoom) delta from the current position.

    Body: ``{"pan": -1..1, "tilt": -1..1, "zoom": -1..1 (optional)}``.
    """
    controller = _ptz()
    if controller is None:
        return _error("camera is not configured", 503)

    payload = request.get_json(silent=True)
    if payload is None:
        return _error("request body must be valid JSON", 400)
    try:
        pan, tilt, zoom = _parse_ptz_payload(
            payload, constants.RELATIVE_MIN, constants.RELATIVE_MAX
        )
    except ValueError as exc:
        return _error(str(exc), 400)

    try:
        controller.relative_move(pan, tilt, zoom)
    except PTZError as exc:
        return _error(str(exc), 501)
    except Exception:
        log.exception("relative PTZ move failed")
        return _error("camera communication failed", 502)

    return jsonify({"status": "ok", "pan": pan, "tilt": tilt, "zoom": zoom}), 200


@camera_bp.post("/ptz/stop")
def ptz_stop():
    """Stop any pan/tilt/zoom movement currently in progress."""
    controller = _ptz()
    if controller is None:
        return _error("camera is not configured", 503)
    try:
        controller.stop()
    except Exception:
        log.exception("PTZ stop failed")
        return _error("camera communication failed", 502)
    return jsonify({"status": "stopped"})


@camera_bp.post("/home")
def home():
    """Point the camera straight ahead along the body, level-ish (tilt 0).

    With a pan-zero correction this is an absolute move to it; otherwise
    the camera's own home preset (or center).
    """
    controller = _ptz()
    if controller is None:
        return _error("camera is not configured", 503)
    try:
        zero = pan_zero()
        if zero and controller.capabilities().get("absolute"):
            # the camera's own home is its mount zero, not body-forward
            controller.absolute_move(zero, 0.0)
        else:
            controller.home()
    except PTZError as exc:
        return _error(str(exc), 501)
    except Exception:
        log.exception("PTZ home failed")
        return _error("camera communication failed", 502)
    return jsonify({"status": "ok"})


@camera_bp.get("/status")
def status():
    """Current PTZ position/capabilities, as reported by the camera."""
    controller = _ptz()
    if controller is None:
        return _error("camera is not configured", 503)
    try:
        position = controller.status()
        capabilities = controller.capabilities()
    except Exception:
        log.exception("PTZ status query failed")
        return _error("camera communication failed", 502)
    position = {**position, "pan": camera_to_body_pan(position.get("pan"))}
    return jsonify({**position, "capabilities": capabilities})


def _flag(name: str) -> bool:
    return request.args.get(name, "false").strip().lower() in ("1", "true", "yes", "on")


def _current_pan_tilt(controller):
    """Body-relative (pan, tilt) from the camera, or None if unknown."""
    if controller is None:
        return None
    try:
        position = controller.status()
    except Exception:
        log.warning("PTZ status unavailable for overlay", exc_info=True)
        return None
    pan, tilt = camera_to_body_pan(position.get("pan")), position.get("tilt")
    if pan is None or tilt is None:
        return None
    return pan, tilt


@camera_bp.get("/snapshot")
def snapshot():
    """Capture and return a single JPEG frame from the RTSP stream.

    Query params:
      ``scaled=true``   downsize the frame to 640x480 (default: native size).
      ``overlay=true``  draw the distance/direction overlay for the camera's
                        position at capture time (default: plain frame).

    With an overlay request the response carries ``X-Overlay: drawn`` or
    ``X-Overlay: unavailable`` (pan/tilt unknown, or Pillow missing; the
    plain frame is served then), plus ``X-Camera-Pan``/``X-Camera-Tilt``.
    """
    capture = _snapshot()
    if capture is None:
        return _error("camera is not configured", 503)

    scaled = _flag("scaled")
    want_overlay = _flag("overlay")
    position = _current_pan_tilt(_ptz()) if want_overlay else None
    try:
        jpeg_bytes = capture(scaled)
    except SnapshotError as exc:
        return _error(str(exc), 502)

    headers = {}
    if want_overlay:
        headers["X-Overlay"] = "unavailable"
        if position is not None:
            pan, tilt = position
            headers["X-Camera-Pan"] = f"{pan:.4f}"
            headers["X-Camera-Tilt"] = f"{tilt:.4f}"
            try:
                jpeg_bytes = overlay.draw(jpeg_bytes, overlay.geometry(pan, tilt))
                headers["X-Overlay"] = "drawn"
            except overlay.OverlayUnavailable as exc:
                log.warning("overlay not drawn: %s", exc)

    return Response(jpeg_bytes, mimetype="image/jpeg", headers=headers)


@camera_bp.get("/overlay")
def overlay_marks():
    """Overlay marks for drawing over the video (see app/camera/overlay.py).

    Uses the camera's current position, or ``?pan=..&tilt=..``
    (body-relative) when given, e.g. for a target the camera is moving to.
    ``?lines=10,20,30`` replaces the floor lines' distances (cm, at most
    50), e.g. a dense table for turning a feet row into a distance.
    Positions are fractions of the frame (0..1).
    """
    distances = None
    lines_arg = request.args.get("lines")
    if lines_arg:
        try:
            distances = [float(v) for v in lines_arg.split(",") if v.strip()]
        except ValueError:
            return _error("'lines' must be comma-separated numbers", 400)
        if not distances or len(distances) > 50 or not all(
            math.isfinite(d) and 0 < d <= 2000 for d in distances
        ):
            return _error("'lines' must be 1-50 distances in (0, 2000] cm", 400)
    pan_arg, tilt_arg = request.args.get("pan"), request.args.get("tilt")
    if pan_arg is not None or tilt_arg is not None:
        try:
            pan, tilt = float(pan_arg), float(tilt_arg)
        except (TypeError, ValueError):
            return _error("'pan' and 'tilt' must both be numbers", 400)
        if not (math.isfinite(pan) and math.isfinite(tilt)):
            return _error("'pan' and 'tilt' must be finite", 400)
    else:
        controller = _ptz()
        if controller is None:
            return _error("camera is not configured", 503)
        position = _current_pan_tilt(controller)
        if position is None:
            return _error("camera position unavailable", 502)
        pan, tilt = position
    return jsonify(overlay.geometry(pan, tilt, distances_cm=distances))
