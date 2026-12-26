from datetime import datetime, timedelta

from hub.waterevents import measure

DAY = datetime(2026, 12, 26)
BATHS = {"start": "2026-12-26T11:45", "end": "2026-12-26T13:45", "people": 4}


def meter(**today):
    """12 gallons an hour for three weeks; today's hours are 0 until posted."""
    out = {(DAY - timedelta(days=d) + timedelta(hours=h)).strftime("%Y-%m-%dT%H"): 12.0 for d in range(1, 22) for h in range(24)}
    return out | {f"2026-12-26T{h:02d}": float(today.get(f"h{h}", 0)) for h in range(24)}


def test_waits_for_the_meter_then_takes_off_the_usual_use():
    assert measure(BATHS, meter(), set(), datetime(2026, 12, 26, 13))["status"] == "running"
    assert measure(BATHS, meter(h0=2), set(), datetime(2026, 12, 26, 20))["status"] == "waiting"            # placeholders
    assert measure(BATHS, meter(h11=40, h12=60), set(), datetime(2026, 12, 26, 20))["status"] == "waiting"   # posted up to noon only
    r = measure(BATHS, meter(h10=5, h11=40, h12=60, h13=36, h15=4), set(), datetime(2026, 12, 27, 9))
    assert (r["status"], r["gallons"], r["usual"], r["extra"], r["each"], r["shower_minutes"], r["day_gallons"]) == ("measured", 136, 36, 100, 25.0, 10, 145)
    assert (r["hours_from"], r["hours_to"], r["sprinklers"]) == ("2026-12-26T11:00", "2026-12-26T14:00", False)


def test_sprinkler_hours_are_flagged_and_left_out_of_the_usual():
    hourly = meter(h11=40, h12=60, h13=36, h15=4)
    wet = {f"2026-12-{d}T12" for d in range(10, 25)}
    for h in wet:
        hourly[h] = 300.0
    r = measure(BATHS, hourly, wet | {"2026-12-26T13"}, datetime(2026, 12, 27, 9))
    assert r["usual"] == 36 and r["sprinklers"]


def test_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTHOME_HOME", str(tmp_path))
    from fastapi.testclient import TestClient
    from hub import app as app_module
    with TestClient(app_module.app) as client:
        token = {"Authorization": f"Bearer {app_module.app.state.hub.secrets.access_token()}"}
        body = {"name": "Baths", "start": "2026-12-26T11:45", "end": "2026-12-26T13:45"}
        eid = client.post("/api/water/events", json=body, headers=token).json()["id"]
        assert client.put(f"/api/water/events/{eid}", json={**body, "people": 5}, headers=token).status_code == 200
        e = client.get("/api/water/events", headers=token).json()["events"]
        assert [(x["name"], x["people"], x["start"]) for x in e] == [("Baths", 5, "2026-12-26T11:45")]
        assert client.post("/api/water/events", json={**body, "end": body["start"]}, headers=token).status_code == 400
        assert client.delete(f"/api/water/events/{eid}", headers=token).status_code == 200
        assert client.get("/api/water/events", headers=token).json()["events"] == []
