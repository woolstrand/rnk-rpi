"""Tests for continuous audio capture + streaming (app/audio/source.py, stream_server.py)."""

import socket
import subprocess
import threading
import time

import pytest

from app.audio.source import AudioSourceError, CameraAudioSource, probe_camera_audio
from app.audio.stream_server import AudioStreamServer


# -- probe_camera_audio -----------------------------------------------------


class _FakeCompletedProcess:
    def __init__(self, returncode=0, stdout=b"", stderr=b""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_probe_raises_when_ffprobe_missing(monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError()

    monkeypatch.setattr(subprocess, "run", boom)
    with pytest.raises(AudioSourceError, match="ffprobe"):
        probe_camera_audio("rtsp://fake")


def test_probe_raises_on_timeout(monkeypatch):
    def boom(*a, **k):
        raise subprocess.TimeoutExpired(cmd="ffprobe", timeout=5)

    monkeypatch.setattr(subprocess, "run", boom)
    with pytest.raises(AudioSourceError, match="timed out"):
        probe_camera_audio("rtsp://fake")


def test_probe_raises_when_no_audio_stream(monkeypatch):
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: _FakeCompletedProcess(returncode=0, stdout=b"")
    )
    with pytest.raises(AudioSourceError, match="no audio track"):
        probe_camera_audio("rtsp://fake")


def test_probe_raises_when_ffprobe_fails(monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: _FakeCompletedProcess(returncode=1, stderr=b"connection refused"),
    )
    with pytest.raises(AudioSourceError, match="could not probe"):
        probe_camera_audio("rtsp://fake")


def test_probe_succeeds_when_audio_stream_present(monkeypatch):
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: _FakeCompletedProcess(returncode=0, stdout=b"audio\n")
    )
    probe_camera_audio("rtsp://fake")  # does not raise


# -- CameraAudioSource -------------------------------------------------------


class _FakePopen:
    """Fakes just enough of subprocess.Popen for CameraAudioSource.frames()."""

    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.stdout = _FakeStdout(self._chunks)
        self.stderr = _FakeStdout([])
        self.returncode = None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = -15

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = -9


class _FakeStdout:
    def __init__(self, chunks):
        self._chunks = chunks
        self._closed = False

    def read(self, n):
        if not self._chunks:
            return b""
        return self._chunks.pop(0)

    def close(self):
        self._closed = True


def test_camera_audio_source_yields_chunks_and_stops_on_eof(monkeypatch):
    fake_proc = _FakePopen([b"\x00\x01" * 10, b"\x02\x03" * 10])
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: fake_proc)

    source = CameraAudioSource("rtsp://fake")
    chunks = list(source.frames())

    assert chunks == [b"\x00\x01" * 10, b"\x02\x03" * 10]
    assert fake_proc.returncode == -15  # terminated by close()


def test_camera_audio_source_raises_when_ffmpeg_missing(monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError()

    monkeypatch.setattr(subprocess, "Popen", boom)
    source = CameraAudioSource("rtsp://fake")
    with pytest.raises(AudioSourceError, match="ffmpeg"):
        list(source.frames())


# -- AudioStreamServer --------------------------------------------------------


class _FakeSource:
    def __init__(self, chunks):
        self._chunks = chunks
        self.closed = False

    def frames(self):
        yield from self._chunks

    def close(self):
        self.closed = True


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_stream_server_sends_captured_frames_to_client():
    port = _free_port()
    fake_source = _FakeSource([b"abcd", b"efgh"])
    server = AudioStreamServer(
        source_factory=lambda: fake_source, host="127.0.0.1", port=port
    )
    server.start()
    try:
        deadline = time.monotonic() + 2
        received = b""
        with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
            sock.settimeout(0.5)
            while len(received) < 8 and time.monotonic() < deadline:
                try:
                    chunk = sock.recv(64)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                received += chunk
        assert received == b"abcdefgh"
    finally:
        server.shutdown()


def test_stream_server_waits_while_prestart_check_fails():
    port = _free_port()

    def failing_check():
        raise AudioSourceError("no audio track")

    server = AudioStreamServer(
        source_factory=lambda: _FakeSource([]),
        prestart_check=failing_check,
        host="127.0.0.1",
        port=port,
        probe_retry_s=0.05,
    )
    server.start()
    time.sleep(0.2)
    with pytest.raises(OSError):
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            pass
    server.shutdown()


def test_stream_server_retries_prestart_check_until_it_passes():
    port = _free_port()
    attempts = []

    def flaky_check():
        attempts.append(1)
        if len(attempts) < 3:
            raise AudioSourceError("camera still booting")

    server = AudioStreamServer(
        source_factory=lambda: _FakeSource([b"ok"]),
        prestart_check=flaky_check,
        host="127.0.0.1",
        port=port,
        probe_retry_s=0.05,
    )
    server.start()
    try:
        deadline = time.monotonic() + 2
        while True:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5) as sock:
                    sock.settimeout(1)
                    assert sock.recv(16) == b"ok"
                break
            except ConnectionRefusedError:
                assert time.monotonic() < deadline, "server never started listening"
                time.sleep(0.05)
        assert len(attempts) == 3
    finally:
        server.shutdown()


class _StalledPopen(_FakePopen):
    """ffmpeg that sends one chunk and then goes quiet until killed."""

    def __init__(self):
        super().__init__([])
        self.killed = threading.Event()
        proc = self

        class _Stdout:
            sent = False

            def read(self, n):
                if not self.sent:
                    self.sent = True
                    return b"\x00\x00"
                proc.killed.wait(5)
                return b""

            def close(self):
                pass

        self.stdout = _Stdout()

    def kill(self):
        self.returncode = -9
        self.killed.set()


def test_camera_audio_source_kills_stalled_ffmpeg(monkeypatch):
    fake_proc = _StalledPopen()
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: fake_proc)

    source = CameraAudioSource("rtsp://fake", stall_timeout_s=0.2)
    started = time.monotonic()
    chunks = list(source.frames())

    assert chunks == [b"\x00\x00"]
    assert fake_proc.killed.is_set()
    assert time.monotonic() - started < 2


def test_camera_audio_source_passes_socket_timeout_to_ffmpeg(monkeypatch):
    seen = {}

    def fake_popen(cmd, **kwargs):
        seen["cmd"] = cmd
        return _FakePopen([])

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    list(CameraAudioSource("rtsp://fake", stall_timeout_s=3).frames())
    cmd = seen["cmd"]
    assert cmd[cmd.index("-timeout") + 1] == "3000000"
    assert cmd.index("-timeout") < cmd.index("-i")
