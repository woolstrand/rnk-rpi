"""Learned per-wheel coast compensation.

After its PWM is cut, each wheel keeps turning a few ticks (momentum),
and not equally: forward, the left wheel coasts more, backward the right
one does. Equal cut-offs therefore end with unequal wheel travel, which is
the few-degree drift of straight moves and the overshoot of rotations.

The scheduler measures each wheel's coast after every completed command
(final ticks minus the tick at which it was cut off) and keeps an
exponential moving average per (command kind, wheel, wheel direction). The
next command cuts each wheel that many ticks before the target, so that it
coasts to rest on the target.
"""

import json
import logging
import threading
from pathlib import Path
from typing import Dict, Optional

from . import constants

log = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _key(kind: str, side: str, direction: int) -> str:
    return f"{kind}:{side}:{'fwd' if direction > 0 else 'rev'}"


class CoastCompensator:
    def __init__(self, state_file: Optional[str] = None):
        if state_file is None:
            state_file = constants.COAST_STATE_FILE
        self._path: Optional[Path] = None
        if state_file:
            path = Path(state_file)
            self._path = path if path.is_absolute() else REPO_ROOT / path
        self._lock = threading.Lock()
        self._coast: Dict[str, float] = {}
        self._load()

    def _load(self) -> None:
        if self._path is None or not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text())
            self._coast = {str(k): float(v) for k, v in data.items()}
            log.info("loaded coast compensation: %s", self._coast)
        except (OSError, ValueError, TypeError, AttributeError):
            log.exception("ignoring unreadable coast state %s", self._path)

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._coast, indent=1, sort_keys=True))
            tmp.replace(self._path)
        except OSError:
            log.exception("could not save coast state to %s", self._path)

    def limits(self, kind: str, target: int, directions: Dict[str, int]) -> Dict[str, int]:
        """Per-wheel cut-off ticks for a command of ``target`` ticks."""
        if not constants.COAST_COMPENSATION:
            return {side: target for side in directions}
        cap = min(constants.COAST_MAX_TICKS, target // 2)
        with self._lock:
            return {
                side: target - min(cap, max(0, round(self._coast.get(_key(kind, side, d), 0.0))))
                for side, d in directions.items()
            }

    def update(
        self,
        kind: str,
        directions: Dict[str, int],
        limits: Dict[str, int],
        final_ticks: Dict[str, int],
        exclude=(),
    ) -> None:
        """Record the coast of a completed command: ticks past each limit."""
        if not constants.COAST_COMPENSATION:
            return
        alpha = constants.COAST_EMA_ALPHA
        with self._lock:
            for side, d in directions.items():
                if side in exclude:
                    continue
                coast = final_ticks[side] - limits[side]
                if coast < 0:  # never reached its cut-off (stalled short)
                    continue
                coast = min(coast, constants.COAST_MAX_TICKS)
                key = _key(kind, side, d)
                old = self._coast.get(key)
                self._coast[key] = coast if old is None else old + alpha * (coast - old)
            self._save()

    def snapshot(self) -> Dict[str, float]:
        with self._lock:
            return {k: round(v, 1) for k, v in self._coast.items()}

    def reset(self) -> None:
        with self._lock:
            self._coast = {}
            self._save()
