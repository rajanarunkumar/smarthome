from datetime import date, datetime
from zoneinfo import ZoneInfo

from hub.adapters.leviton_adapter import TOTAL, daily_rows, hourly, series, shape, unit_scale
from hub.leviton import LevitonStore, match, summary
from hub.store import Store

TZ = ZoneInfo("America/Chicago")


def ms(y, m, d, h=0):
    return int(datetime(y, m, d, h, tzinfo=TZ).timestamp() * 1000)


WEEK = {  # keyed by device id, like the breaker answers aioleviton describes, plus the home's totals
    "iotSwitches": {
        "101": [{"x": 0, "timestamp": ms(2026, 12, 19), "energyConsumption": 0.4, "totalCost": 0.05},
                {"x": 1, "timestamp": ms(2026, 12, 20), "energyConsumption": 0.6}],
        "102": [{"x": 0, "timestamp": ms(2026, 12, 19), "energyConsumption": 0.1}],
    },
    "totals": [{"x": 0, "timestamp": ms(2026, 12, 19), "energyConsumption": 0.5},
               {"x": 1, "timestamp": ms(2026, 12, 20), "energyConsumption": 0.6}],
}
DAY = {"999": {"devices": [{"iotSwitchId": 101, "data": [{"x": h, "energyConsumption": 0.05} for h in range(24)]}]},
       "totals": [{"x": h, "timestamp": ms(2026, 12, 25, h), "energyConsumption": 0.07} for h in range(24)]}


def test_readings_are_found_under_each_switch_wherever_they_sit():
    found = series(WEEK, {"101", "102", TOTAL})
    assert len(found["101"]) == 2 and len(found["102"]) == 1 and len(found[TOTAL]) == 2
    nested = series(DAY, {"101", TOTAL})
    assert len(nested["101"]) == 24 and len(nested[TOTAL]) == 24


def test_daily_and_hourly_figures():
    rows = daily_rows(WEEK, {"101", "102", TOTAL}, TZ)
    assert {"switch_id": "101", "day": "2026-12-20", "value": 0.6} in rows
    today = daily_rows(DAY, {"101", TOTAL}, TZ, fallback_day=date(2026, 12, 25))
    by = {r["switch_id"]: r for r in today}
    assert round(by["101"]["value"], 2) == 1.2 and by["101"]["day"] == "2026-12-25"
    assert round(by[TOTAL]["value"], 2) == 1.68
    hrs = hourly(DAY, {TOTAL}, TZ)[TOTAL]
    assert hrs[0] == (0, 0.07) and hrs[-1][0] == 23
    assert unit_scale([1.8], None) == 1.0 and unit_scale([1800], "wh") == 0.001
    assert shape(WEEK)["totals"][0] == "2 item(s)"


def test_summary_matches_switches_to_home_assistant_lights(tmp_path):
    store = LevitonStore(Store(tmp_path / "hub.db").db)
    store.put([{"switch_id": "101", "day": "2026-12-20", "kwh": 0.6}, {"switch_id": "101", "day": "2026-12-01", "kwh": 1.0},
               {"switch_id": "102", "day": "2026-12-24", "kwh": 0.2}])
    switches = [{"id": "101", "name": "Kitchen Lights"}, {"id": "102", "name": "Porch"}]
    ids = match(switches, [{"id": "ha:light.kitchen_lights", "kind": "light", "name": "Kitchen lights"}])
    assert ids == {"101": "ha:light.kitchen_lights", "102": "leviton:102"}
    out = summary(store, switches, {"101": {"kwh": 0.3, "hours": [(7, 0.3)]}}, ids, date(2026, 12, 25), 15.0)
    k = out["switches"][0]
    assert k["name"] == "Kitchen Lights" and k["today_kwh"] == 0.3 and k["week_kwh"] == 0.6 and k["month_kwh"] == 1.6
    assert out["total"]["month_kwh"] == 1.8 and out["total"]["month_cost"] == 0.27   # no total from Leviton: switches added up


def test_sign_in_asks_for_a_code_then_finds_the_home_and_switches(tmp_path, monkeypatch):
    import asyncio, json
    import httpx
    import pytest
    from hub.adapters import leviton_adapter as lev
    from hub.config import Secrets
    from hub.models import HubError
    monkeypatch.setattr(lev, "GAP", 0)

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path.removeprefix("/api")
        if path == "/Person/login":
            body = json.loads(req.content)
            return httpx.Response(406) if "code" not in body else httpx.Response(200, json={"id": "tok", "userId": 7, "ttl": 1})
        assert req.headers["authorization"] == "tok"
        return httpx.Response(200, json={
            "/Person/7/residentialPermissions": [{"id": 1, "residentialAccountId": 5}],
            "/ResidentialAccounts/5/residences": [{"id": 9, "timezone": {"id": "America/Chicago"}}],
            "/Residences/9/iotSwitches": [{"id": 101, "name": "Kitchen", "model": "D26HD", "power": "ON"}],
        }[path])

    a = lev.LevitonAdapter(Secrets(tmp_path / "secrets.json"))
    a._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(HubError) as e:
        asyncio.run(a.connect("me@example.invalid", "pw"))
    assert e.value.status == 428
    out = asyncio.run(a.connect("me@example.invalid", "pw", "123456"))
    assert out == {"connected": True, "switches": 1}
    assert a.config["residence_id"] == 9 and a.config["timezone"] == "America/Chicago" and a.switches[0]["on"]
