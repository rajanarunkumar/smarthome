"""The Home tab's glance and the Now tab's meters."""

from datetime import date, datetime, timedelta

from fastapi.testclient import TestClient


def test_home_and_now(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTHOME_HOME", str(tmp_path))
    from hub import app as app_module
    with TestClient(app_module.app) as client:
        hub = app_module.app.state.hub
        h = {"Authorization": f"Bearer {hub.secrets.access_token()}"}
        empty = client.get("/api/now", headers=h).json()
        assert "electricity" not in empty and "gas" not in empty
        assert client.get("/api/home", headers=h).json()["readings"] == []

        y = datetime.combine(date.today() - timedelta(days=1), datetime.min.time())
        hub.store.db.executemany("INSERT INTO energy_interval (slot, kwh) VALUES (?, ?)",
                                 [((y + timedelta(minutes=15 * i)).strftime("%Y-%m-%dT%H:%M"), 0.5) for i in range(96)])
        h0 = datetime.now().replace(minute=0, second=0, microsecond=0) - timedelta(hours=30)
        hub.store.db.executemany("INSERT INTO water_hourly (hour, gallons) VALUES (?, ?)",
                                 [((h0 + timedelta(hours=i)).strftime("%Y-%m-%dT%H"), 2.0) for i in range(30)])
        hub.store.db.commit()
        hub.gas.put([{"day": (date.today() - timedelta(days=i)).isoformat(), "ccf": 3.0, "avg_temp_f": 50.0, "billing_month": None}
                     for i in range(2, 20)] + [{"day": (date.today() - timedelta(days=25)).isoformat(), "ccf": 8818.0,
                                                "avg_temp_f": 72.0, "billing_month": None}])

        now = client.get("/api/now", headers=h).json()
        assert now["electricity"]["total"] == 48.0 and len(now["electricity"]["hours"]) == 24
        assert now["electricity"]["peak_kw"] == 2.0 and now["electricity"]["label"] == "yesterday"
        assert now["water"]["total"] == 48 and len(now["water"]["hours"]) == 24
        assert all(d["v"] == 3.0 for d in now["gas"]["days"])

        home = client.get("/api/home", headers=h).json()
        labels = {r["label"]: r for r in home["readings"]}
        assert labels["Electricity"]["value"] == "48 kWh" and labels["Electricity"]["sub"].startswith("yesterday")
        assert labels["Water"]["value"] == "48 gal" and labels["Gas"]["value"] == "3 CCF"
        assert all(r["go"] for r in home["readings"])
