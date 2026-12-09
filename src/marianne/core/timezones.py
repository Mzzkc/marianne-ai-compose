"""Provider reset clock declarations shared by profile validation and parsing."""

import re
from datetime import timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo


def resolve_reset_timezone(value: str) -> tzinfo:
    """Resolve an IANA name or a strict signed HH:MM offset; never host local."""
    match = re.fullmatch(r"([+-])(\d{2}):(\d{2})", value)
    if match:
        hours, minutes = int(match[2]), int(match[3])
        if hours > 23 or minutes > 59:
            raise ValueError(f"Invalid reset timezone offset: {value!r}")
        delta = timedelta(hours=hours, minutes=minutes)
        return timezone(delta if match[1] == "+" else -delta)
    try:
        return ZoneInfo(value)
    except (KeyError, ValueError, OSError) as exc:
        raise ValueError(f"Unknown reset timezone: {value!r}") from exc
