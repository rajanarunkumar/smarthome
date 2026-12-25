"""Daily kWh per Leviton switch (and the home's Leviton total), and how they match the hub's devices."""

from __future__ import annotations

import re
from datetime import date, timedelta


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
            cents_per_kwh: float | None = None) -> dict:
    """Per switch: today (live), last 7 and 30 days; the home total; a daily series of the total."""
    rows = store.rows(today - timedelta(days=30))
    per: dict[str, dict[str, float]] = {}
    for r in rows:
        per.setdefault(r["switch_id"], {})[r["day"]] = r["kwh"]
    d7, d30 = (today - timedelta(days=6)).isoformat(), (today - timedelta(days=29)).isoformat()

    def sums(days: dict[str, float]) -> tuple[float, float]:
        return (round(sum(v for d, v in days.items() if d >= d7), 2), round(sum(v for d, v in days.items() if d >= d30), 2))
    out = []
    for s in switches:
        days = per.get(s["id"], {})
        w, m = sums(days)
        live = today_live.get(s["id"])
        out.append({"id": s["id"], "device_id": ids.get(s["id"]), "name": s["name"], "model": s.get("model"),
                    "today_kwh": live["kwh"] if live else days.get(today.isoformat()),
                    "hours": live["hours"] if live else [], "week_kwh": w, "month_kwh": m})
    out.sort(key=lambda x: -(x["month_kwh"] or 0))
    total_days = per.get("total") or {}
    if not total_days:   # no total in the answer: add up the switches
        for days in (v for k, v in per.items() if k != "total"):
            for d, v in days.items():
                total_days[d] = total_days.get(d, 0) + v
    w, m = sums(total_days)
    live_total = today_live.get("total")
    total = {"today_kwh": live_total["kwh"] if live_total else total_days.get(today.isoformat()),
             "hours": live_total["hours"] if live_total else [], "week_kwh": w, "month_kwh": m,
             "series": [{"day": d, "kwh": round(v, 3)} for d, v in sorted(total_days.items())]}
    if cents_per_kwh:
        total["month_cost"] = round(m * cents_per_kwh / 100, 2)
    return {"switches": out, "total": total}
