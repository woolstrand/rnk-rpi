"""Which output playback currently goes to (PipeWire's default sink).

Playback (``player.py``) uses ALSA's default device, which on a PipeWire
system is PipeWire's default sink: the Bluetooth speaker when it is
connected, otherwise the built-in output. ``default_output()`` asks
WirePlumber (``wpctl``) which sink that is, so clients can tell whether
speech will come out of the Bluetooth speaker.
"""

import re
import subprocess

from .player import player_env

WPCTL_TIMEOUT_S = 5

_PROP_RE = re.compile(r'^\s*\*?\s*([\w.\-]+)\s*=\s*"(.*)"\s*$')


class OutputQueryError(RuntimeError):
    """Raised when the default output can't be determined."""


def parse_inspect(text: str) -> dict[str, str]:
    """Parse ``wpctl inspect`` output into a ``{property: value}`` dict."""
    props = {}
    for line in text.splitlines():
        match = _PROP_RE.match(line)
        if match:
            props[match.group(1)] = match.group(2)
    return props


def describe(props: dict[str, str]) -> dict:
    """Reduce sink properties to the fields clients care about."""
    bluetooth = props.get("device.api") == "bluez5" or props.get(
        "node.name", ""
    ).startswith("bluez_output")
    result = {
        "name": props.get("node.description") or props.get("node.nick") or props.get("node.name"),
        "node": props.get("node.name"),
        "bluetooth": bluetooth,
    }
    if bluetooth:
        result["profile"] = props.get("api.bluez5.profile")
        result["codec"] = props.get("api.bluez5.codec")
        result["address"] = props.get("api.bluez5.address")
    return result


def default_output() -> dict:
    """Describe PipeWire's default sink.

    Raises:
        OutputQueryError: wpctl is missing, fails or times out.
    """
    try:
        proc = subprocess.run(
            ["wpctl", "inspect", "@DEFAULT_AUDIO_SINK@"],
            capture_output=True,
            text=True,
            timeout=WPCTL_TIMEOUT_S,
            env=player_env(),
        )
    except FileNotFoundError as exc:
        raise OutputQueryError("wpctl is not installed (no PipeWire/WirePlumber)") from exc
    except subprocess.TimeoutExpired as exc:
        raise OutputQueryError("wpctl timed out") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise OutputQueryError(f"wpctl failed: {detail or proc.returncode}")
    return describe(parse_inspect(proc.stdout))
