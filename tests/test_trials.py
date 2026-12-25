"""Trying a schedule: each one keeps what was there before and puts it back."""
import asyncio
import sqlite3
from datetime import date, datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from hub.flowtest import FlowTests, measure, plan
from hub.models import HubError
from hub.trials import Trials, hvac_report, pool_report, zone_report

NOW = datetime(2026, 7, 10, 15, 0)


class Rain:
    def __init__(self):
        self.delay, self.sent = 1, []

    async def devices(self):
        return [NS(id="rainbird:controller", online=True, rain_delay=self.delay, zones=[{"id": str(z)} for z in range(1, 6)])]

    async def past_runs(self, a, b):
        return [{"zone": 1, "minutes": 20}, {"zone": 1, "minutes": 20}, {"zone": 2, "minutes": 1311}, {"zone": 3, "minutes": 10}]

    async def set_state(self, device_id, state):
        self.sent.append(state)
        if state.rain_delay_days is not None:
            self.delay = state.rain_delay_days

    def zone_label(self, z):
        return f"Zone {z}"


def make(weather=None, thermostat=None):
    db = sqlite3.connect(":memory:"); db.row_factory = sqlite3.Row
    rain, sent = Rain(), []
    dev = NS(id="nest:a", name="Upstairs", online=True, thermostat=thermostat)

    async def set_state(device_id, state):
        sent.append(state)
        for side, v in (("heat", state.heat_f), ("cool", state.cool_f)):
            if v is not None:
                dev.thermostat[side] = v

    async def devices(interactive=True):
        return [dev], []
    hub = NS(rainbird=rain, flowtests=FlowTests(db, rain), history=NS(weather=lambda since: weather or {}),
             devices=devices, adapter_for=lambda i: NS(set_state=set_state))
    return Trials(db, hub), hub, sent, dev


def test_zones_run_alone_hours_apart_and_the_programs_come_back():
    trials, hub, _, _ = make()

    async def go():
        t = await trials.start_sprinkler(10, NOW)
        starts = sorted(x["start"] for x in hub.flowtests.tests())
        assert starts == ["2026-07-11T00:05", "2026-07-11T02:05", "2026-07-11T04:05", "2026-07-12T00:05", "2026-07-12T02:05"]
        assert hub.rainbird.delay == 3 and trials.holding_sprinklers()            # programs held for both nights
        assert t["data"]["weekly_min"] == {"1": 40, "3": 10}                      # the 22-hour misread isn't counted
        with pytest.raises(HubError):
            await trials.start_sprinkler(10, NOW)
        await trials.tick(datetime(2026, 7, 11, 12, 0))
        assert hub.rainbird.delay == 3                                            # still between nights
        await trials.tick(datetime(2026, 7, 12, 3, 0))
        assert hub.rainbird.delay == 0 and not trials.holding_sprinklers()        # the old 1-day delay is long over
        assert trials.get(t["id"])["status"] == "running"                         # readings still to come
        trials.db.execute("UPDATE flow_tests SET status = 'measured', gpm = 10")
        await trials.tick(datetime(2026, 7, 13, 3, 0))
        assert trials.get(t["id"])["status"] == "done"
    asyncio.run(go())


def test_stopping_a_zone_test_puts_the_rain_delay_back():
    trials, hub, _, _ = make()

    async def go():
        t = await trials.start_sprinkler(10, NOW)
        await trials.undo(t["id"], NOW)
        assert hub.rainbird.delay == 1 and not hub.flowtests.tests()
    asyncio.run(go())


def test_no_zone_test_on_a_freezing_night():
    trials, hub, _, _ = make(weather={"2026-07-12": {"tmean_f": 40, "tmax_f": 52}})
    with pytest.raises(HubError, match="freeze"):
        asyncio.run(trials.start_sprinkler(10, NOW))
    assert hub.rainbird.sent == [] and not hub.flowtests.tests()


def test_zone_report_names_the_culprit():
    tests = [{"zone": z, "start": f"2026-07-11T0{z}:05", "status": "measured", "gpm": g, "note": None} for z, g in ((1, 10), (2, 30), (3, 11))]
    r = zone_report(tests, {1: 60, 2: 60, 3: 60}, lambda z: f"Zone {z}")
    assert r["culprit"] == 2 and "Zone 2 uses the most" in r["verdict"] and "broken head" in r["verdict"]
    assert [x["week_gal"] for x in r["rows"]] == [600, 1800, 660]


def test_a_meter_clock_an_hour_behind_still_measures_the_zone():
    base = {f"2026-07-{d:02d}T{h:02d}": 1.0 for d in range(5, 11) for h in range(6)}
    test = {"start": "2026-07-11T02:05", "minutes": 10}
    hourly = {**base, "2026-07-11T02": 1.0, "2026-07-11T03": 151.0}
    assert measure(test, hourly, set()) is None
    assert measure(test, hourly, set(), others={"2026-07-11T04"})["gpm"] == 15
    assert measure(test, hourly, set(), others={"2026-07-11T03"}) is None         # that hour belongs to another zone
    assert [p["start"][11:] for p in plan([1, 2, 3], 5, date(2026, 7, 11))] == ["00:05", "01:05", "02:05"]


def test_heat_setback_goes_back_to_what_it_was():
    trials, _, sent, dev = make(thermostat={"mode": "HEAT", "heat": 70.0, "cool": None, "eco": False})

    async def go():
        t = await trials.start_hvac("nest:a", "heat", 2, (4, 8), NOW)
        await trials.tick(NOW)
        assert sent == []
        await trials.tick(datetime(2026, 7, 11, 4, 1)); await trials.tick(datetime(2026, 7, 11, 5, 0))
        assert dev.thermostat["heat"] == 68 and len(sent) == 1
        await trials.tick(datetime(2026, 7, 11, 8, 0))
        assert dev.thermostat["heat"] == 70 and len(sent) == 2
        await trials.tick(datetime(2026, 7, 12, 4, 0))
        dev.thermostat["heat"] = 72.0                                             # someone turned it up
        await trials.tick(datetime(2026, 7, 12, 6, 0)); await trials.tick(datetime(2026, 7, 12, 8, 0))
        assert dev.thermostat["heat"] == 72 and len(sent) == 3
        await trials.tick(datetime(2026, 7, 13, 4, 0))
        assert dev.thermostat["heat"] == 70
        await trials.undo(t["id"], datetime(2026, 7, 13, 5, 0))                   # undone in the middle
        assert dev.thermostat["heat"] == 72 and trials.get(t["id"])["status"] == "undone"
        await trials.tick(datetime(2026, 7, 14, 4, 0))
        assert dev.thermostat["heat"] == 72
    asyncio.run(go())


def test_the_wrong_mode_or_a_limit_leaves_the_thermostat_alone():
    async def go():
        for th in ({"mode": "OFF", "heat": 70.0}, {"mode": "COOL", "heat": 70.0, "cool": 75.0}, {"mode": "HEAT", "heat": 61.0}, {"mode": "HEAT", "heat": 70.0, "eco": True}):
            trials, _, sent, _ = make(thermostat=dict(th))
            await trials.start_hvac("nest:a", "heat", 2, (4, 8), NOW)
            await trials.tick(datetime(2026, 7, 11, 4, 1))
            assert sent == []
    asyncio.run(go())


def test_pool_and_hvac_reports_compare_whole_days_either_side():
    today = date.today()
    day = lambda n: (today - timedelta(days=n)).isoformat()
    started = datetime.combine(today - timedelta(days=5), datetime.min.time()).replace(hour=15)
    energy = [{"day": day(n), "free_kwh": 9, "paid_kwh": 10 if n >= 5 else 0, "gallons": 40000 if n >= 5 else 20000} for n in range(12, -1, -1)]
    running = [{"t": day(2) + f"T2{h}:00:00", "gpm": 44, "target": 55} for h in range(3)]
    r = pool_report(energy, running, started, (7.4, 31.1), 55)
    assert r["before"]["days"] == 7 and r["after"]["days"] == 4 and r["after"]["paid_kwh"] == 0
    assert "$93 less" in r["verdict"] and "44 of 55 GPM" in r["verdict"]
    rows = [{"day": day(n), "paid_min": 200 if n >= 5 else 150} for n in range(12, -1, -1)]
    h = hvac_report(rows, {day(n): 45 for n in range(13)}, "heat", started)
    assert h["verdict"] == "Paid-hour run time for the weather is 25% lower than before."
