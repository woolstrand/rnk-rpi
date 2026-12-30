"""Distance/direction overlay: geometry, rendering and endpoints."""

import io

import pytest

from app.camera import overlay

M = overlay.DEFAULT_MODEL


def test_level_camera_puts_far_lines_near_the_horizon():
    g = overlay.geometry(0.0, M.tilt_level)
    rows = {l["distance_cm"]: l["y"] for l in g["floor_lines"]}
    # nearer floor is lower in the picture
    assert rows[200] < rows[100] < rows[50]
    # the horizon is the image centre when level; 200 cm sits just below it
    assert 0.5 < rows[200] < 0.6
    assert g["pitch_deg"] == pytest.approx(0.0)
    assert g["caption"] == "looking ahead, level"


def test_floor_row_matches_the_agent_model():
    # same numbers rnk-agent's vision.CameraModel produced (row 334 of 480
    # for 50 cm at tilt -0.6), so moving the model to the Pi changes nothing
    assert M.floor_row(50, -0.6) == pytest.approx(334.0, abs=1.0)


def test_ahead_line_is_centred_at_pan_zero():
    g = overlay.geometry(0.0, -0.5)
    assert g["ahead_x"] == pytest.approx(0.5)
    zero = [t for t in g["scale"] if t["deg"] == 0]
    assert zero and zero[0]["x"] == pytest.approx(0.5) and zero[0]["label"] == "0"


def test_positive_pan_looks_left():
    # pan is the API's: positive = left, 1.0 = 180 deg
    g = overlay.geometry(0.25, -0.5)
    assert g["yaw_deg"] == pytest.approx(-45.0)
    assert g["caption"].startswith("looking 45 deg left")
    # body axis is off to the right of the frame
    assert g["ahead_x"] is None
    labels = [t["deg"] for t in g["scale"] if t["major"]]
    assert -30 in labels and -60 in labels


def test_floor_lines_hidden_when_looking_sideways():
    assert overlay.geometry(0.5, -0.8)["floor_lines"] == []


def test_scale_labels_wrap_behind():
    g = overlay.geometry(1.0, -0.5)  # looking straight back
    degs = {t["deg"] for t in g["scale"] if t["major"]}
    assert 180 in degs or -180 in degs
    assert all(-180 <= d <= 180 for d in degs)


def _jpeg(w=640, h=480):
    Image = pytest.importorskip("PIL.Image")
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (90, 90, 90)).save(buf, format="JPEG")
    return buf.getvalue()


@pytest.mark.parametrize("size", [(640, 480), (1920, 1080)])
def test_draw_returns_a_changed_jpeg_of_the_same_size(size):
    Image = pytest.importorskip("PIL.Image")
    src = _jpeg(*size)
    out = overlay.draw(src, overlay.geometry(0.0, -0.6))
    img = Image.open(io.BytesIO(out))
    assert img.size == size and out != src


def test_draw_rejects_garbage():
    pytest.importorskip("PIL.Image")
    with pytest.raises(overlay.OverlayUnavailable):
        overlay.draw(b"not a jpeg", overlay.geometry(0.0, 0.0))


# --- endpoints --------------------------------------------------------------

def test_overlay_endpoint_uses_current_position(client, fake_ptz):
    fake_ptz.absolute_move(0.25, -0.5)
    g = client.get("/rnk/camera/overlay").get_json()
    assert g["pan"] == 0.25 and g["tilt"] == -0.5
    assert g["yaw_deg"] == pytest.approx(-45.0)


def test_overlay_endpoint_accepts_explicit_position(client):
    g = client.get("/rnk/camera/overlay?pan=0&tilt=-0.507").get_json()
    assert g["caption"] == "looking ahead, level"


def test_overlay_endpoint_rejects_half_a_position(client):
    assert client.get("/rnk/camera/overlay?pan=0").status_code == 400


def test_overlay_endpoint_is_body_relative(client, fake_ptz, monkeypatch):
    monkeypatch.setenv("CAMERA_PAN_ZERO", "0.053")
    fake_ptz.absolute_move(0.053, -0.5)  # camera's own pan: body-forward
    assert client.get("/rnk/camera/overlay").get_json()["ahead_x"] == pytest.approx(0.5)


def test_snapshot_without_overlay_is_untouched(client, fake_snapshot):
    resp = client.get("/rnk/camera/snapshot")
    assert "X-Overlay" not in resp.headers
    assert resp.data == b"\xff\xd8\xff\xd9"


def test_snapshot_overlay_drawn(client, fake_ptz, fake_snapshot):
    pytest.importorskip("PIL.Image")
    frame = _jpeg()
    fake_snapshot.frame = frame
    fake_ptz.absolute_move(0.0, -0.6)
    resp = client.get("/rnk/camera/snapshot?scaled=true&overlay=true")
    assert resp.status_code == 200
    assert resp.headers["X-Overlay"] == "drawn"
    assert resp.headers["X-Camera-Tilt"] == "-0.6000"
    assert resp.data != frame


def test_snapshot_overlay_unavailable_serves_plain_frame(client, fake_ptz, fake_snapshot):
    # the fake frame is not decodable: overlay can't be drawn
    resp = client.get("/rnk/camera/snapshot?overlay=true")
    assert resp.status_code == 200
    assert resp.headers["X-Overlay"] == "unavailable"
    assert resp.data == b"\xff\xd8\xff\xd9"


def test_overlay_endpoint_custom_lines(client):
    g = client.get("/rnk/camera/overlay?pan=0&tilt=-0.85&lines=10,30,60").get_json()
    assert [l["distance_cm"] for l in g["floor_lines"]] == [10, 30, 60]
    assert g["floor_lines"][0]["label"] == "10 cm"


@pytest.mark.parametrize("lines", ["a,b", "0", "-5", ",".join(["10"] * 51)])
def test_overlay_endpoint_rejects_bad_lines(client, lines):
    assert client.get(f"/rnk/camera/overlay?pan=0&tilt=0&lines={lines}").status_code == 400
