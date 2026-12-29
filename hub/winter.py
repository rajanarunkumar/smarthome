"""Winter mode: the hub's sprinkler programs stay off while the lawn is dormant, and an alert if one waters anyway.

Warm-season grass (Bermuda, St. Augustine) stops growing in the cold and hardly uses water. Automatic mode goes by the
average temperature of the last two weeks; it can also be set on or off by hand. Pressing Run still waters: that's a choice.

The hub can't switch off the controller's own programs, so it watches for them in two ways: runs it sees on the
controller, and the water meter, which shows them even when the controller is offline (a day or so later).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from .history import HistoryStore, meter_watering
from .waterevents import hours_of

MODES = ("auto", "on", "off")
DORMANT_F = 55.0        # average of the last two weeks below this: the lawn is dormant
LOOK_DAYS, MIN_DAYS = 14, 7
ALERT_DAYS = 3          # an alert clears by itself once nothing has run for this long
METER_DAYS = 28         # how far back the meter's usual hours are learned
METER_GAL = 100.0       # an hour this far above usual, at a time that recurs, is sprinklers and not a bath


def status(mode: str | None, weather: dict[str, dict], today: date) -> dict:
    """{"mode", "active", "avg_f", "reason"}. Without enough weather history, automatic mode stays off."""
    mode = mode if mode in MODES else "auto"
    temps = [weather.get((today - timedelta(days=n)).isoformat(), {}).get("tmean_f") for n in range(1, LOOK_DAYS + 1)]
    temps = [t for t in temps if t is not None]
    avg = round(sum(temps) / len(temps), 1) if len(temps) >= MIN_DAYS else None
    if mode != "auto":
        return {"mode": mode, "active": mode == "on", "avg_f": avg, "reason": f"turned {mode} by hand"}
    if avg is None:
        return {"mode": mode, "active": False, "avg_f": None, "reason": "not enough weather history yet"}
    active = avg < DORMANT_F
    return {"mode": mode, "active": active, "avg_f": avg,
            "reason": f"the last two weeks averaged {avg:.0f}°F, {'below' if active else 'not below'} {DORMANT_F:.0f}°F"}


def _when(t: datetime) -> str:
    return f"{t:%a, %b} {t.day} at {t:%I:%M %p}".replace("at 0", "at ")


def watered(history: HistoryStore, label, now: datetime, tz_name: str = "America/Chicago",
            events: list[dict] | None = None) -> dict | None:
    """The latest watering nobody asked the hub for in the last few days, or None: {"at", "title", "text"}."""
    since = now.date() - timedelta(days=METER_DAYS)
    recent = (now - timedelta(days=ALERT_DAYS)).isoformat(timespec="minutes")
    runs = history.runs(since)
    seen = [r for r in runs if r["source"] == "controller" and r["started"] >= recent]
    hourly, _ = history.aligned_hourly(since, runs, tz_name)
    # hours that have another explanation: the hub ran a zone because someone asked, or a named use such as baths
    explained: set[str] = set()
    for r in runs:
        if r["source"] == "hub":
            t = datetime.fromisoformat(r["started"])
            explained |= {h.strftime("%Y-%m-%dT%H") for h in hours_of(t - timedelta(hours=1), t + timedelta(minutes=r["minutes"], hours=1))}
    for e in events or []:
        explained |= {h.strftime("%Y-%m-%dT%H") for h in hours_of(datetime.fromisoformat(e["start"]), datetime.fromisoformat(e["end"]))}
    metered = meter_watering(hourly)
    base: dict[int, list[float]] = {}
    for h, g in hourly.items():
        base.setdefault(int(h[11:13]), []).append(g)
    usual = {hod: sorted(v)[len(v) // 4] for hod, v in base.items()}
    jumps = {h: hourly[h] - usual[int(h[11:13])] for h in metered["hours"] if h >= recent[:13] and h not in explained}
    jumps = {h: g for h, g in jumps.items() if g >= METER_GAL}
    last_run = max((r["started"] for r in seen), default="")
    last_jump = max(jumps, default="")
    if not last_run and not last_jump:
        return None
    if last_run[:13] >= last_jump:
        day = [r for r in seen if r["started"][:10] == last_run[:10]]
        longest = max(day, key=lambda r: r["minutes"])
        others = len({r["zone"] for r in day}) - 1
        gallons = sum(g for h, g in jumps.items() if h[:10] == last_run[:10])
        text = (f"{label(longest['zone'])} ran {longest['minutes']:.0f} min on {_when(datetime.fromisoformat(longest['started']))}"
                + (f", and {others} other zone{'s' if others > 1 else ''} ran that day" if others else "") + "."
                + (f" The meter shows about {round(gallons, -1):.0f} gallons." if gallons else ""))
        at = last_run
    else:
        at = last_jump + ":00"
        text = (f"The water meter jumped by about {round(jumps[last_jump], -1):.0f} gallons on {_when(datetime.fromisoformat(at))}, "
                "a time when the sprinklers usually run.")
    return {"at": at, "title": "Sprinklers ran in winter mode",
            "text": text + " Turn the Rain Bird controller's dial to OFF."}
