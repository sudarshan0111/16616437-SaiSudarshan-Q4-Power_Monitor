"""Time, shift and Time-of-Day tariff helpers. Storage is UTC; reporting is IST (+05:30, no DST)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30), "IST")
UTC = timezone.utc

SHIFTS = ("A", "B", "C")
SHIFT_WINDOWS = {"A": "06:00–14:00", "B": "14:00–22:00", "C": "22:00–06:00"}
SHIFT_LABELS = {
    "A": "A (06:00–14:00)",
    "B": "B (14:00–22:00)",
    "C": "C (22:00–06:00)",
}
TARIFFS = ("peak", "normal", "off_peak")
TARIFF_HOURS = {"peak": "18:00–22:00", "normal": "06:00–18:00", "off_peak": "22:00–06:00"}
TARIFF_LABELS = {"peak": "Peak (18:00–22:00)", "normal": "Normal (06:00–18:00)", "off_peak": "Off-Peak (22:00–06:00)"}
TARIFF_RATES = {"peak": 10.50, "normal": 8.00, "off_peak": 6.00}

# IST local hours at which either a tariff or a shift changes.
_BOUNDARY_HOURS = (6, 14, 18, 22)


def now_utc() -> datetime:
    return datetime.now(UTC)


def fmt_utc(dt: datetime) -> str:
    """Canonical, lexicographically sortable UTC storage string."""
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_dt(value) -> datetime:
    """Parse an ISO-8601 timestamp. Naive timestamps are interpreted as IST. Returns aware UTC."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("timestamp must be a non-empty string")
    raw = value.strip()
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"invalid ISO-8601 timestamp: {value!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    return dt.astimezone(UTC)


def parse_stored(stored: str) -> datetime:
    return datetime.fromisoformat(stored).astimezone(UTC)


def to_ist(dt: datetime) -> datetime:
    return dt.astimezone(IST)


def iso_ist(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(IST).isoformat(timespec="seconds")


def parse_local_date(value: str) -> date:
    return date.fromisoformat(value.strip())


def date_start_utc(d: date) -> datetime:
    """00:00 IST on local date d, as UTC."""
    return datetime.combine(d, time(0, 0), tzinfo=IST).astimezone(UTC)


def date_end_utc_exclusive(d: date) -> datetime:
    return date_start_utc(d + timedelta(days=1))


def tariff_at(local_dt: datetime) -> str:
    h = local_dt.astimezone(IST).hour
    if 18 <= h < 22:
        return "peak"
    if 6 <= h < 18:
        return "normal"
    return "off_peak"


def shift_at(local_dt: datetime) -> tuple[date, str]:
    """Return (attribution_date, shift). Shift C after midnight belongs to the previous date."""
    local = local_dt.astimezone(IST)
    h = local.hour
    d = local.date()
    if 6 <= h < 14:
        return d, "A"
    if 14 <= h < 22:
        return d, "B"
    if h >= 22:
        return d, "C"
    return d - timedelta(days=1), "C"


def _next_boundary_utc(cur_utc: datetime) -> datetime:
    local = cur_utc.astimezone(IST)
    best: datetime | None = None
    for day_offset in (0, 1):
        day = local.date() + timedelta(days=day_offset)
        for hour in _BOUNDARY_HOURS:
            cand = datetime.combine(day, time(hour, 0), tzinfo=IST)
            if cand > local and (best is None or cand < best):
                best = cand
    assert best is not None
    return best.astimezone(UTC)


def split_interval(start_utc: datetime, end_utc: datetime) -> list[dict]:
    """Split [start, end) at every IST tariff/shift boundary.

    Each returned segment: start, end, duration_s, tariff, shift_date (ISO), shift.
    Returns [] when end <= start.
    """
    if end_utc <= start_utc:
        return []
    segments: list[dict] = []
    cur = start_utc
    while cur < end_utc:
        nxt = min(_next_boundary_utc(cur), end_utc)
        local = cur.astimezone(IST)
        shift_date, shift = shift_at(local)
        segments.append(
            {
                "start": cur,
                "end": nxt,
                "duration_s": (nxt - cur).total_seconds(),
                "tariff": tariff_at(local),
                "shift_date": shift_date.isoformat(),
                "shift": shift,
            }
        )
        cur = nxt
    return segments


def week_range(d: date) -> tuple[date, date]:
    """Monday..Sunday (IST calendar dates) of the ISO week containing d."""
    monday = d - timedelta(days=d.weekday())
    return monday, monday + timedelta(days=6)


def iso_week_label(d: date) -> str:
    year, week, _ = d.isocalendar()
    return f"{year}-W{week:02d}"
