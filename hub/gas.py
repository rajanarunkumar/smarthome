"""Gas history (Atmos Energy, daily) and what it says about the house.

The hub's own reading of the gas, not Home Assistant's: daily CCF from Atmos, set against the weather and against
the thermostats' heating time, which the hub already records.

- Always-on gas (water heater, stove, dryer, pilot lights): what the house burns on days that need no heat.
- Heating: how much more gas each degree of cold costs (CCF per heating degree-day, base 65 °F).
- Recent days against what the weather explains, so a furnace or water heater that starts burning more shows up.
- Gas per hour of heating, from the thermostats' run time: a furnace burning more per hour is losing efficiency
  (dirty filter, burner, a duct leak).
- The same weeks last year, weather-adjusted.
"""

from __future__ import annotations

import statistics
from datetime import date, timedelta

BALANCE_F = 65.0
WARM_F = 68.0          # days this warm need no heat: their gas is the always-on use
MIN_FIT_DAYS = 10
IMPOSSIBLE_CCF = 50    # a house doesn't burn this much in a day; with Atmos it means a meter swap or a reading reset


def plausible(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """(usable days, set-aside days). A day is set aside when it's over IMPOSSIBLE_CCF and over 15 times the
    house's typical day, as when a new meter's first reading lands on one day."""
    if not rows:
        return [], []
    typical = statistics.median(r["ccf"] for r in rows) or 1.0
    limit = max(IMPOSSIBLE_CCF, 15 * typical)
    return [r for r in rows if r["ccf"] <= limit], [r for r in rows if r["ccf"] > limit]


class GasStore:
    def __init__(self, db) -> None:
        self.db = db
        db.executescript("""
            CREATE TABLE IF NOT EXISTS gas_daily (
                day TEXT PRIMARY KEY, ccf REAL NOT NULL, avg_temp_f REAL, billing_month TEXT);
        """)

    def put(self, rows: list[dict]) -> int:
        self.db.executemany(
            "INSERT INTO gas_daily (day, ccf, avg_temp_f, billing_month) VALUES (:day, :ccf, :avg_temp_f, :billing_month) "
            "ON CONFLICT(day) DO UPDATE SET ccf = excluded.ccf, avg_temp_f = COALESCE(excluded.avg_temp_f, gas_daily.avg_temp_f), "
            "billing_month = COALESCE(excluded.billing_month, gas_daily.billing_month)", rows)
        self.db.commit()
        return len(rows)

    def rows(self, since: date | None = None) -> list[dict]:
        cur = self.db.execute("SELECT day, ccf, avg_temp_f, billing_month FROM gas_daily WHERE day >= ? ORDER BY day",
                              ((since or date(2000, 1, 1)).isoformat(),))
        return [dict(zip(("day", "ccf", "avg_temp_f", "billing_month"), r)) for r in cur.fetchall()]

    def last_day(self) -> date | None:
        r = self.db.execute("SELECT MAX(day) FROM gas_daily").fetchone()
        return date.fromisoformat(r[0]) if r and r[0] else None

    def count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM gas_daily").fetchone()[0]


def hdd(t: float | None) -> float | None:
    return None if t is None else max(BALANCE_F - t, 0.0)


def fit(rows: list[dict]) -> dict | None:
    """Always-on gas (CCF a day) and heating (CCF per degree-day) from days with a temperature.
    Always-on: the median of warm days, else the intercept of the line through all days."""
    pts = [(hdd(r["temp"]), r["ccf"]) for r in rows if r.get("temp") is not None]
    if len(pts) < MIN_FIT_DAYS:
        return None
    warm = [c for (h, c), r in zip(pts, [r for r in rows if r.get("temp") is not None]) if r["temp"] >= WARM_F]
    cold = [(h, c) for h, c in pts if h >= 5]
    if len(warm) >= 5:
        base = statistics.median(warm)
        slope = statistics.median([(c - base) / h for h, c in cold]) if len(cold) >= 5 else None
    else:
        n = len(pts)
        mx, my = sum(h for h, _ in pts) / n, sum(c for _, c in pts) / n
        var = sum((h - mx) ** 2 for h, _ in pts)
        if var < 1:
            return None
        slope = sum((h - mx) * (c - my) for h, c in pts) / var
        base = max(my - slope * mx, 0.0)
    return {"base": round(base, 2), "per_hdd": round(slope, 3) if slope is not None else None,
            "warm_days": len(warm), "days": len(pts)}


def build_gas(rows: list[dict], tmean: dict[str, float], heat_minutes: dict[str, float], days: int, today: date) -> dict:
    """The Gas view: daily series, the always-on / heating split, and suggestions."""
    rows, odd = plausible(rows)
    for r in rows:   # Atmos's own average temperature for the day, else the hub's weather
        r["temp"] = r.get("avg_temp_f") if r.get("avg_temp_f") is not None else tmean.get(r["day"])
    if not rows:
        return {"has_gas": False, "series": [], "recommendations": [], "model": None, "days": days}
    model = fit([r for r in rows if r["day"] >= (today - timedelta(days=365)).isoformat()]) or fit(rows)
    since = (today - timedelta(days=days)).isoformat()
    window = [r for r in rows if r["day"] >= since]
    series = []
    for r in window:
        h = hdd(r["temp"])
        expected = round(model["base"] + (model["per_hdd"] or 0) * h, 2) if model and h is not None else None
        base = min(model["base"], r["ccf"]) if model else None
        series.append({"day": r["day"], "ccf": r["ccf"], "temp_f": r["temp"], "hdd": round(h, 1) if h is not None else None,
                       "always_on": round(base, 2) if base is not None else None,
                       "heating": round(r["ccf"] - base, 2) if base is not None else None,
                       "expected": expected, "heat_min": heat_minutes.get(r["day"])})
    total = sum(r["ccf"] for r in window)
    recs: list[dict] = []
    summary = {"total_ccf": round(total, 1), "per_day": round(total / len(window), 2) if window else None,
               "always_on_share": None, "heating_ccf": None}
    if model:
        always = sum(s["always_on"] for s in series)
        summary["always_on_share"] = round(always / total, 2) if total else None
        summary["heating_ccf"] = round(total - always, 1)
        recs.append({"level": "good", "title": f"Always-on gas: about {model['base']:.1f} CCF a day",
                     "text": f"What the house burns on days that need no heat ({model['warm_days']} warm days in the last year): "
                             "the water heater, stove, dryer and any pilot lights. "
                             f"That's about {model['base'] * 30:.0f} CCF a month all year, "
                             f"{summary['always_on_share']:.0%} of the gas in these {len(window)} days." if total else ""})
        if model["per_hdd"]:
            recs.append({"level": "good", "title": f"Heating: {model['per_hdd']:.2f} CCF for each degree of cold",
                         "text": f"Each degree the day's average is below {BALANCE_F:.0f} °F adds about {model['per_hdd']:.2f} CCF. "
                                 f"A 35 °F day costs about {model['base'] + model['per_hdd'] * 30:.1f} CCF in all."})
        recent = [s for s in series if s["day"] >= (today - timedelta(days=14)).isoformat() and s["expected"]]
        if len(recent) >= 7:
            got, exp = sum(s["ccf"] for s in recent), sum(s["expected"] for s in recent)
            ratio = got / exp if exp else 1
            if ratio >= 1.2:
                recs.append({"level": "warning", "title": f"The last {len(recent)} days used {ratio - 1:.0%} more gas than the weather explains",
                             "do": "Check the furnace filter, the thermostat setting and the water heater",
                             "text": f"{got:.0f} CCF against about {exp:.0f} expected. Check the furnace filter, a thermostat set higher than usual, "
                                     "or a water heater running more (a leak on the hot side, a failing thermostat)."})
            elif ratio <= 0.8:
                recs.append({"level": "good", "title": f"The last {len(recent)} days used {1 - ratio:.0%} less gas than usual for the weather",
                             "text": f"{got:.0f} CCF against about {exp:.0f} expected."})
        # last year, same weeks, weather-adjusted
        ly = {r["day"]: r for r in rows}
        pairs = []
        for s in series:
            d = date.fromisoformat(s["day"])
            old = ly.get((d - timedelta(days=364)).isoformat())
            if old and old.get("temp") is not None and s["hdd"] is not None:
                pairs.append((s, old))
        if len(pairs) >= 7 and model["per_hdd"]:
            now_c, then_c = sum(p[0]["ccf"] for p in pairs), sum(p[1]["ccf"] for p in pairs)
            now_h, then_h = sum(p[0]["hdd"] for p in pairs), sum(hdd(p[1]["temp"]) for p in pairs)
            adj = then_c + model["per_hdd"] * (now_h - then_h)     # last year's gas, had it been this cold
            if adj > 0:
                change = now_c / adj - 1
                recs.append({"level": "warning" if change > 0.15 else "good",
                             "title": f"{abs(change):.0%} {'more' if change > 0 else 'less'} gas than the same weeks last year, weather-adjusted",
                             "text": f"{now_c:.0f} CCF now, {then_c:.0f} CCF then ({now_h:.0f} vs {then_h:.0f} heating degree-days)."})
    # gas per hour of furnace heating
    heated = [s for s in series if s["heat_min"] and s["heat_min"] >= 60 and s["heating"] is not None]
    if len(heated) >= 5:
        per_hour = sum(s["heating"] for s in heated) / (sum(s["heat_min"] for s in heated) / 60)
        summary["ccf_per_heat_hour"] = round(per_hour, 2)
        half = len(heated) // 2
        early = sum(s["heating"] for s in heated[:half]) / max(sum(s["heat_min"] for s in heated[:half]) / 60, 1e-9)
        late = sum(s["heating"] for s in heated[half:]) / max(sum(s["heat_min"] for s in heated[half:]) / 60, 1e-9)
        drift = late / early - 1 if early else 0
        recs.append({"level": "warning" if drift > 0.2 else "good",
                     "title": f"The furnace burns about {per_hour:.2f} CCF an hour",
                     "text": f"Heating gas over the thermostats' heating time on {len(heated)} days "
                             f"(about {per_hour * 103.7:.0f},000 BTU an hour)."
                             + (f" It's {drift:.0%} more per hour in the later days: check the filter and have the burner looked at."
                                if drift > 0.2 else "")})
    if odd:
        recs.append({"level": "good", "title": f"{len(odd)} reading{'s' if len(odd) > 1 else ''} from Atmos set aside",
                     "text": "; ".join(f"{r['day']}: {r['ccf']:,.0f} CCF" for r in odd[:3])
                             + ". More than a house can burn in a day, as when a meter is swapped or its reading reset. Left out of every figure here."})
    return {"has_gas": True, "series": series, "recommendations": recs, "model": model, "summary": summary,
            "days": days, "first_day": rows[0]["day"], "stored_days": len(rows)}
