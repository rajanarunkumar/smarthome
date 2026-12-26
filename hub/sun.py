"""Sunrise and sunset for a place and a date (NOAA's formulas, good to about a minute), without any service."""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone


def sun_time(kind: str, day: date, lat: float, lon: float) -> datetime | None:
    """"sunrise" or "sunset" on this local day, in UTC. None where the sun doesn't rise or set that day."""
    minutes = 720.0 - 4 * lon                                         # solar noon, minutes after 00:00 UTC
    for _ in range(3):                                                # the sun moves a little between noon and the event
        t = (day.toordinal() - 730120.5 + 0.5 + (minutes - 720) / 1440) / 36525     # centuries since 2000-01-01 12:00 UTC
        mean = math.radians((280.46646 + 36000.76983 * t) % 360)
        anom = math.radians(357.52911 + 35999.05029 * t)
        ecc = 0.016708634 - 0.000042037 * t
        centre = (1.914602 - 0.004817 * t) * math.sin(anom) + 0.019993 * math.sin(2 * anom) + 0.000289 * math.sin(3 * anom)
        omega = math.radians(125.04 - 1934.136 * t)
        apparent = mean + math.radians(centre - 0.00569 - 0.00478 * math.sin(omega))
        tilt = math.radians(23.4393 - 0.013 * t + 0.00256 * math.cos(omega))
        decl = math.asin(math.sin(tilt) * math.sin(apparent))
        y = math.tan(tilt / 2) ** 2
        eqt = 4 * math.degrees(y * math.sin(2 * mean) - 2 * ecc * math.sin(anom) + 4 * ecc * y * math.sin(anom) * math.cos(2 * mean)
                               - 0.5 * y * y * math.sin(4 * mean) - 1.25 * ecc * ecc * math.sin(2 * anom))
        cos_h = (math.cos(math.radians(90.833)) / (math.cos(math.radians(lat)) * math.cos(decl))
                 - math.tan(math.radians(lat)) * math.tan(decl))
        if not -1 <= cos_h <= 1:
            return None
        half_day = 4 * math.degrees(math.acos(cos_h))
        minutes = 720 - 4 * lon - eqt + (-half_day if kind == "sunrise" else half_day)
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(minutes=minutes)


def local_clock(kind: str, offset_min: int, day: date, location: dict | None) -> str | None:
    """HH:MM on this computer's clock, or None when the home's place isn't known."""
    if not location or location.get("latitude") is None:
        return None
    at = sun_time(kind, day, location["latitude"], location["longitude"])
    return (at + timedelta(minutes=offset_min)).astimezone().strftime("%H:%M") if at else None
