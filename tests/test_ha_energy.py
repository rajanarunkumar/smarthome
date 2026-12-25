"""The hub sends electricity and water to Home Assistant's Energy dashboard."""

import asyncio
import sqlite3

from hub.ha_energy import HaEnergy


class Settings(dict):
    def set(self, k, v):
        self[k] = v


class FakeHa:
    def __init__(self, prefs=None):
        self.connected, self.calls, self.prefs = True, [], prefs

    async def _call(self, msg, timeout=20):
        self.calls.append(msg)
        if msg["type"] == "energy/get_prefs":
            if self.prefs is None:
                raise RuntimeError("No prefs")
            return self.prefs
        if msg["type"] == "energy/save_prefs":
            self.prefs = {k: v for k, v in msg.items() if k != "type"}


def db():
    d = sqlite3.connect(":memory:")
    d.executescript("CREATE TABLE energy_interval (slot TEXT PRIMARY KEY, kwh REAL NOT NULL);"
                    "CREATE TABLE water_hourly (hour TEXT PRIMARY KEY, gallons REAL NOT NULL);")
    for h in range(10):
        for m in ("00", "15", "30", "45"):
            d.execute("INSERT INTO energy_interval VALUES (?, 0.25)", (f"2026-12-20T{h:02d}:{m}",))
        d.execute("INSERT INTO water_hourly VALUES (?, ?)", (f"2026-12-20T{h:02d}", 5.0))
    return d


def imports(ha, key):
    return [m for m in ha.calls if m["type"] == "recorder/import_statistics" and m["metadata"]["statistic_id"] == f"smarthome:{key}"]


def test_sends_hourly_running_totals_and_sets_up_the_dashboard():
    ha, store = FakeHa(), db()
    out = asyncio.run(HaEnergy(ha, store, Settings()).sync())
    [elec] = imports(ha, "electricity")
    assert elec["metadata"]["unit_of_measurement"] == "kWh" and elec["metadata"]["has_sum"]
    assert elec["stats"][0] == {"start": "2026-12-20T00:00:00-06:00", "state": 1.0, "sum": 1.0}
    assert elec["stats"][-1]["sum"] == 10.0 and len(elec["stats"]) == 10
    assert imports(ha, "water")[0]["stats"][-1]["sum"] == 50.0
    assert out["dashboard"] == ["electricity", "water"]
    grid, water = ha.prefs["energy_sources"]
    assert grid["stat_energy_from"] == "smarthome:electricity" and water["stat_energy_from"] == "smarthome:water"


def test_later_syncs_send_the_last_week_and_leave_the_dashboard_alone():
    mine = {"energy_sources": [{"type": "grid", "flow_from": [{"stat_energy_from": "sensor.my_meter"}], "flow_to": []}], "device_consumption": []}
    ha, store, settings = FakeHa(prefs=mine), db(), Settings()
    sync = HaEnergy(ha, store, settings)
    asyncio.run(sync.sync())
    assert ha.prefs["energy_sources"][0]["flow_from"][0]["stat_energy_from"] == "sensor.my_meter"   # their grid source kept
    assert [s["type"] for s in ha.prefs["energy_sources"]] == ["grid", "water"]
    for h in range(10, 200):
        store.execute("INSERT INTO water_hourly VALUES (?, 1.0)", (f"2026-12-{20 + h // 24:02d}T{h % 24:02d}",))
    ha.calls.clear()
    asyncio.run(sync.sync())
    sent = imports(ha, "water")[0]["stats"]
    assert len(sent) == 7 * 24 and sent[-1]["sum"] == 50.0 + 190                      # totals still count from the start
    store.execute("INSERT INTO water_hourly VALUES ('2026-12-19T23', 2.0)")            # older data shifts every total
    ha.calls.clear()
    asyncio.run(sync.sync())
    assert len(imports(ha, "water")[0]["stats"]) == 201


def test_nothing_when_home_assistant_is_offline():
    ha = FakeHa()
    ha.connected = False
    assert asyncio.run(HaEnergy(ha, db(), Settings()).sync())["ok"] is False and ha.calls == []


def test_electricity_cost_uses_paid_and_free_hour_prices_and_joins_the_grid_source():
    from datetime import datetime as dt
    ha, store = FakeHa(), db()          # 1 kWh an hour from midnight to 9 AM

    def price(t: dt):                   # free 8 PM–4 AM: 5¢ delivery only; paid: 20¢; $0.01 an hour fixed
        return (5.0 if t.hour < 4 else 20.0), 0.01
    asyncio.run(HaEnergy(ha, store, Settings(), price=price).sync())
    [cost] = imports(ha, "electricity_cost")
    assert cost["metadata"]["unit_of_measurement"] == "USD"
    assert cost["stats"][0]["sum"] == 0.06                                   # 1 kWh × 5¢ + 1¢
    assert cost["stats"][-1]["sum"] == round(4 * 0.06 + 6 * 0.21, 4)        # 4 free hours, 6 paid
    assert ha.prefs["energy_sources"][0]["stat_cost"] == "smarthome:electricity_cost"


def test_cost_is_added_to_a_grid_source_the_hub_set_up_earlier():
    ours = {"energy_sources": [{"type": "grid", "stat_energy_from": "smarthome:electricity", "stat_cost": None}], "device_consumption": []}
    ha = FakeHa(prefs=ours)
    out = asyncio.run(HaEnergy(ha, db(), Settings(), price=lambda t: (10.0, 0)).sync())
    assert "electricity cost" in out["dashboard"] and ha.prefs["energy_sources"][0]["stat_cost"] == "smarthome:electricity_cost"
