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


def test_switch_answers_by_serial_fill_every_day(tmp_path, monkeypatch):
    """The live answer: grouped by serial number, a week covers the 7 days before startDay, an hour is named by its end."""
    import asyncio
    from datetime import timedelta
    import httpx
    from hub.adapters import leviton_adapter as lev
    from hub.config import Secrets
    monkeypatch.setattr(lev, "GAP", 0)
    today = date(2026, 12, 28)

    def handler(req):
        if req.url.path.endswith("iotSwitches"):
            return httpx.Response(200, json=[{"id": 101, "serial": "1000_AA", "name": "Kitchen counter", "estimatedWattage": 50}])
        start = date.fromisoformat(req.url.params["startDay"])
        if req.url.path.endswith("ForWeek"):
            pts = [{"x": i + 1, "timestamp": str(start - timedelta(days=7 - i)), "energyConsumption": 1.2} for i in range(7)]
        else:
            pts = [{"x": h + 1, "timestamp": f"{start} {h:02d}:00:00.000000000", "energyConsumption": 0.05 if h == 8 else 0} for h in range(24)]
        return httpx.Response(200, json={"1000_AA": {"totals": pts}, "totals": pts})
    a = lev.LevitonAdapter(Secrets(tmp_path / "secrets.json"))
    a.secrets.set("leviton", {"token": "tok", "residence_id": 9})
    a._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    store = LevitonStore(Store(tmp_path / "hub.db").db)
    store.put([{"switch_id": "total", "day": "2026-12-20", "kwh": 0.3}])
    assert store.weeks_needed(today) == 9                       # only totals so far: fetch the history per switch
    store.put(asyncio.run(a.daily(weeks=2, today=today)))
    assert [r["day"] for r in store.rows(date(2026, 1, 1)) if r["switch_id"] == "101"] == [f"2026-12-{d}" for d in range(14, 29)]
    assert store.weeks_needed(today) == 1 and store.weeks_needed(date(2027, 1, 6)) == 2
    assert [h for h, v in a.today["101"]["hours"] if v] == [7] and a.today["101"]["kwh"] == 0.05
    assert "1000_AA" not in str(a.last_raw)

    ids = {"101": "ha:light.kitchen_counter"}
    s = summary(store, a.switches, a.today, ids, today, 10.0, days=14)["switches"][0]
    assert (s["month_kwh"], s["month_cost"], s["all_day"], s["watts"]) == (15.65, 1.56, 13, 50)
    out = summary(store, a.switches, a.today, ids, today, 10.0, days=14, entered={"ha:light.kitchen_counter": 25})
    assert (out["switches"][0]["month_kwh"], out["switches"][0]["all_day"], out["total"]["month_kwh"]) == (7.82, 13, 7.82)
    assert store.home_days(date(2026, 12, 27), today, {}) == {"2026-12-27": 1.2, "2026-12-28": 0.05}   # not counted twice


def test_cost_uses_the_day_average_not_the_price_right_now(monkeypatch):
    from hub import app as app_module
    monkeypatch.setattr(app_module, "electricity_price", lambda hub, t: (3.0 if t.hour >= 20 or t.hour < 4 else 18.0, 0.0))
    assert app_module.average_cents(None, datetime(2026, 12, 28, 21)) == app_module.average_cents(None, datetime(2026, 12, 28, 9)) == 13.0


def test_api_token_is_checked_before_it_is_saved_and_never_shown(tmp_path):
    import asyncio
    import httpx
    import pytest
    from hub.adapters import leviton_adapter as lev
    from hub.config import Secrets
    from hub.models import HubError

    def handler(req):
        assert str(req.url) == "https://lev-api-svc.cloud.leviton.com/api/user"
        return httpx.Response(200 if req.headers["authorization"] == "Personal good-token-123" else 401, json={})
    a = lev.LevitonAdapter(Secrets(tmp_path / "secrets.json"))
    a._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    for bad in ("wrong-token-123", "has a space"):
        with pytest.raises(HubError) as e:
            asyncio.run(a.save_token(bad))
        assert e.value.status == 400 and bad not in e.value.message and a.secrets.get("leviton_token") is None
    asyncio.run(a.save_token(" Personal good-token-123\n"))
    status = asyncio.run(a.status())
    assert a.secrets.get("leviton_token") == "good-token-123" and status["token"] is True and "good-token" not in str(status)
    assert not status["connected"]      # the token alone doesn't switch the usage over
