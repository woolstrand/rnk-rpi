"""Keep a Bluetooth speaker connected.

Speakers drop the link now and then while staying on (seen with the
Panasonic SC-NA30: "Failure in Bluetooth audio transport", then nothing
reconnected it). Playback then silently goes to the built-in output,
which has nothing attached. This background thread checks the default
output every ``interval_s``; when it isn't a Bluetooth speaker, it tries
to connect the paired, trusted audio sinks, the one last seen connected
first.
"""

from __future__ import annotations

import logging
import re
import subprocess
import threading
import time
from typing import Callable, Optional

from . import output

log = logging.getLogger(__name__)

CHECK_INTERVAL_S = 15.0
CONNECT_TIMEOUT_S = 10
#: while nothing can be connected, log a failure at most this often
QUIET_S = 300.0

_MAC_RE = re.compile(r"^Device ([0-9A-F:]{17}) ", re.MULTILINE)


def _run(args: list[str], timeout: float) -> str:
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return result.stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def trusted_speakers() -> list[str]:
    """MACs of paired, trusted devices that accept audio (A2DP sink)."""
    macs = _MAC_RE.findall(_run(["bluetoothctl", "devices", "Trusted"], 5))
    return [m for m in macs if "Audio Sink" in _run(["bluetoothctl", "info", m], 5)]


def connect(mac: str) -> None:
    _run(["bluetoothctl", "--timeout", str(CONNECT_TIMEOUT_S), "connect", mac],
         CONNECT_TIMEOUT_S + 5)


class BluetoothKeeper:
    def __init__(
        self,
        current_output: Callable[[], dict] = output.default_output,
        speakers: Callable[[], list[str]] = trusted_speakers,
        connect: Callable[[str], None] = connect,
        interval_s: float = CHECK_INTERVAL_S,
        settle_s: float = 3.0,
    ):
        self._output = current_output
        self._speakers = speakers
        self._connect = connect
        self._interval_s = interval_s
        self._settle_s = settle_s
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.last_address: Optional[str] = None
        self._last_fail_log = 0.0

    def start(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="rnk-bt-keeper", daemon=True)
            self._thread.start()

    def shutdown(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self._interval_s):
            try:
                self.check_once()
            except Exception:  # noqa: BLE001 - keep checking
                log.exception("bluetooth keeper check failed")

    def _bluetooth_now(self) -> Optional[dict]:
        try:
            out = self._output()
        except output.OutputQueryError:
            return None
        return out if out.get("bluetooth") else None

    def check_once(self) -> bool:
        """One check; returns whether a Bluetooth speaker is the output."""
        out = self._bluetooth_now()
        if out is not None:
            self.last_address = out.get("address") or self.last_address
            return True
        candidates = self._speakers()
        if self.last_address in candidates:
            candidates.remove(self.last_address)
            candidates.insert(0, self.last_address)
        for mac in candidates:
            self._connect(mac)
            time.sleep(self._settle_s)  # let WirePlumber create the sink
            out = self._bluetooth_now()
            if out is not None:
                self.last_address = out.get("address") or mac
                log.info("bluetooth speaker reconnected: %s (%s)", out.get("name"), mac)
                return True
        now = time.monotonic()
        if candidates and now - self._last_fail_log > QUIET_S:
            self._last_fail_log = now
            log.warning("no bluetooth speaker: could not connect %s", ", ".join(candidates))
        return False
