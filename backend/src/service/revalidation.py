"""Helpers for re-checking a cached space context against storage.

Two small pieces, both free of I/O:

* ``resolve_revalidate_seconds`` combines the two interval settings into one number.
* ``RevalidationGate`` lets one thread per space run the storage check at a time and keeps
  a storage outage from filling the log.
"""

import math
import threading

from ..core.logging_utils import get_logger

logger = get_logger(__name__)

DEFAULT_REVALIDATE_SECONDS = 30.0


def _as_seconds(value: object, unit_seconds: float, name: str) -> float | None:
    """``value`` in seconds, or None when it is not a finite, non-negative number."""
    try:
        seconds = float(value) * unit_seconds  # type: ignore[arg-type]
    except (TypeError, ValueError):
        seconds = math.nan
    if not math.isfinite(seconds) or seconds < 0:
        logger.warning(f"Ignoring invalid {name}={value!r}")
        return None
    return seconds


def resolve_revalidate_seconds(hours: object, seconds: object) -> float:
    """Seconds between storage checks for a cached context; 0 disables the check.

    ``hours`` is ``source_cache.refresh_check_ttl_hours`` and ``seconds`` is
    ``service.context_revalidate_seconds``. 0 in either setting disables the check.
    Otherwise the shorter interval wins. An invalid value is ignored with a warning
    and the default of 30 seconds stands in for it.
    """
    from_hours = _as_seconds(hours, 3600.0, "source_cache.refresh_check_ttl_hours")
    from_seconds = _as_seconds(seconds, 1.0, "service.context_revalidate_seconds")
    if from_hours is None:
        from_hours = DEFAULT_REVALIDATE_SECONDS
    if from_seconds is None:
        from_seconds = DEFAULT_REVALIDATE_SECONDS
    if from_hours == 0 or from_seconds == 0:
        return 0.0
    return min(from_hours, from_seconds)


class RevalidationGate:
    """Allows one in-flight storage check per key, and one warning per outage."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._in_flight: set[str] = set()
        self._failing: set[str] = set()

    def claim(self, key: str) -> bool:
        """True if the caller should run the check; False while another thread is."""
        with self._lock:
            if key in self._in_flight:
                return False
            self._in_flight.add(key)
            return True

    def release(self, key: str) -> None:
        with self._lock:
            self._in_flight.discard(key)

    def warn_once(self, key: str, message: str) -> None:
        """Log ``message`` as a warning unless ``key`` is already known to be failing."""
        with self._lock:
            first = key not in self._failing
            self._failing.add(key)
        if first:
            logger.warning(message)

    def recovered(self, key: str) -> None:
        """A check succeeded, so the next failure is worth a warning again."""
        with self._lock:
            self._failing.discard(key)
