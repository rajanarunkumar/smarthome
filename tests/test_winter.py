"""Winter mode: programs stay off while the lawn is dormant, and an alert when something waters anyway."""

import asyncio
import sqlite3
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from hub.history import HistoryStore, build_insights
from hub.irrigation import SmartPrograms
from hub.winter import status, watered

NOW = datetime(2026, 12, 28, 22, 0)
label = lambda z: f"Zone {z}"


def weather(temp, today=NOW.date(), days=14):
    return {(today - timedelta(days=n)).isoformat(): {"tmean_f": temp} for n in range(1, days + 1)}


def store():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    return HistoryStore(db)


def meter(st, watering=(10, 21), gallons=330.0, last=NOW.date(), stopped=0):
    """28 days of household use, with sprinklers every other day until `stopped` days ago."""
    rows = []
    for n in range(28):
        d = last - timedelta(days=n)
        for h in range(24):
            g = 20.0 if h in (8, 19) else 3.0
            rows.append((f"{d}T{h:02d}", g + (gallons if h in watering and n % 2 == 0 and n >= stopped else 0)))
    st.put_water_hourly(rows)


@pytest.mark.parametrize("mode,temp,days,active", [
    ("auto", 46, 14, True), (None, 46, 14, True), ("auto", 62, 14, False), ("auto", 46, 3, False),
    ("on", 80, 14, True), ("off", 30, 14, False)])
def test_when_winter_mode_is_active(mode, temp, days, active):
    s = status(mode, weather(temp, days=days), NOW.date())
    assert s["active"] is active and s["mode"] == (mode or "auto")


def test_programs_do_not_start_by_themselves_in_winter_but_run_now_does():
    ran = []

    class RB:
        def run_sequence(self, zones, source="hub"):
            ran.append(zones)
    st = store()
    p = SmartPrograms(st.db, st, RB())
    prog = p.save({"name": "Lawn", "starts": ["05:00"], "days": ["tue"], "zones": [{"zone": 1, "minutes": 10}], "smart": False})
    at = datetime(2026, 12, 29, 5, 0)
    p.winter = lambda: {"active": True, "reason": "cold"}
    assert asyncio.run(p.run_due(at)) == [] and not ran
    assert p.decisions()[0]["reason"] == "Skipped: winter mode, cold"
    p.start_program(prog, at)
    assert len(ran) == 1
    p.winter = lambda: {"active": False, "reason": ""}
    assert asyncio.run(p.run_due(at + timedelta(days=7))) == [prog["id"]]


def test_a_run_on_the_controller_raises_the_alert_and_one_asked_for_does_not():
    st = store()
    st.log_run(NOW - timedelta(days=1), 6, 27, "hub")
    assert watered(st, label, NOW) is None
    st.log_run(datetime(2026, 12, 26, 9, 0), 2, 1.1)
    st.log_run(datetime(2026, 12, 26, 10, 1), 6, 27)
    a = watered(st, label, NOW)
    assert "Zone 6 ran 27 min on Sat, Dec 26 at 10:01 AM, and 1 other zone ran that day." in a["text"]
    assert watered(st, label, NOW + timedelta(days=4)) is None


def test_the_meter_raises_it_while_the_controller_is_offline_and_it_clears_when_the_watering_stops():
    st = store()
    meter(st)
    a = watered(st, label, NOW)
    assert "jumped by about 330 gallons on Mon, Dec 28 at 9:00 PM" in a["text"] and "OFF" in a["text"]
    st = store()
    meter(st, stopped=5)
    assert watered(st, label, NOW) is None


def test_household_use_baths_and_runs_from_the_hub_are_not_sprinklers():
    st = store()
    meter(st, gallons=60)                                     # recurring, but too small for sprinklers
    assert watered(st, label, NOW) is None
    st = store()
    meter(st, watering=(10,), stopped=5)
    st.put_water_hourly([("2026-12-27T10", 200.0)])
    assert watered(st, label, NOW) is not None
    baths = [{"start": "2026-12-27T09:45", "end": "2026-12-27T11:00"}]
    assert watered(st, label, NOW, events=baths) is None
    st.log_run(datetime(2026, 12, 27, 10, 5), 1, 15, "hub")
    assert watered(st, label, NOW) is None


def test_the_advice_never_asks_a_dormant_lawn_for_more_water():
    st = store()
    today = NOW.date()
    st.put_weather([{"day": (today - timedelta(days=n)).isoformat(), "rain_in": 0, "et0_in": 0.1, "tmax_f": 60, "tmean_f": 46, "forecast": 0}
                    for n in range(28)])
    for n in range(0, 28, 2):
        st.log_run(datetime.combine(today - timedelta(days=n), datetime.min.time()).replace(hour=5), 1, 5)
    kw = dict(days=28, today=today, measured={1: {"gpm": 5.0, "tests": 1}})
    assert any("underwatered" in r["title"] for r in build_insights(st, label, {1: 2000}, **kw)["recommendations"])
    d = build_insights(st, label, {1: 2000}, dormant=True, **kw)
    assert d["need_week_in"] == 0 and [r["title"] for r in d["recommendations"]] == ["The lawn is dormant and needs no regular watering"]


def test_home_shows_the_alert_and_the_setting_is_kept(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTHOME_HOME", str(tmp_path))
    from hub import app as app_module
    with TestClient(app_module.app) as client:
        hub = app_module.app.state.hub
        h = {"Authorization": f"Bearer {hub.secrets.access_token()}"}
        hub.history.log_run(datetime.now() - timedelta(hours=5), 6, 27)
        titles = lambda: [a["title"] for a in client.get("/api/home", headers=h).json()["alerts"]]
        assert "Sprinklers ran in winter mode" not in titles()          # no weather yet: automatic stays off
        assert client.put("/api/irrigation/winter", json={"mode": "on"}, headers=h).json()["alert"]
        assert titles()[0] == "Sprinklers ran in winter mode"
        assert client.get("/api/irrigation/programs", headers=h).json()["winter"]["active"]
        assert client.get("/api/insights", headers=h).json()["winter"]["alert"]
        assert client.put("/api/irrigation/winter", json={"mode": "maybe"}, headers=h).status_code == 400
        client.put("/api/irrigation/winter", json={"mode": "off"}, headers=h)
        assert "Sprinklers ran in winter mode" not in titles()
