"""Opening hours and pickup-time rules, evaluated in the restaurant's own timezone."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.models import OperatingHours, Restaurant

DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


@dataclass(frozen=True)
class Window:
    opens: datetime
    closes: datetime

    def contains(self, moment: datetime) -> bool:
        return self.opens <= moment < self.closes


def local_now(restaurant: Restaurant, now: datetime | None = None) -> datetime:
    tz = ZoneInfo(restaurant.timezone)
    return (now or datetime.now(tz)).astimezone(tz)


def _windows_for_day(hours: list[OperatingHours], day: date, tz: ZoneInfo) -> list[Window]:
    windows = []
    for h in hours:
        if h.day_of_week != day.weekday():
            continue
        opens = datetime.combine(day, h.opens_at, tzinfo=tz)
        closes_day = day if h.closes_at > h.opens_at else day + timedelta(days=1)
        closes = datetime.combine(closes_day, h.closes_at, tzinfo=tz)
        windows.append(Window(opens, closes))
    return sorted(windows, key=lambda w: w.opens)


def windows_around(restaurant: Restaurant, moment: datetime) -> list[Window]:
    """Windows starting yesterday (may cross midnight), today and tomorrow."""
    tz = ZoneInfo(restaurant.timezone)
    local = moment.astimezone(tz)
    out: list[Window] = []
    for offset in (-1, 0, 1):
        out.extend(_windows_for_day(restaurant.hours, local.date() + timedelta(days=offset), tz))
    return out


def current_window(restaurant: Restaurant, now: datetime | None = None) -> Window | None:
    moment = local_now(restaurant, now)
    return next((w for w in windows_around(restaurant, moment) if w.contains(moment)), None)


def is_paused(restaurant: Restaurant, now: datetime | None = None) -> bool:
    moment = local_now(restaurant, now)
    return bool(restaurant.paused_until and restaurant.paused_until > moment)


def is_open(restaurant: Restaurant, now: datetime | None = None) -> bool:
    return current_window(restaurant, now) is not None


def can_take_orders(restaurant: Restaurant, now: datetime | None = None) -> bool:
    return restaurant.is_accepting_orders and not is_paused(restaurant, now) and is_open(restaurant, now)


def next_opening(restaurant: Restaurant, now: datetime | None = None) -> datetime | None:
    moment = local_now(restaurant, now)
    tz = ZoneInfo(restaurant.timezone)
    for offset in range(0, 8):
        for w in _windows_for_day(restaurant.hours, moment.date() + timedelta(days=offset), tz):
            if w.opens > moment:
                return w.opens
    return None


def earliest_pickup(restaurant: Restaurant, now: datetime | None = None) -> datetime:
    return local_now(restaurant, now) + timedelta(minutes=restaurant.prep_time_minutes)


def validate_pickup_time(restaurant: Restaurant, requested: datetime, now: datetime | None = None) -> str | None:
    """Return an error message, or None when the pickup time is acceptable.

    MVP rule: pickup today (within the current or a later window), no earlier than now plus
    prep time, and before closing.
    """
    moment = local_now(restaurant, now)
    requested = requested.astimezone(ZoneInfo(restaurant.timezone))
    earliest = earliest_pickup(restaurant, moment)
    if requested < earliest - timedelta(minutes=1):
        return f"The earliest pickup time is {format_time(earliest)}."
    if requested.date() != moment.date() and requested - moment > timedelta(hours=12):
        return "We can only take orders for pickup today."
    if not any(w.contains(requested) for w in windows_around(restaurant, moment)):
        return "That time is outside our opening hours."
    return None


def parse_local_time(restaurant: Restaurant, value: str, now: datetime | None = None) -> datetime:
    """Parse "19:30" / "7:30 pm" / ISO-8601 into an aware datetime today in the restaurant's tz."""
    tz = ZoneInfo(restaurant.timezone)
    value = value.strip()
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.replace(tzinfo=tz) if parsed.tzinfo is None else parsed.astimezone(tz)
    except ValueError:
        pass
    for fmt in ("%H:%M", "%I:%M %p", "%I:%M%p", "%I %p", "%I%p"):
        try:
            t = datetime.strptime(value.upper(), fmt).time()
            break
        except ValueError:
            continue
    else:
        raise ValueError(f"Unrecognized time: {value!r}")
    return datetime.combine(local_now(restaurant, now).date(), t, tzinfo=tz)


def format_time(moment: datetime) -> str:
    return moment.strftime("%I:%M %p").lstrip("0")


def format_hours(hours: list[OperatingHours]) -> list[str]:
    lines = []
    for day in range(7):
        spans = [h for h in hours if h.day_of_week == day]
        if not spans:
            lines.append(f"{DAY_NAMES[day]}: closed")
            continue
        text = ", ".join(
            f"{format_time(datetime.combine(date.today(), h.opens_at))}"
            f"-{format_time(datetime.combine(date.today(), h.closes_at))}"
            for h in sorted(spans, key=lambda s: s.opens_at)
        )
        lines.append(f"{DAY_NAMES[day]}: {text}")
    return lines


__all__ = [
    "DAY_NAMES",
    "Window",
    "can_take_orders",
    "current_window",
    "earliest_pickup",
    "format_hours",
    "format_time",
    "is_open",
    "is_paused",
    "local_now",
    "next_opening",
    "parse_local_time",
    "time",
    "validate_pickup_time",
]
