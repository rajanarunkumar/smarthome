"""Try a schedule: change it in one tap, keep what was there before, compare the numbers, undo in one tap.

Three kinds:
- sprinkler: every zone runs alone, hours apart at night, so the hourly water meter shows what each one uses.
  The controller's own programs aren't rewritten: a rain delay holds them, and the delay that was set before
  comes back afterwards.
- pool: the suggested pump programs (hub/pool.py). The previous programs are kept for Undo.
- hvac: a small setback in the hours when power costs the most. The hub sets it each day and puts the previous
  setpoint back, unless someone changed the thermostat meanwhile.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import statistics
from datetime import date, datetime, timedelta

from .ids import new_id
from .models import HubError, StateIn
from .sync import SOLO

log = logging.getLogger(__name__)
CHECK_SECONDS = 60
SOAK_HOURS = 2              # hours between zones; the meter reports by the hour
TEST_HOURS = 6              # zones start between 12:05 and 6 AM, when the house uses almost no water
FREEZE_F = 36               # no sprinkler test on a night that may get this cold
MAX_RUN_MIN = 180           # a longer program run is a misread
HEAT_FLOOR, COOL_CEILING = 62.0, 82.0
MIN_DD = 5.0                # degree-days a day needs before its run time says anything
OPEN = ("running", "kept")


def nights_for(zones: int) -> int:
    return math.ceil(zones / (TEST_HOURS // SOAK_HOURS))


def night_low(w: dict) -> float | None:
    """A rough low from the day's mean and high."""
    if w.get("tmean_f") is None or w.get("tmax_f") is None:
        return None
    return 2 * w["tmean_f"] - w["tmax_f"]


def zone_report(tests: list[dict], weekly_min: dict[int, float], label) -> dict:
    """What each zone uses, from its own test: gallons per minute, and per week at its programmed minutes."""
    rows = []
    for t in sorted(tests, key=lambda t: t["start"]):
        gpm = t["gpm"] if t["status"] == "measured" else None
        week = weekly_min.get(t["zone"])
        rows.append({"zone": t["zone"], "label": label(t["zone"]), "start": t["start"], "status": t["status"], "note": t["note"],
                     "gpm": gpm, "week_min": round(week) if week else None,
                     "week_gal": round(gpm * week) if gpm and week else None})
    total = sum(r["week_gal"] or 0 for r in rows)
    for r in rows:
        r["share"] = round(r["week_gal"] / total, 2) if total and r["week_gal"] else None
    done = [r for r in rows if r["gpm"]]
    waiting = sum(1 for t in tests if t["status"] in ("planned", "ran"))
    verdict, culprit = None, None
    if done:
        mid = statistics.median(r["gpm"] for r in done)
        top = max(done, key=lambda r: (r["week_gal"] or 0, r["gpm"]))
        culprit = top["zone"]
        verdict = (f"{top['label']} uses the most: {top['gpm']:.1f} gal/min, about {top['week_gal']:,} gallons a week"
                   + (f" ({top['share']:.0%} of the watering)." if top["share"] else ".")) if top["week_gal"] else \
            f"{top['label']} has the highest flow: {top['gpm']:.1f} gal/min."
        odd = [r for r in done if len(done) >= 3 and r["gpm"] > 1.6 * mid]
        if odd:
            verdict += " " + ", ".join(r["label"] for r in odd) + f" flows far above the others (middle zone {mid:.1f} gal/min): look for a broken head or a leak."
    return {"rows": rows, "waiting": waiting, "verdict": verdict, "culprit": culprit}


def pool_report(energy: list[dict], running: list[dict], started: datetime, rates: tuple[float, float] | None,
                skim_gpm: float) -> dict:
    """Whole days before and after the change. The day of the change counts for neither."""
    day0, today = started.date().isoformat(), date.today().isoformat()

    def avg(rows: list[dict]) -> dict | None:
        if not rows:
            return None
        n = len(rows)
        free, paid = sum(r["free_kwh"] for r in rows) / n, sum(r["paid_kwh"] for r in rows) / n
        return {"days": n, "kwh": round(free + paid, 1), "paid_kwh": round(paid, 1), "gallons": round(sum(r["gallons"] for r in rows) / n),
                "month": round((free * rates[0] + paid * rates[1]) * 30 / 100, 2) if rates else None}

    before = avg([r for r in energy if r["day"] < day0][-14:])
    after = avg([r for r in energy if day0 < r["day"] < today])
    skim = [s["gpm"] for s in running if s["t"] > started.isoformat() and s.get("target") is not None and s["target"] >= skim_gpm - 1 and s["gpm"]]
    reached = round(statistics.median(skim)) if len(skim) >= 2 else None
    verdict = None
    if before and after and after["days"] >= 2:
        if before["month"] is not None:
            d = before["month"] - after["month"]
            verdict = f"About ${after['month']:.0f} a month now, ${before['month']:.0f} before" + (f": ${d:.0f} less." if d >= 1 else f": ${-d:.0f} more." if d <= -1 else ".")
        else:
            verdict = f"{after['kwh']} kWh a day now, {before['kwh']} before."
    if reached is not None and reached < 0.9 * skim_gpm:
        verdict = f"{verdict or ''} Skimming only reaches {reached} of {skim_gpm:.0f} GPM: clean the filter and baskets, then check the skimmer valve.".strip()
    return {"before": before, "after": after, "skim_reached": reached, "skim_gpm": skim_gpm, "verdict": verdict}


def hvac_report(rows: list[dict], tmean: dict[str, float | None], side: str, started: datetime) -> dict:
    """Paid-hour run time per degree-day, before and after, so a cold snap doesn't look like a failed trial."""
    day0, today = started.date().isoformat(), date.today().isoformat()

    def per_dd(sel: list[dict]) -> dict | None:
        vals = []
        for r in sel:
            t = tmean.get(r["day"])
            dd = None if t is None else (65 - t if side == "heat" else t - 65)
            if dd is not None and dd >= MIN_DD:
                vals.append(r["paid_min"] / dd)
        return {"days": len(vals), "min_per_dd": round(statistics.median(vals), 1)} if vals else None

    before = per_dd([r for r in rows if r["day"] < day0][-14:])
    after = per_dd([r for r in rows if day0 < r["day"] < today])
    verdict = None
    if before and after and before["days"] >= 3 and after["days"] >= 3 and before["min_per_dd"]:
        ch = after["min_per_dd"] / before["min_per_dd"] - 1
        verdict = f"Paid-hour run time for the weather is {abs(ch):.0%} {'lower' if ch < 0 else 'higher'} than before."
    return {"before": before, "after": after, "verdict": verdict}


class Trials:
    def __init__(self, db, hub) -> None:
        self.db, self.hub = db, hub
        db.execute("""CREATE TABLE IF NOT EXISTS trials (
            id INTEGER PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL, started TEXT NOT NULL, ended TEXT,
            data TEXT NOT NULL)""")
        db.commit()
        self.coord = SOLO
        self._task: asyncio.Task | None = None
        self._busy = asyncio.Lock()       # a tick and a tap must not both change a setpoint

    # ---- storage ----
    def _row(self, r) -> dict:
        return {**dict(r), "data": json.loads(r["data"])}

    def all(self, limit: int = 30) -> list[dict]:
        return [self._row(r) for r in self.db.execute("SELECT * FROM trials ORDER BY started DESC, id DESC LIMIT ?", (limit,))]

    def get(self, trial_id: int) -> dict:
        r = self.db.execute("SELECT * FROM trials WHERE id = ?", (trial_id,)).fetchone()
        if r is None:
            raise HubError(404, "Unknown trial")
        return self._row(r)

    def open(self, kind: str) -> list[dict]:
        return [t for t in self.all(200) if t["kind"] == kind and t["status"] in OPEN]

    def add(self, kind: str, data: dict, now: datetime) -> dict:
        i = new_id()
        self.db.execute("INSERT INTO trials (id, kind, status, started, data) VALUES (?, ?, 'running', ?, ?)",
                        (i, kind, now.isoformat(timespec="seconds"), json.dumps(data)))
        self.db.commit()
        return self.get(i)

    def save(self, trial: dict, status: str | None = None, now: datetime | None = None) -> None:
        self.db.execute("UPDATE trials SET data = ?, status = ?, ended = COALESCE(?, ended) WHERE id = ?",
                        (json.dumps(trial["data"]), status or trial["status"], now.isoformat(timespec="seconds") if now else None, trial["id"]))
        self.db.commit()

    # ---- sprinklers ----
    def holding_sprinklers(self) -> bool:
        """The hub's own programs wait too while the zones are being tested."""
        return any(t["status"] == "running" and not t["data"].get("released") for t in self.open("sprinkler"))

    async def _sprinkler(self):
        d = next((d for d in await self.hub.rainbird.devices() if d.online), None)
        if d is None or not d.zones:
            raise HubError(409, "The sprinkler controller isn't answering. Try again in a minute.")
        return d

    async def start_sprinkler(self, minutes: int, now: datetime) -> dict:
        if any(t["status"] == "running" for t in self.open("sprinkler")):
            raise HubError(409, "A zone test is already running")
        if any(t["status"] == "planned" for t in self.hub.flowtests.tests()):
            raise HubError(409, "A flow test is already planned. Cancel it first.")
        device = await self._sprinkler()
        zones = [int(z["id"]) for z in device.zones]
        nights = nights_for(len(zones))
        if nights + 1 > 14:
            raise HubError(409, "Too many zones for one test")
        weather = self.hub.history.weather(now.date())
        for n in range(1, nights + 1):
            day = (now.date() + timedelta(days=n)).isoformat()
            low = night_low(weather.get(day) or {})
            if low is not None and low <= FREEZE_F:
                raise HubError(409, f"It may drop to about {low:.0f} °F on {day}. Wet walks and grass would freeze: try after the cold passes.")
        week = await self.hub.rainbird.past_runs(now.date(), now.date() + timedelta(days=6))
        weekly: dict[str, float] = {}
        for r in week:
            if r["minutes"] <= MAX_RUN_MIN:
                weekly[str(r["zone"])] = weekly.get(str(r["zone"]), 0) + r["minutes"]
        before = int(device.rain_delay or 0)
        await self.hub.rainbird.set_state(device.id, StateIn(rain_delay_days=max(before, nights + 1)))
        try:
            planned = self.hub.flowtests.schedule(zones, minutes, now, gap_hours=SOAK_HOURS)
        except Exception:
            await self.hub.rainbird.set_state(device.id, StateIn(rain_delay_days=before))
            raise
        ends = max(datetime.fromisoformat(t["start"]) for t in planned) + timedelta(minutes=minutes + 5)
        return self.add("sprinkler", {"tests": [t["id"] for t in planned], "minutes": minutes, "rain_delay": before, "device": device.id,
                                      "weekly_min": weekly, "ends": ends.isoformat(timespec="minutes"), "nights": nights}, now)

    async def _release(self, trial: dict, now: datetime) -> None:
        """Let the controller's programs run again, with whatever is left of the delay that was set before."""
        if trial["data"].get("released"):
            return
        gone = (now.date() - datetime.fromisoformat(trial["started"]).date()).days
        await self.hub.rainbird.set_state(trial["data"]["device"], StateIn(rain_delay_days=max(trial["data"]["rain_delay"] - gone, 0)))
        trial["data"]["released"] = True
        self.save(trial)

    def _tests(self, trial: dict) -> list[dict]:
        ids = trial["data"]["tests"]
        marks = ",".join("?" * len(ids))
        return [dict(r) for r in self.db.execute(f"SELECT * FROM flow_tests WHERE id IN ({marks})", ids)]

    # ---- heating and cooling ----
    async def _thermostat(self, device_id: str):
        devices, _ = await self.hub.devices(interactive=False)
        return next((d for d in devices if d.id == device_id and d.thermostat), None)

    async def start_hvac(self, device_id: str, side: str, offset: float, hours: tuple[int, int], now: datetime) -> dict:
        d = await self._thermostat(device_id)
        if d is None:
            raise HubError(404, "Unknown thermostat")
        if any(t["data"]["device"] == device_id for t in self.open("hvac")):
            raise HubError(409, f"{d.name} already has a change running. Undo it first.")
        return self.add("hvac", {"device": device_id, "name": d.name, "side": side, "offset": offset,
                                 "start_h": hours[0], "end_h": hours[1], "held": None, "last_day": None}, now)

    async def _restore(self, trial: dict) -> bool:
        """Put the previous setpoint back, unless someone (or the thermostat's schedule) has changed it since."""
        data, held = trial["data"], trial["data"]["held"]
        if not held:
            return True
        d = await self._thermostat(data["device"])
        if d is None or not d.online:
            return False
        current = d.thermostat.get(data["side"])
        if current is not None and abs(current - held["set"]) < 0.6 and not d.thermostat.get("eco"):
            await self._set(d, data["side"], held["was"])
        data["held"] = None
        self.save(trial)
        return True

    async def _set(self, d, side: str, value: float) -> None:
        th = d.thermostat
        both = th.get("mode") == "HEATCOOL"
        await self.hub.adapter_for(d.id).set_state(d.id, StateIn(
            heat_f=value if side == "heat" else (th.get("heat") if both else None),
            cool_f=value if side == "cool" else (th.get("cool") if both else None)))

    async def _tick_hvac(self, trial: dict, now: datetime) -> None:
        data = trial["data"]
        inside = data["start_h"] <= now.hour < data["end_h"]
        if not inside:
            await self._restore(trial)
            return
        today = now.date().isoformat()
        if data["held"] or data["last_day"] == today:
            return
        d = await self._thermostat(data["device"])
        side = data["side"]
        if d is None or not d.online or d.thermostat.get("eco") or d.thermostat.get("mode") not in (side.upper(), "HEATCOOL"):
            return
        was = d.thermostat.get(side)
        if was is None:
            return
        new = max(was - data["offset"], HEAT_FLOOR) if side == "heat" else min(was + data["offset"], COOL_CEILING)
        data["last_day"] = today
        if (new >= was) if side == "heat" else (new <= was):
            self.save(trial)              # already past the limit: nothing to gain today
            return
        data["held"] = {"was": was, "set": new}
        self.save(trial)                  # before the command, so a restart can always put it back
        try:
            await self._set(d, side, new)
        except Exception:
            data["held"] = data["last_day"] = None
            self.save(trial)
            raise

    # ---- all kinds ----
    async def tick(self, now: datetime) -> None:
        if not self.coord.leader():
            return
        async with self._busy:
            for t in self.open("hvac"):
                try:
                    await self._tick_hvac(t, now)
                except Exception as exc:  # noqa: BLE001 - the next minute tries again
                    log.warning("Trial on %s: %s", t["data"]["name"], exc)
            for t in self.open("sprinkler"):
                if now < datetime.fromisoformat(t["data"]["ends"]):
                    continue
                await self._release(t, now)
                if not any(x["status"] in ("planned", "ran") for x in self._tests(t)):
                    self.save(t, "done", now)

    async def undo(self, trial_id: int, now: datetime) -> dict:
        async with self._busy:
            t = self.get(trial_id)
            if t["status"] not in OPEN:
                raise HubError(409, "This one is already finished")
            if t["kind"] == "sprinkler":
                marks = ",".join("?" * len(t["data"]["tests"]))
                self.db.execute(f"DELETE FROM flow_tests WHERE status = 'planned' AND id IN ({marks})", t["data"]["tests"])
                self.db.commit()
                await self._release(t, now)
            elif t["kind"] == "hvac":
                if not await self._restore(t):
                    raise HubError(502, "The thermostat isn't answering, so its setting can't be put back yet. Try again in a minute.")
            else:
                raise HubError(400, "Undo the pool schedule from its own button")
            self.save(t, "undone", now)
            return self.get(trial_id)

    def keep(self, trial_id: int) -> dict:
        t = self.get(trial_id)
        if t["status"] != "running" or t["kind"] == "sprinkler":
            raise HubError(409, "There's nothing to keep")
        self.save(t, "kept")
        return self.get(trial_id)

    def close_pool(self, status: str, now: datetime) -> None:
        for t in self.open("pool"):
            self.save(t, status, now)

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick(datetime.now())
            except Exception as exc:  # noqa: BLE001
                log.warning("Trials: %s", exc)
            await asyncio.sleep(CHECK_SECONDS)

    def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
