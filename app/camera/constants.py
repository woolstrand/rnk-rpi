"""Tunable parameters for the ONVIF/RTSP camera integration.

Pan/tilt/zoom values use ONVIF's normalized "generic" PTZ space, which
every ONVIF PTZ camera is required to support (as opposed to a
degrees/millimeters space, which is camera-specific and often absent).
"""

#: Absolute pan/tilt range (ONVIF generic space): -1.0 (one extreme) to
#: +1.0 (the other), 0.0 is center.
PAN_MIN = -1.0
PAN_MAX = 1.0
TILT_MIN = -1.0
TILT_MAX = 1.0

#: Camera pan (ONVIF generic units, positive = left) at which the camera
#: looks straight along the platform's body axis. The camera mount on this
#: platform is turned ~9.6 deg to the right: at camera pan 0 the arrow on
#: the platform edge (centred, pointing strictly forward) appears at
#: x ~ 250 of 640 instead of 320 (418 px/rad), so body-forward is camera
#: pan +9.6/180 = +0.053. The API works in body-relative pan: absolute
#: moves add this, status subtracts it, home goes to it. Override per
#: device with CAMERA_PAN_ZERO in .env (0 = no correction).
PAN_ZERO = 0.053

#: Absolute zoom range: 0.0 (fully wide) to 1.0 (fully tele).
ZOOM_MIN = 0.0
ZOOM_MAX = 1.0

#: Relative move deltas are clamped to the same +-1.0 span per axis.
RELATIVE_MIN = -1.0
RELATIVE_MAX = 1.0

#: Seconds to wait for ONVIF SOAP calls before giving up.
ONVIF_TIMEOUT_S = 5.0

#: Seconds to wait for ffmpeg to grab a single frame from the RTSP stream.
SNAPSHOT_TIMEOUT_S = 10.0

#: Downscaled snapshot dimensions (width, height), in pixels.
SCALED_WIDTH = 640
SCALED_HEIGHT = 480

#: Overlay camera model (app/camera/overlay.py): equidistant lens fitted to
#: the 2026-12-29 field measurements (9 floor points, rms 6 px), for 640x480
#: frames. Re-fit with rnk-agent's tools/fit_camera_model.py after changing
#: the camera's height or mount.
OVERLAY_F_PX = 418.0               # px per radian
OVERLAY_HEIGHT_CM = 18.8           # lens above the floor
OVERLAY_EDGE_OFFSET_CM = 7.5       # lens behind the platform's front edge
OVERLAY_TILT_LEVEL = -0.507        # tilt at which the camera looks level
OVERLAY_TILT_DEG_PER_UNIT = 56.0
OVERLAY_PAN_DEG_PER_UNIT = 180.0
OVERLAY_DISTANCE_LINES_CM = (25, 50, 100, 200)
