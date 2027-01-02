"""Tests for the /rnk/audio HTTP API."""

import io

from app import create_app
from app.audio import constants
from tests.conftest import FakeMotorDriver


def test_play_reads_upload_and_calls_player(client, fake_audio_player):
    resp = client.post(
        "/rnk/audio/play",
        data={"audio": (io.BytesIO(b"fake-wav-bytes"), "sound.wav")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "playing", "bytes": len(b"fake-wav-bytes")}
    assert fake_audio_player.calls == [(b"fake-wav-bytes", 1.0)]


def test_play_accepts_volume_field(client, fake_audio_player):
    resp = client.post(
        "/rnk/audio/play",
        data={
            "audio": (io.BytesIO(b"fake-wav-bytes"), "sound.wav"),
            "volume": "0.5",
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    assert fake_audio_player.calls == [(b"fake-wav-bytes", 0.5)]


def test_play_rejects_invalid_volume(client, fake_audio_player):
    resp = client.post(
        "/rnk/audio/play",
        data={
            "audio": (io.BytesIO(b"fake-wav-bytes"), "sound.wav"),
            "volume": "not-a-number",
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "error" in resp.get_json()
    assert fake_audio_player.calls == []


def test_play_rejects_out_of_range_volume(client, fake_audio_player):
    resp = client.post(
        "/rnk/audio/play",
        data={
            "audio": (io.BytesIO(b"fake-wav-bytes"), "sound.wav"),
            "volume": "10",
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "error" in resp.get_json()
    assert fake_audio_player.calls == []


def test_play_missing_file_field_returns_400(client):
    resp = client.post("/rnk/audio/play", data={}, content_type="multipart/form-data")
    assert resp.status_code == 400
    assert "error" in resp.get_json()


def test_play_empty_file_returns_400(client):
    resp = client.post(
        "/rnk/audio/play",
        data={"audio": (io.BytesIO(b""), "sound.wav")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "error" in resp.get_json()


def test_play_oversized_file_returns_413(client, monkeypatch):
    monkeypatch.setattr(constants, "MAX_AUDIO_BYTES", 4)
    resp = client.post(
        "/rnk/audio/play",
        data={"audio": (io.BytesIO(b"too-large"), "sound.wav")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 413
    assert "error" in resp.get_json()


def test_play_propagates_playback_errors(client, monkeypatch):
    from app.audio.player import PlaybackError

    def boom(data, volume=1.0):
        raise PlaybackError("aplay is not installed")

    client.application.extensions["audio_player"] = boom
    resp = client.post(
        "/rnk/audio/play",
        data={"audio": (io.BytesIO(b"data"), "sound.wav")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 502
    assert resp.get_json() == {"error": "aplay is not installed"}


def test_play_returns_503_when_unconfigured():
    # audio_player defaults to the real ffmpeg/aplay pipeline unless
    # explicitly overridden; pass None to simulate "not configured".
    app = create_app(driver=FakeMotorDriver(), audio_player=None)
    app.extensions["audio_player"] = None
    app.extensions["scheduler"].start()
    try:
        app.config["TESTING"] = True
        client = app.test_client()
        resp = client.post(
            "/rnk/audio/play",
            data={"audio": (io.BytesIO(b"data"), "sound.wav")},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 503
    finally:
        app.extensions["scheduler"].shutdown()


# --- output routing -------------------------------------------------------

import subprocess

from app.audio import output, player

_BT_INSPECT = """id 83, type PipeWire:Interface:Node
    api.bluez5.address = "30:21:A9:11:9C:E9"
    api.bluez5.codec = "sbc"
    api.bluez5.profile = "a2dp-sink"
    device.api = "bluez5"
  * media.class = "Audio/Sink"
  * node.description = "Mini BT speaker"
  * node.name = "bluez_output.30_21_A9_11_9C_E9.1"
"""

_BUILTIN_INSPECT = """id 56, type PipeWire:Interface:Node
    device.api = "alsa"
  * node.description = "Built-in Audio Stereo"
  * node.name = "alsa_output.platform-bcm2835_audio.stereo-fallback"
"""


def test_describe_bluetooth_sink():
    info = output.describe(output.parse_inspect(_BT_INSPECT))
    assert info == {
        "name": "Mini BT speaker",
        "node": "bluez_output.30_21_A9_11_9C_E9.1",
        "bluetooth": True,
        "profile": "a2dp-sink",
        "codec": "sbc",
        "address": "30:21:A9:11:9C:E9",
    }


def test_describe_builtin_sink():
    info = output.describe(output.parse_inspect(_BUILTIN_INSPECT))
    assert info["bluetooth"] is False
    assert info["name"] == "Built-in Audio Stereo"
    assert "profile" not in info


def test_output_endpoint_reports_default_sink(client, monkeypatch):
    def fake_run(cmd, **kwargs):
        assert cmd == ["wpctl", "inspect", "@DEFAULT_AUDIO_SINK@"]
        return subprocess.CompletedProcess(cmd, 0, stdout=_BT_INSPECT, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    resp = client.get("/rnk/audio/output")
    assert resp.status_code == 200
    assert resp.get_json()["bluetooth"] is True


def test_output_endpoint_503_when_wpctl_missing(client, monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError("wpctl")

    monkeypatch.setattr(subprocess, "run", boom)
    resp = client.get("/rnk/audio/output")
    assert resp.status_code == 503
    assert "wpctl" in resp.get_json()["error"]


def test_player_env_fills_runtime_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(player.os, "getuid", lambda: 4242)
    real_isdir = player.os.path.isdir
    monkeypatch.setattr(
        player.os.path, "isdir", lambda p: p == "/run/user/4242" or real_isdir(p)
    )
    assert player.player_env()["XDG_RUNTIME_DIR"] == "/run/user/4242"


def test_player_env_keeps_existing_runtime_dir(monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/custom/run")
    assert player.player_env()["XDG_RUNTIME_DIR"] == "/custom/run"


def test_audio_filter_puts_quiet_noise_before_the_sound():
    graph = player.audio_filter(1.5, lead_in_s=0.8, noise=0.005)
    assert "anoisesrc=d=0.8:c=pink" in graph and ":a=0.005" in graph
    assert "volume=1.5" in graph
    assert graph.endswith("[lead][snd]concat=n=2:v=0:a=1[out]")


def test_audio_filter_silent_lead_in_and_none():
    assert "anullsrc" in player.audio_filter(1.0, lead_in_s=0.5, noise=0)
    assert player.audio_filter(1.0, lead_in_s=0).endswith("volume=1.0[out]")


# -- speaker test sound ---------------------------------------------------------


def test_test_tone_starts_and_stops(client, fake_test_tone):
    assert client.get("/rnk/audio/test").get_json() == {"playing": False}

    resp = client.post("/rnk/audio/test", json={"playing": True})
    assert resp.status_code == 200 and resp.get_json() == {"playing": True}
    assert client.get("/rnk/audio/test").get_json() == {"playing": True}

    # starting again while playing doesn't start a second one
    client.post("/rnk/audio/test", json={"playing": True})
    assert len(fake_test_tone.spawned) == 1

    resp = client.post("/rnk/audio/test", json={"playing": False})
    assert resp.get_json() == {"playing": False}
    assert all(p.returncode == -9 for p in fake_test_tone.spawned[0])


def test_test_tone_rejects_bad_body(client):
    for body in ({}, {"playing": "yes"}, None):
        resp = client.post("/rnk/audio/test", json=body)
        assert resp.status_code == 400


def test_test_tone_stops_by_itself():
    import time

    from app.audio.test_tone import TestTone
    from tests.conftest import FakeProc

    procs = [FakeProc(), FakeProc()]
    tone = TestTone(spawn=lambda: procs, max_s=0.1)
    tone.start()
    assert tone.playing
    time.sleep(0.4)
    assert not tone.playing
    assert all(p.returncode == -9 for p in procs)


def test_test_tone_reports_stopped_when_player_dies(fake_test_tone):
    fake_test_tone.start()
    fake_test_tone.spawned[0][1].returncode = 1  # aplay exited (e.g. output gone)
    assert not fake_test_tone.playing
    fake_test_tone.start()  # can start again
    assert len(fake_test_tone.spawned) == 2
    fake_test_tone.stop()
