"""Daily kWh per Leviton switch (and the home's Leviton total), and how they match the hub's devices."""

from __future__ import annotations

import re
from datetime import date, timedelta


FIRST_WEEKS = 9
ALL_DAY_HOURS = 23      # hours at full brightness that count as "on all day"


class LevitonStore:
    def __init__(self, db) -> None:
        self.db = db
        db.executescript("""
            CREATE TABLE IF NOT EXISTS leviton_daily (
                switch_id TEXT NOT NULL, day TEXT NOT NULL, kwh REAL NOT NULL, PRIMARY KEY (switch_id, day));
        """)
        db.commit()

    def put(self, rows: list[dict]) -> int:
        self.db.executemany("INSERT INTO leviton_daily (switch_id, day, kwh) VALUES (:switch_id, :day, :kwh) "
                            "ON CONFLICT(switch_id, day) DO UPDATE SET kwh = excluded.kwh", rows)
        self.db.commit()
        return len(rows)

    def rows(self, since: date) -> list[dict]:
        cur = self.db.execute("SELECT switch_id, day, kwh FROM leviton_daily WHERE day >= ? ORDER BY day", (since.isoformat(),))
        return [{"switch_id": r[0], "day": r[1], "kwh": r[2]} for r in cur.fetchall()]

    def count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM leviton_daily").fetchone()[0]

    def weeks_needed(self, today: date) -> int:
        """How many weeks to fetch so no day is missing: nine until there are figures per switch, then from the last
        stored day, which may have been saved before it was over."""
        last = self.db.execute("SELECT MAX(day) FROM leviton_daily WHERE switch_id != 'total'").fetchone()[0]
        return min(max(-(-(today - date.fromisoformat(last)).days // 7), 1), FIRST_WEEKS) if last else FIRST_WEEKS

    def home_days(self, since: date, until: date, scale: dict[str, float]) -> dict[str, float]:
        """The home's kWh per day: Leviton's total where it gave one, else the switches added up."""
        totals: dict[str, float] = {}
        parts: dict[str, float] = {}
        extra: dict[str, float] = {}
        for r in self.rows(since):
            d, v = r["day"], r["kwh"]
            if d > until.isoformat():
                continue
            if r["switch_id"] == "total":
                totals[d] = v
            else:
                k = scale.get(r["switch_id"], 1.0)
                parts[d] = parts.get(d, 0.0) + v * k
                extra[d] = extra.get(d, 0.0) + v * (k - 1)
        return {d: totals[d] + extra.get(d, 0.0) if d in totals else parts[d] for d in sorted({*totals, *parts})}


def scales(switches: list[dict], ids: dict[str, str], entered: dict[str, float]) -> dict[str, float]:
    """Switch id -> what to multiply Leviton's kWh by: the watts entered in the hub over the watts Leviton assumed."""
    return {s["id"]: entered[ids[s["id"]]] / s["watts"] for s in switches if s.get("watts") and entered.get(ids.get(s["id"]))}


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def match(switches: list[dict], devices: list[dict]) -> dict[str, str]:
    """Leviton switch id -> hub device id, by name (Home Assistant's Decora integration names lights after the
    switch). Unmatched switches keep a leviton: id."""
    by_name: dict[str, str] = {}
    for d in devices:
        get = d.get if isinstance(d, dict) else (lambda k, _d=d: getattr(_d, k, None))
        if get("kind") in ("light", "switch", "fan", "outlet") and get("name"):
            by_name.setdefault(_norm(get("name")), get("id"))
    return {s["id"]: by_name.get(_norm(s["name"]), f"leviton:{s['id']}") for s in switches}


def summary(store: LevitonStore, switches: list[dict], today_live: dict, ids: dict[str, str], today: date,
            cents_per_kwh: float | None = None, days: int = 30, entered: dict[str, float] | None = None) -> dict:
    """Per switch: today (live), the last 7 days and the last `days` days, by day; and the same for the home.
    `today` is the last day covered. `entered` is watts per hub device, which replace the watts Leviton assumes."""
    entered = entered or {}
    scale = scales(switches, ids, entered)
    first, week = today - timedelta(days=days - 1), (today - timedelta(days=6)).isoformat()
    since, until = first.isoformat(), today.isoformat()
    per: dict[str, dict[str, float]] = {}
    for r in store.rows(min(first, today - timedelta(days=6))):
        if r["day"] <= until:
            per.setdefault(r["switch_id"], {})[r["day"]] = r["kwh"]
    cost = (lambda kwh: round(kwh * cents_per_kwh / 100, 2)) if cents_per_kwh else (lambda kwh: None)
    out = []
    for s in switches:
        k, raw = scale.get(s["id"], 1.0), per.get(s["id"], {})
        live = today_live.get(s["id"])
        shown = {d: v for d, v in raw.items() if d >= since}
        used = [d for d, v in shown.items() if v > 0]
        month = sum(shown.values()) * k
        row = {"id": s["id"], "device_id": ids.get(s["id"]), "name": s["name"], "model": s.get("model"),
               "today_kwh": round((live["kwh"] if live else raw.get(until, 0.0)) * k, 3) if live or until in raw else None,
               "hours": [(h, round(v * k, 4)) for h, v in live["hours"]] if live else [],
               "week_kwh": round(sum(v for d, v in raw.items() if d >= week) * k, 2), "month_kwh": round(month, 2),
               "month_cost": cost(month), "watts": entered.get(ids.get(s["id"])) or s.get("watts"),
               "watts_from": "entered" if s["id"] in scale else "leviton",
               "series": {d: round(v * k, 3) for d, v in sorted(shown.items())}}
        if s.get("watts") and used:   # the kWh are watts x time x brightness, so they give the time back
            full = {d: v * 1000 / s["watts"] for d, v in shown.items()}
            span = (min(today, date.fromisoformat(max(shown))) - date.fromisoformat(min(used))).days + 1
            row |= {"first_day": min(used), "hours_per_day": round(min(sum(full.values()) / span, 24), 1),
                    "all_day": sum(1 for h in full.values() if h >= ALL_DAY_HOURS)}
        out.append(row)
    out.sort(key=lambda x: -(x["month_kwh"] or 0))
    home = store.home_days(min(first, today - timedelta(days=6)), today, scale)
    live_total = today_live.get("total")
    extra = sum(live["kwh"] * (scale[i] - 1) for i, live in today_live.items() if i in scale)
    month = sum(v for d, v in home.items() if d >= since)
    total = {"today_kwh": round(live_total["kwh"] + extra, 3) if live_total else home.get(until),
             "hours": live_total["hours"] if live_total else [],
             "week_kwh": round(sum(v for d, v in home.items() if d >= week), 2), "month_kwh": round(month, 2),
             "series": [{"day": d, "kwh": round(v, 3)} for d, v in home.items() if d >= since]}
    if cents_per_kwh:
        total["month_cost"] = cost(month)
    return {"switches": out, "total": total, "days": days}
