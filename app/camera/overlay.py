"""Distance/direction overlay for camera frames: one geometry, two renderers.

Small vision models (and people) judge distances and angles in a raw frame
poorly, but read a ruler drawn into the image well. ``geometry()`` turns
the camera's pan/tilt and a calibrated lens model into marks:

  * floor-distance lines (25 / 50 / 100 / 200 cm from the robot's front),
  * a "rotate by N degrees" scale along the top (relative to the body, so
    a label is exactly what to pass to ``rotate`` to face that column),
  * a straight-ahead line (the body axis) and a caption.

Positions are fractions of the frame (x, y in 0..1), so the same marks fit
the 640x480 snapshot and the full-resolution video alike. ``draw()``
renders them onto a JPEG with Pillow (``GET /rnk/camera/snapshot?overlay=
true``); the web control panel renders the same JSON as SVG over its live
video (``GET /rnk/camera/overlay``).

Lens model (equidistant, fitted to the 2026-12-29 field measurements, see
rnk-agent field_notes/2026-12-29-exploration and tools/fit_camera_model.py):
a ray at angle ``a`` from the optical axis lands ``f_px * a`` pixels from
the image centre, horizontally and vertically, in 640x480 frames. The
camera sits ``height_cm`` above the floor, ``edge_offset_cm`` behind the
robot's front edge. Tilt maps linearly to pitch (``tilt_level`` = level).
Pan is this API's body-relative pan (positive = left, 1.0 = 180 deg; the
mount's own zero is already corrected, see ``constants.PAN_ZERO``).

All directions here are in rotate degrees: clockwise (right) positive.
"""

from __future__ import annotations

import io
import math
from dataclasses import dataclass, field

from . import constants

REF_WIDTH, REF_HEIGHT = 640, 480


@dataclass(frozen=True)
class CameraModel:
    f_px: float = constants.OVERLAY_F_PX
    height_cm: float = constants.OVERLAY_HEIGHT_CM
    edge_offset_cm: float = constants.OVERLAY_EDGE_OFFSET_CM
    tilt_level: float = constants.OVERLAY_TILT_LEVEL
    tilt_deg_per_unit: float = constants.OVERLAY_TILT_DEG_PER_UNIT
    pan_deg_per_unit: float = constants.OVERLAY_PAN_DEG_PER_UNIT
    distance_lines_cm: tuple = field(default=constants.OVERLAY_DISTANCE_LINES_CM)

    def pitch_deg(self, tilt: float) -> float:
        """Camera pitch, degrees above level (negative = looking down)."""
        return (tilt - self.tilt_level) * self.tilt_deg_per_unit

    def yaw_deg(self, pan: float) -> float:
        """Camera direction, degrees clockwise (right) from the body axis."""
        return -pan * self.pan_deg_per_unit

    def bearing_deg(self, x_px: float, pan: float) -> float:
        """Body-relative direction (rotate degrees) of 640-px column x."""
        return self.yaw_deg(pan) + math.degrees((x_px - REF_WIDTH / 2) / self.f_px)

    def x_for_bearing(self, bearing: float, pan: float) -> float:
        """640-px column of a body-relative direction (may be off-frame)."""
        return REF_WIDTH / 2 + math.radians(bearing - self.yaw_deg(pan)) * self.f_px

    def floor_row(self, distance_from_edge_cm: float, tilt: float):
        """480-px row of the floor this far in front of the robot's edge
        (along the optical axis), or None if it's not in the picture."""
        dist = distance_from_edge_cm + self.edge_offset_cm
        if dist <= 0:
            return None
        below_level = math.atan2(self.height_cm, dist)
        row = REF_HEIGHT / 2 + (below_level + math.radians(self.pitch_deg(tilt))) * self.f_px
        return row if 0 <= row < REF_HEIGHT else None

    def describe(self, pan: float, tilt: float) -> str:
        yaw = (self.yaw_deg(pan) + 180) % 360 - 180
        pitch = self.pitch_deg(tilt)
        side = "ahead" if abs(yaw) < 5 else f"{abs(yaw):.0f} deg {'right' if yaw > 0 else 'left'}"
        vert = "level" if abs(pitch) < 4 else f"{abs(pitch):.0f} deg {'up' if pitch > 0 else 'down'}"
        return f"looking {side}, {vert}"


DEFAULT_MODEL = CameraModel()

#: Floor lines are drawn only while the camera looks roughly forward: they
#: measure along the floor in front of the robot.
FLOOR_LINES_MAX_YAW_DEG = 60
#: Rotation scale band, as a fraction of the height (below the camera's own
#: timestamp, which sits in the top ~5%).
SCALE_Y = 24 / REF_HEIGHT


def _wrap(deg: float) -> int:
    return int((round(deg) + 180) % 360 - 180)


def geometry(pan: float, tilt: float, model: CameraModel = DEFAULT_MODEL,
             distances_cm=None) -> dict:
    """Overlay marks for a camera at body-relative ``pan``/``tilt``.

    ``distances_cm`` replaces the floor lines' distances, e.g. a dense list
    a client interpolates to turn a feet row into a distance.
    """
    yaw = model.yaw_deg(pan)
    floor_lines = []
    if abs((yaw + 180) % 360 - 180) <= FLOOR_LINES_MAX_YAW_DEG:
        for d in (distances_cm or model.distance_lines_cm):
            row = model.floor_row(d, tilt)
            if row is not None:
                floor_lines.append({"distance_cm": d, "y": round(row / REF_HEIGHT, 4),
                                    "label": f"{d:g} cm"})

    ahead = model.x_for_bearing(0.0, pan)
    ahead_x = round(ahead / REF_WIDTH, 4) if 0 <= ahead < REF_WIDTH else None

    scale = []
    first = math.ceil(model.bearing_deg(0, pan) / 10) * 10
    last = math.floor(model.bearing_deg(REF_WIDTH - 1, pan) / 10) * 10
    for b in range(first, last + 1, 10):
        major = b % 30 == 0
        wrapped = _wrap(b)
        scale.append({
            "x": round(model.x_for_bearing(b, pan) / REF_WIDTH, 4),
            "deg": wrapped,
            "major": major,
            "label": ("0" if wrapped == 0 else f"{wrapped:+d}") if major else None,
        })

    return {
        "pan": pan,
        "tilt": tilt,
        "yaw_deg": round((yaw + 180) % 360 - 180, 1),
        "pitch_deg": round(model.pitch_deg(tilt), 1),
        "caption": model.describe(pan, tilt),
        "floor_lines": floor_lines,
        "ahead_x": ahead_x,
        "scale_y": round(SCALE_Y, 4),
        "scale": scale,
    }


# -- Pillow renderer -------------------------------------------------------

_LINE = (255, 220, 0)
_AHEAD = (0, 230, 255)
_TEXT_BG = (0, 0, 0)


class OverlayUnavailable(RuntimeError):
    """Pillow missing or the frame can't be decoded."""


def _font(size: int):
    from PIL import ImageFont

    for name in ("DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                 "Arial Bold.ttf", "Arial.ttf", "Helvetica.ttc"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _label(draw, xy, text, font, fill=(255, 255, 255)):
    x, y = xy
    box = draw.textbbox((x, y), text, font=font)
    draw.rectangle((box[0] - 2, box[1] - 1, box[2] + 2, box[3] + 1), fill=_TEXT_BG)
    draw.text((x, y), text, font=font, fill=fill)


def draw_on_image(img, geom: dict) -> None:
    """Render ``geom`` onto a PIL image in place (any size)."""
    from PIL import ImageDraw

    w, h = img.size
    s = min(w / REF_WIDTH, h / REF_HEIGHT)
    d = ImageDraw.Draw(img, "RGBA")
    small, big = _font(max(10, round(13 * s))), _font(max(12, round(16 * s)))
    top = geom["scale_y"] * h

    for line in geom["floor_lines"]:
        y = line["y"] * h
        d.line((0, y, w, y), fill=_LINE + (150,), width=max(1, round(s)))
        _label(d, (w - 70 * s, y - 16 * s), line["label"], small, fill=_LINE)

    if geom["ahead_x"] is not None:
        x = geom["ahead_x"] * w
        d.line((x, top, x, h), fill=_AHEAD + (110,), width=max(1, round(2 * s)))

    for tick in geom["scale"]:
        x = tick["x"] * w
        d.line((x, top, x, top + (14 if tick["major"] else 7) * s),
               fill=(255, 255, 255, 220), width=max(1, round(2 * s)))
        if tick["label"] is not None:
            _label(d, (x + 3 * s, top + s), tick["label"], small,
                   fill=_AHEAD if tick["deg"] == 0 else (255, 255, 255))

    _label(d, (6 * s, h - 22 * s), geom["caption"], big)


def draw(jpeg: bytes, geom: dict, quality: int = 85) -> bytes:
    """Return ``jpeg`` with the overlay drawn on it.

    Raises:
        OverlayUnavailable: Pillow isn't installed or the frame can't be
            decoded (the caller should then serve the plain frame).
    """
    try:
        from PIL import Image
    except ImportError as exc:
        raise OverlayUnavailable("Pillow is not installed") from exc
    try:
        img = Image.open(io.BytesIO(jpeg)).convert("RGB")
    except Exception as exc:
        raise OverlayUnavailable(f"cannot decode frame: {exc}") from exc
    draw_on_image(img, geom)
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=quality)
    return out.getvalue()
