"""Water events: "from 11:45 to 1:45 it was baths". The hub reads those hours from the water meter once My Water
Advisor posts them, takes off what the house usually uses in the same hours, and says what the event took.

The meter reports whole clock hours, so an event covers every hour it touches."""

from __future__ import annotations

import statistics
from datetime import date, datetime, timedelta

from .ids import new_id
from .models import HubError

USUAL_DAYS = 21
MIN_USUAL_DAYS = 5
POSTED_AFTER = timedelta(hours=48)      # later than this, hours that read 0 are taken as real
SHOWER_GPM = 2.5                        # the most a standard US shower head may use


def hours_of(start: datetime, end: datetime) -> list[datetime]:
    h, out = start.replace(minute=0, second=0, microsecond=0), []
    while h < end:
        out.append(h)
        h += timedelta(hours=1)
    return out


def _key(h: datetime) -> str:
    return h.strftime("%Y-%m-%dT%H")


def measure(event: dict, hourly: dict[str, float], watering: set[str], now: datetime) -> dict:
    """What the meter says about one event: {status: running|waiting|measured, …}."""
    start, end = datetime.fromisoformat(event["start"]), datetime.fromisoformat(event["end"])
    hours = hours_of(start, end)
    out = {"hours_from": hours[0].isoformat(timespec="minutes"), "hours_to": (hours[-1] + timedelta(hours=1)).isoformat(timespec="minutes")}
    if now < end:
        return {**out, "status": "running"}
    keys = [_key(h) for h in hours]
    # My Water Advisor fills hours it doesn't have yet with 0: they're real once a later hour shows water
    last_used = max((h for h, g in hourly.items() if g > 0), default="")
    if not all(k in hourly for k in keys) or (last_used <= keys[-1] and now - end < POSTED_AFTER):
        return {**out, "status": "waiting"}
    usual = []
    for back in range(1, USUAL_DAYS + 1):
        same = [_key(h - timedelta(days=back)) for h in hours]
        if all(k in hourly for k in same) and not watering.intersection(same):
            usual.append(sum(hourly[k] for k in same))
    base = statistics.median(usual) if len(usual) >= MIN_USUAL_DAYS else None
    total = sum(hourly[k] for k in keys)
    extra = max(total - (base or 0), 0.0)
    out |= {"status": "measured", "gallons": round(total), "usual": None if base is None else round(base), "extra": round(extra),
            "by_hour": [{"hour": k, "gallons": round(hourly[k], 1)} for k in keys], "sprinklers": bool(watering.intersection(keys)),
            "day_gallons": round(sum(g for h, g in hourly.items() if h[:10] == keys[0][:10]))}
    if event.get("people"):
        each = extra / event["people"]
        out |= {"each": round(each, 1), "shower_minutes": round(each / SHOWER_GPM)}
    return out


class WaterEvents:
    def __init__(self, db) -> None:
        self.db = db
        db.execute("""CREATE TABLE IF NOT EXISTS water_events (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL, people INTEGER)""")
        db.commit()

    def all(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM water_events ORDER BY start DESC LIMIT 40")]

    def save(self, name: str, start: datetime, end: datetime, people: int | None, event_id: int | None = None) -> int:
        if not timedelta(0) < end - start <= timedelta(hours=24):
            raise HubError(400, "The end has to be after the start, within a day.")
        row = (name.strip() or "Water use", start.isoformat(timespec="minutes"), end.isoformat(timespec="minutes"), people)
        if event_id is None:
            event_id = new_id()
            self.db.execute("INSERT INTO water_events (name, start, end, people, id) VALUES (?, ?, ?, ?, ?)", (*row, event_id))
        elif not self.db.execute("UPDATE water_events SET name = ?, start = ?, end = ?, people = ? WHERE id = ?", (*row, event_id)).rowcount:
            raise HubError(404, "That entry is gone.")
        self.db.commit()
        return event_id

    def delete(self, event_id: int) -> None:
        self.db.execute("DELETE FROM water_events WHERE id = ?", (event_id,))
        self.db.commit()

    def results(self, hourly_since, watering_since, now: datetime) -> list[dict]:
        """Every event with its reading. hourly_since(day) and watering_since(day) give the meter's hours and the hours sprinklers ran."""
        events = self.all()
        if not events:
            return []
        since = date.fromisoformat(min(e["start"] for e in events)[:10]) - timedelta(days=USUAL_DAYS + 1)
        hourly, watering = hourly_since(since), watering_since(since)
        return [{**e, "result": measure(e, hourly, watering, now)} for e in events]
