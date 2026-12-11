"""Calling hours: a number goes into a dialer queue only while the lead may be rung.

A Power Dialer queue rings whatever is in it as soon as the rep presses start, and the rep
works in the rep's own time zone. A lead in another zone gets rung at 7:00 or 22:00 their
time unless the queue only holds numbers whose local time is inside the calling window
right now. So the gate runs at plan time (every tick): outside the window a task is
`held` with a reason and any lab entry of it is removed; the next tick inside the window
adds it again (the phone-map row stays, so a late disposition still joins back).

The lead's time zone is, in this order:
1. an explicit IANA zone on the lead (`Lead.timezone`, e.g. from enrichment or the CRM);
2. the phone's country code, **only** for countries where every number is in one UTC
   offset all year;
3. otherwise unknown -> the task is held as `timezone_unknown`, never guessed. +1 (US /
   Canada / Caribbean), +7, +52, +55, +61, +62, +64 (Chatham), +34 (Canaries), +351
   (Azores) span several offsets and are not in the table.

`COUNTRY_ZONES` was derived from libphonenumber's prefix -> time-zone data (Python
`phonenumbers` 9.0.45, `phonenumbers/tzdata/data0.py`, read 2026-12-11): a country code is
listed only if all of its prefixes map to zones with identical UTC offsets at 3-hour steps
through 2026. Legacy names in that data are written as their canonical zones
(`Asia/Calcutta` -> `Asia/Kolkata`, `America/Buenos_Aires` ->
`America/Argentina/Buenos_Aires`). Which hours are lawful where is the operator's
decision; the default window is a business-hours default, not legal advice.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

COUNTRY_ZONES: dict[str, str] = {
    "20": "Africa/Cairo",
    "27": "Africa/Johannesburg",
    "30": "Europe/Athens",
    "31": "Europe/Amsterdam",
    "32": "Europe/Brussels",
    "33": "Europe/Paris",
    "36": "Europe/Budapest",
    "39": "Europe/Rome",
    "40": "Europe/Bucharest",
    "41": "Europe/Zurich",
    "43": "Europe/Vienna",
    "44": "Europe/London",
    "45": "Europe/Copenhagen",
    "46": "Europe/Stockholm",
    "47": "Europe/Oslo",
    "48": "Europe/Warsaw",
    "49": "Europe/Berlin",
    "51": "America/Lima",
    "54": "America/Argentina/Buenos_Aires",
    "57": "America/Bogota",
    "63": "Asia/Manila",
    "65": "Asia/Singapore",
    "66": "Asia/Bangkok",
    "81": "Asia/Tokyo",
    "82": "Asia/Seoul",
    "84": "Asia/Ho_Chi_Minh",
    "86": "Asia/Shanghai",
    "90": "Europe/Istanbul",
    "91": "Asia/Kolkata",
    "92": "Asia/Karachi",
    "234": "Africa/Lagos",
    "254": "Africa/Nairobi",
    "352": "Europe/Luxembourg",
    "353": "Europe/Dublin",
    "354": "Atlantic/Reykjavik",
    "358": "Europe/Helsinki",
    "359": "Europe/Sofia",
    "370": "Europe/Vilnius",
    "371": "Europe/Riga",
    "372": "Europe/Tallinn",
    "380": "Europe/Kyiv",
    "420": "Europe/Prague",
    "421": "Europe/Bratislava",
    "852": "Asia/Hong_Kong",
    "886": "Asia/Taipei",
    "966": "Asia/Riyadh",
    "971": "Asia/Dubai",
    "972": "Asia/Jerusalem",
}

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
TIMEZONE_UNKNOWN = "timezone_unknown"
OUTSIDE_HOURS = "outside_calling_hours"


def zone(name: str | None) -> ZoneInfo | None:
    """An IANA zone, or `None` for a blank or unknown name (never UTC by default)."""
    if not name or not name.strip():
        return None
    try:
        return ZoneInfo(name.strip())
    except (ZoneInfoNotFoundError, ValueError):
        return None


def phone_zone(phone: str) -> ZoneInfo | None:
    """The zone of an E.164 number whose country has one UTC offset, else `None`."""
    digits = phone.removeprefix("+")
    for n in (1, 2, 3):
        name = COUNTRY_ZONES.get(digits[:n])
        if name:
            return ZoneInfo(name)
    return None


def lead_zone(phone: str, timezone: str | None) -> ZoneInfo | None:
    """Explicit zone first; a set but unknown name is `None`, not the phone's zone, so a
    typo is reported instead of silently replaced."""
    if timezone is not None and timezone.strip():
        return zone(timezone)
    return phone_zone(phone)


@dataclass(frozen=True)
class CallingHours:
    """Local-time window on given weekdays (`days`: 0 = Monday). `end` is exclusive."""

    start: time = time(9, 0)
    end: time = time(18, 0)
    days: tuple[int, ...] = (0, 1, 2, 3, 4)

    def __post_init__(self) -> None:
        if not self.start < self.end:
            raise ValueError("calling window start must be before its end")
        if not self.days or any(d not in range(7) for d in self.days):
            raise ValueError("days must be weekday numbers 0 (Mon) .. 6 (Sun)")

    def hold_reason(self, phone: str, timezone: str | None, as_of: datetime) -> str | None:
        """`None` when the number may be queued now, else why it is held."""
        if as_of.tzinfo is None or as_of.utcoffset() is None:
            raise ValueError("as_of must be timezone-aware")
        tz = lead_zone(phone, timezone)
        if tz is None:
            return TIMEZONE_UNKNOWN
        local = as_of.astimezone(tz)
        if local.weekday() not in self.days or not self.start <= local.time() < self.end:
            return OUTSIDE_HOURS
        return None

    @classmethod
    def parse(cls, spec: str) -> CallingHours:
        """`"mon-fri 09:00-18:00"` or `"mon,wed,fri 10:00-16:30"`."""
        try:
            days_part, hours_part = spec.strip().lower().split()
            start, end = (time.fromisoformat(p) for p in hours_part.split("-"))
            days = _days(days_part.split(","))
        except ValueError as exc:
            raise ValueError(f"calling hours {spec!r}: expected 'mon-fri 09:00-18:00'") from exc
        return cls(start, end, days)


def _days(parts: Iterable[str]) -> tuple[int, ...]:
    out: list[int] = []
    for part in parts:
        first, _, last = part.partition("-")
        a, b = DAYS.index(first), DAYS.index(last or first)
        if b < a:
            raise ValueError("day range must run forward")
        out.extend(range(a, b + 1))
    return tuple(sorted(set(out)))


__all__ = [
    "COUNTRY_ZONES",
    "OUTSIDE_HOURS",
    "TIMEZONE_UNKNOWN",
    "CallingHours",
    "lead_zone",
    "phone_zone",
]
