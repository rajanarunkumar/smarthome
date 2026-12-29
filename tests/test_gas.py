"""Atmos Energy gas: signing in, the daily spreadsheet, and the gas insights."""

import asyncio
import sqlite3
from datetime import date, timedelta

import httpx
import pytest

from hub.adapters import atmos_adapter
from hub.adapters.atmos_adapter import AtmosAdapter, check_page, parse_daily_xls, parse_form
from hub.config import Secrets
from hub.gas import GasStore, build_gas, fit
from hub.models import HubError

LOGIN = '<html><form><input type="hidden" name="formId" value="abc123"><input type="text" name="username" value="">' \
        '<input type="password" name="password" value=""></form></html>'
LANDING = '<html><h1>Account summary</h1></html>'
DAILY = '<html><select name="billingPeriod"><option value="Current">Current</option><option value="December,2026">Dec</option>' \
        '<option value="November,2026">Nov</option></select></html>'


def test_page_parsing_and_error_pages():
    f = parse_form(LOGIN + '<a href="/accountcenter/landing/singleAccount.html?accountNumber=1234567">A</a>' + DAILY)
    assert f.inputs["formId"] == "abc123" and f.accounts == ["1234567"] and f.periods == ["December,2026", "November,2026"]
    check_page("https://www.atmosenergy.com/x", b"\xd0\xcf\x11\xe0 an xls file")          # not HTML: fine
    with pytest.raises(HubError) as e:
        check_page("https://www.atmosenergy.com/accountcenter/logon/login.html", LOGIN.encode())
    assert e.value.status == 401
    with pytest.raises(HubError):
        check_page("https://www.atmosenergy.com/x", b"<html>Invalid username or password</html>")


class FakeBook:
    datemode = 0

    def __init__(self, rows):
        self.rows = rows

    def sheet_by_index(self, i):
        rows = self.rows
        return type("S", (), {"nrows": len(rows), "row_values": lambda self, r: rows[r]})()


def test_daily_spreadsheet(monkeypatch):
    rows = [["Daily usage report", "", "", ""], ["Weather Date", "Consumption", "Avg Temp", "Billing Month"],
            ["12/20/2026", "9", "41", "Jan 27"], [46377.0, 7.0, 45.0, "Jan 27"], ["Total", "16", "", ""]]
    monkeypatch.setattr(atmos_adapter.xlrd, "open_workbook", lambda file_contents: FakeBook(rows))
    assert parse_daily_xls(b"x") == [{"day": "2026-12-20", "ccf": 9.0, "avg_temp_f": 41.0, "billing_month": "Jan 27"},
                                    {"day": "2026-12-21", "ccf": 7.0, "avg_temp_f": 45.0, "billing_month": "Jan 27"}]


def test_sign_in_then_download_every_period(tmp_path, monkeypatch):
    seen = []

    def handler(req: httpx.Request):
        seen.append((req.method, req.url.path, dict(req.url.params)))
        if req.url.path.endswith("login.html"):
            return httpx.Response(200, text=LOGIN)
        if req.url.path.endswith("authenticate.html"):
            body = req.content.decode()
            assert "formId=abc123" in body and "username=me%40example.com" in body
            return httpx.Response(200, text=LANDING)
        if req.url.path.endswith("dailyUsage.html"):
            return httpx.Response(200, text=DAILY)
        if req.url.path.endswith("dailyUsageDownload.html"):
            return httpx.Response(200, content=req.url.params["billingPeriod"].encode())
        return httpx.Response(200, text=LANDING)
    monkeypatch.setattr(atmos_adapter, "GAP", 0)
    monkeypatch.setattr(atmos_adapter, "parse_daily_xls", lambda content: [
        {"day": {"Current": "2026-12-22", "December,2026": "2026-12-01", "November,2026": "2026-11-01"}[content.decode()],
         "ccf": 3.0, "avg_temp_f": 50.0, "billing_month": None}])
    a = AtmosAdapter(Secrets(tmp_path / "s.json"))
    a._http = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    out = asyncio.run(a.connect("me@example.com", "pw"))
    assert out["connected"] and a.secrets.get("atmos")["email"] == "me@example.com"
    rows = asyncio.run(a.daily(back=5))
    assert [r["day"] for r in rows] == ["2026-11-01", "2026-12-01", "2026-12-22"]
    assert ("GET", "/accountcenter/usagehistory/dailyUsageDownload.html", {"billingPeriod": "November,2026"}) in seen
    [dev] = asyncio.run(a.devices())
    assert dev.id == "atmos:gas" and dev.kind == "meter" and dev.media == "Latest day 3 CCF"


def history(days=400, base=1.5, per_hdd=0.25, today=date(2026, 12, 25)):
    rows = []
    for i in range(days):
        d = today - timedelta(days=days - i)
        t = 60 + 25 * (1 if d.month in (6, 7, 8, 9) else -0.6 if d.month in (12, 1, 2) else 0.2)
        rows.append({"day": d.isoformat(), "ccf": round(base + per_hdd * max(65 - t, 0), 2), "avg_temp_f": t, "billing_month": None})
    return rows


def test_always_on_and_heating_are_separated():
    m = fit([{**r, "temp": r["avg_temp_f"]} for r in history()])
    assert m["base"] == 1.5 and abs(m["per_hdd"] - 0.25) < 0.01


def test_insights_flag_more_gas_than_the_weather_explains_and_the_furnace_rate():
    today = date(2026, 12, 25)
    rows = history(today=today)
    for r in rows[-10:]:
        r["ccf"] = round(r["ccf"] * 1.5, 2)                      # the last 10 days burn 50% more
    heat = {r["day"]: 300.0 for r in rows[-28:]}                 # 5 hours of heating a day
    g = build_gas(rows, {}, heat, 28, today)
    titles = [r["title"] for r in g["recommendations"]]
    assert any(t.startswith("Always-on gas: about 1.5 CCF") for t in titles)
    assert any("more gas than the weather explains" in t for t in titles)
    assert any(t.startswith("The furnace burns about") for t in titles) and g["summary"]["ccf_per_heat_hour"] > 0
    assert any("same weeks last year" in t for t in titles)
    day = g["series"][-1]
    assert day["always_on"] == 1.5 and day["heating"] == round(day["ccf"] - 1.5, 2)


def test_store_upserts():
    s = GasStore(sqlite3.connect(":memory:"))
    s.put([{"day": "2026-12-01", "ccf": 3.0, "avg_temp_f": 50.0, "billing_month": "Dec 26"}])
    s.put([{"day": "2026-12-01", "ccf": 4.0, "avg_temp_f": None, "billing_month": None}])
    assert s.rows() == [{"day": "2026-12-01", "ccf": 4.0, "avg_temp_f": 50.0, "billing_month": "Dec 26"}] and s.count() == 1


def test_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTHOME_HOME", str(tmp_path))
    from fastapi.testclient import TestClient
    from hub import app as app_module
    with TestClient(app_module.app) as client:
        hub = app_module.app.state.hub
        token = {"Authorization": f"Bearer {hub.secrets.access_token()}"}
        assert client.get("/api/gas", headers=token).json()["has_gas"] is False
        hub.gas.put(history(days=60, today=date.today()))
        g = client.get("/api/gas?days=28", headers=token).json()
        assert g["has_gas"] and len(g["series"]) == 28
        assert client.post("/api/atmos/account", json={"username": "me@example.com", "password": "x", "account": "abc"}, headers=token).status_code == 422


def test_impossible_days_are_set_aside():
    today = date(2026, 12, 25)
    rows = history(today=today)
    rows[-3]["ccf"] = 8818.0                                   # a new meter's first reading
    g = build_gas(rows, {}, {}, 28, today)
    assert all(r["ccf"] < 100 for r in g["series"]) and g["summary"]["total_ccf"] < 200
    assert any("set aside" in r["title"] and "8,818" in r["text"] for r in g["recommendations"])


@pytest.mark.parametrize("recovers", [True, False])
def test_an_expired_session_that_answers_with_a_web_page_signs_in_again(tmp_path, monkeypatch, recovers):
    signins, downloads = [], []

    def handler(req):
        path = req.url.path
        if path.endswith("authenticate.html"):
            signins.append(1)
        if path.endswith("dailyUsageDownload.html"):
            downloads.append(1)
            if len(signins) < 2 or not recovers:
                return httpx.Response(200, text="<!DOCTYPE html><html><title>Account Center</title></html>")
            return httpx.Response(200, content=b"the file")
        return httpx.Response(200, text=LOGIN if path.endswith("login.html") else LANDING)
    monkeypatch.setattr(atmos_adapter, "GAP", 0)
    monkeypatch.setattr(atmos_adapter, "parse_daily_xls",
                        lambda content: [{"day": "2026-12-22", "ccf": 3.0, "avg_temp_f": 50.0, "billing_month": None}])
    a = AtmosAdapter(Secrets(tmp_path / "s.json"))
    a.secrets.set("atmos", {"email": "me@example.com", "password": "pw", "account": None})
    a._http = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)

    async def go():
        [dev] = await a.devices()
        assert dev.online is recovers and len(signins) == 2 and len(downloads) == 2
        await a.devices()                                # a failure isn't retried at once
        assert len(downloads) == 2
    asyncio.run(go())
