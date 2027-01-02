"""Audio playback API: upload a file and play it on the default output.

Endpoints (mounted at ``/rnk/audio``):

  POST /rnk/audio/play    upload an audio file and play it immediately
  GET  /rnk/audio/output  which output playback goes to (Bluetooth or not)
  GET  /rnk/audio/test    whether the speaker test sound is playing
  POST /rnk/audio/test    {"playing": true|false}: start/stop the test sound
"""

import logging
import math

from flask import Blueprint, current_app, jsonify, request

from ..audio import constants, output
from ..audio.player import PlaybackError

log = logging.getLogger(__name__)

audio_bp = Blueprint("audio", __name__, url_prefix="/rnk/audio")


def _player():
    return current_app.extensions.get("audio_player")


def _error(message: str, status: int):
    return jsonify({"error": message}), status


def _parse_volume(raw):
    if raw is None:
        return constants.DEFAULT_VOLUME
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError("'volume' must be a number")
    if not math.isfinite(value):
        raise ValueError("'volume' must be a finite number")
    if not (constants.MIN_VOLUME < value <= constants.MAX_VOLUME):
        raise ValueError(
            f"'volume' must be between {constants.MIN_VOLUME} and {constants.MAX_VOLUME}"
        )
    return value


@audio_bp.post("/play")
def play():
    """Play an uploaded audio file immediately on the default audio output.

    Body: ``multipart/form-data`` with a single file field named ``audio``
    (any format ffmpeg can decode: wav, mp3, ogg, ...) and an optional
    ``volume`` field (gain multiplier, default 1.0). Playback starts in
    the background; the response does not wait for it to finish.
    """
    player = _player()
    if player is None:
        return _error("audio playback is not configured", 503)

    upload = request.files.get("audio")
    if upload is None:
        return _error("request must include an 'audio' file field", 400)

    try:
        volume = _parse_volume(request.form.get("volume"))
    except ValueError as exc:
        return _error(str(exc), 400)

    data = upload.read(constants.MAX_AUDIO_BYTES + 1)
    if not data:
        return _error("uploaded audio file is empty", 400)
    if len(data) > constants.MAX_AUDIO_BYTES:
        return _error(
            f"audio file exceeds the {constants.MAX_AUDIO_BYTES} byte limit", 413
        )

    try:
        player(data, volume)
    except PlaybackError as exc:
        return _error(str(exc), 502)
    except Exception:
        log.exception("audio playback failed")
        return _error("audio playback failed", 502)

    return jsonify({"status": "playing", "bytes": len(data)}), 200


@audio_bp.get("/output")
def current_output():
    """Describe the output playback goes to (PipeWire's default sink)."""
    try:
        return jsonify(output.default_output()), 200
    except output.OutputQueryError as exc:
        return _error(str(exc), 503)


def _test_tone():
    return current_app.extensions.get("audio_test_tone")


@audio_bp.get("/test")
def test_tone_state():
    tone = _test_tone()
    if tone is None:
        return _error("audio playback is not configured", 503)
    return jsonify({"playing": tone.playing}), 200


@audio_bp.post("/test")
def test_tone_set():
    """Start or stop the speaker test sound: beeps until stopped, or until
    TEST_TONE_MAX_S. Body: ``{"playing": true}`` or ``{"playing": false}``."""
    tone = _test_tone()
    if tone is None:
        return _error("audio playback is not configured", 503)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("playing"), bool):
        return _error("body must be JSON {\"playing\": true|false}", 400)
    try:
        if payload["playing"]:
            tone.start()
        else:
            tone.stop()
    except PlaybackError as exc:
        return _error(str(exc), 502)
    return jsonify({"playing": tone.playing}), 200
