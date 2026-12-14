"""UTC capture time rules shared by telemetry producers and consumers."""
from datetime import datetime, timezone
from typing import Any

from core.models import TelemetryFrame


def telemetry_timeout(manifest: dict[str, Any], default: float | None = 5.0) -> float | None:
    value = manifest.get("telemetry_timeout_sec")
    return float(value) if type(value) in (int, float) and 0 < value <= 3600 else default


def frame_age_sec(frame: TelemetryFrame | str | None, *, now: datetime | None = None) -> float | None:
    timestamp = frame.timestamp if isinstance(frame, TelemetryFrame) else frame
    if not isinstance(timestamp, str):
        return None
    try:
        captured = datetime.fromisoformat(timestamp)  # Python 3.11+ accepts UTC Z and numeric offsets.
        if captured.utcoffset() is None:
            return None
        return ((now or datetime.now(timezone.utc)) - captured).total_seconds()
    except (ValueError, TypeError, OverflowError):
        return None


def is_frame_fresh(frame: TelemetryFrame | str | None, timeout_sec: float, *, now: datetime | None = None) -> bool:
    age = frame_age_sec(frame, now=now)
    return age is not None and -2 <= age <= timeout_sec
