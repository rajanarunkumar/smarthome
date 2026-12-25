"""The hub's electricity and water history in Home Assistant's Energy dashboard.

The hub already reads Smart Meter Texas (15-minute electricity) and My Water Advisor (hourly water). Rather than
have Home Assistant read the same meters again (Smart Meter Texas allows about two reads an hour), the hub sends
what it has to Home Assistant as long-term statistics, the way utility integrations such as Opower do:
`smarthome:electricity` (kWh) and `smarthome:water` (gallons), one row an hour with a running total.
With TXU bills imported (or prices set in Settings → Electricity plan), `smarthome:electricity_cost` (USD) too:
each 15-minute reading priced with the bill that covers that day — energy plus delivery in paid hours, delivery
only in the free-night window, fees and taxes on top, and the monthly base charge spread over the hours.

The first sync sends the whole history; after that, the last week (a meter read can fill in late). If older data
arrives that shifts the running totals, everything is sent again. Energy dashboard settings are only added to:
a grid source or water source already set up in Home Assistant is left alone.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)
SOURCE = "smarthome"
STATS = {
    "electricity": {"name": "Electricity (Smart Meter Texas, via the hub)", "unit": "kWh", "unit_class": "energy",
                    "sql": "SELECT substr(slot, 1, 13), SUM(kwh) FROM energy_interval GROUP BY 1 ORDER BY 1"},
    "water": {"name": "Water (My Water Advisor, via the hub)", "unit": "gal", "unit_class": "volume",
              "sql": "SELECT hour, gallons FROM water_hourly ORDER BY 1"},
}
COST = {"name": "Electricity cost (TXU bills, via the hub)", "unit": "USD", "unit_class": None}
RECENT_HOURS = 7 * 24
CHUNK = 1000


def hourly_rows(db: Any, sql: str, tz: ZoneInfo) -> list[dict]:
    """[{start, state, sum}] with a running total from the first hour the hub has. Hours are local time in the hub."""
    rows, total = [], 0.0
    for hour, amount in db.execute(sql):
        if amount is None:
            continue
        total += amount
        start = datetime.fromisoformat(hour[:13] + ":00").replace(tzinfo=tz)
        rows.append({"start": start.isoformat(), "state": round(total, 3), "sum": round(total, 3)})
    return rows


def cost_rows(db: Any, tz: ZoneInfo, price: Callable[[datetime], tuple[float, float] | None]) -> list[dict]:
    """[{start, state, sum}] in dollars, an hour at a time. price(slot) is (¢ per kWh, $ fixed per hour) or None
    when there's no price for that time (those hours are left out)."""
    hours: dict[str, float] = {}
    fixed: dict[str, float] = {}
    for slot, kwh in db.execute("SELECT slot, kwh FROM energy_interval ORDER BY slot"):
        p = price(datetime.fromisoformat(slot))
        if p is None or kwh is None:
            continue
        hour = slot[:13]
        hours[hour] = hours.get(hour, 0.0) + kwh * p[0] / 100
        fixed[hour] = p[1]
    rows, total = [], 0.0
    for hour in sorted(hours):
        total += hours[hour] + fixed[hour]
        start = datetime.fromisoformat(hour + ":00").replace(tzinfo=tz)
        rows.append({"start": start.isoformat(), "state": round(total, 4), "sum": round(total, 4)})
    return rows


class HaEnergy:
    def __init__(self, ha: Any, db: Any, secrets: Any, price: Callable[[datetime], tuple[float, float] | None] | None = None) -> None:
        self.ha, self.db, self.secrets, self.price = ha, db, secrets, price
        self.last: dict = {}

    def _tz(self) -> ZoneInfo:
        return ZoneInfo((self.secrets.get("location") or {}).get("timezone", "America/Chicago"))

    async def sync(self) -> dict:
        if not self.ha.connected:
            return {"ok": False, "error": "Home Assistant isn't connected."}
        sent: dict[str, int] = {}
        state = dict(self.secrets.get("ha_energy") or {})
        series = {k: (m, hourly_rows(self.db, m["sql"], self._tz())) for k, m in STATS.items()}
        if self.price:
            series["electricity_cost"] = (COST, cost_rows(self.db, self._tz(), self.price))
        for key, (meta, rows) in series.items():
            if not rows:
                continue
            mark = [rows[0]["start"], len(rows), self._price_mark() if key == "electricity_cost" else None]
            prev = state.get(key)
            # same start, and only new hours since last time: the totals before the last week can't have changed
            # (and for cost, the same prices: a new bill reprices its period)
            todo = rows[-RECENT_HOURS:] if prev and prev[0] == mark[0] and mark[1] >= prev[1] \
                and (len(prev) < 3 or prev[2] == mark[2]) else rows
            metadata = {"has_mean": False, "mean_type": 0, "has_sum": True, "name": meta["name"], "source": SOURCE,
                        "statistic_id": f"{SOURCE}:{key}", "unit_of_measurement": meta["unit"], "unit_class": meta["unit_class"]}
            for i in range(0, len(todo), CHUNK):
                await self.ha._call({"type": "recorder/import_statistics", "metadata": metadata, "stats": todo[i:i + CHUNK]}, timeout=60)
            sent[key] = len(todo)
            state[key] = mark
        self.secrets.set("ha_energy", state)
        added = await self._dashboard(set(state))
        self.last = {"ok": True, "sent": sent, "dashboard": added, "at": datetime.now().isoformat(timespec="seconds")}
        if sent:
            log.info("Home Assistant Energy: sent %s", sent)
        return self.last

    async def _dashboard(self, have: set[str]) -> list[str]:
        """Add the hub's statistics to the Energy dashboard where that kind of source isn't set up yet."""
        try:
            prefs = await self.ha._call({"type": "energy/get_prefs"})
        except Exception:  # noqa: BLE001 - HA answers "No prefs" (an error) before the dashboard was ever set up
            prefs = None
        prefs = prefs or {"energy_sources": [], "device_consumption": []}
        sources = list(prefs.get("energy_sources") or [])
        types = {s.get("type") for s in sources}
        added = []
        grid = None
        if "electricity" in have and "grid" not in types:
            # Home Assistant 2026.3 and later: one flat entry per grid connection
            grid = {"type": "grid", "stat_energy_from": f"{SOURCE}:electricity", "stat_energy_to": None,
                    "stat_cost": f"{SOURCE}:electricity_cost" if "electricity_cost" in have else None,
                    "stat_compensation": None, "entity_energy_price": None, "number_energy_price": None,
                    "entity_energy_price_export": None, "number_energy_price_export": None}
            sources.append(grid)
            added.append("electricity")
        for src in sources:   # our grid source: add the cost once there is one
            if src.get("type") == "grid" and src.get("stat_energy_from") == f"{SOURCE}:electricity" \
                    and "electricity_cost" in have and not src.get("stat_cost"):
                src["stat_cost"] = f"{SOURCE}:electricity_cost"
                added.append("electricity cost")
        if "water" in have and "water" not in types:
            sources.append({"type": "water", "stat_energy_from": f"{SOURCE}:water", "stat_cost": None,
                            "entity_energy_price": None, "number_energy_price": None})
            added.append("water")
        if added:
            try:
                await self._save(prefs, sources)
            except Exception:  # noqa: BLE001 - before 2026.3 a grid source was lists of flows
                if grid is None:
                    raise
                sources[sources.index(grid)] = {"type": "grid", "flow_to": [], "cost_adjustment_day": 0, "flow_from": [
                    {"stat_energy_from": f"{SOURCE}:electricity", "stat_cost": grid["stat_cost"], "entity_energy_price": None,
                     "number_energy_price": None}]}
                await self._save(prefs, sources)
        return added

    def _price_mark(self) -> str:
        """Changes when the prices change (a new bill, a new rate in Settings)."""
        probe = [self.price(datetime(2026, m, 15, h)) for m in (1, 4, 7, 10) for h in (3, 15)] if self.price else []
        return str(probe)

    async def _save(self, prefs: dict, sources: list) -> None:
        keep = {k: v for k, v in prefs.items() if k.startswith("device_consumption")}
        await self.ha._call({"type": "energy/save_prefs", **keep, "energy_sources": sources})

    def due(self) -> bool:
        at = self.last.get("at")
        return not at or datetime.now() - datetime.fromisoformat(at) > timedelta(hours=1)
