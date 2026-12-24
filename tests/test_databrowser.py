"""Admin → Data: tables, grid queries (sort, filter, group, CSV), masking, and the backup round-trip check."""

import sqlite3

import pytest

from hub import databrowser as dbr
from hub.models import HubError


@pytest.fixture
def db():
    d = sqlite3.connect(":memory:")
    d.executescript("""
        CREATE TABLE energy_interval (slot TEXT PRIMARY KEY, kwh REAL NOT NULL);
        CREATE TABLE device_activity (id INTEGER PRIMARY KEY, device_id TEXT, name TEXT, kind TEXT, start TEXT, end TEXT);
        CREATE TABLE sessions (token_hash TEXT, email TEXT);
        CREATE TABLE app_keys (name TEXT, api_key TEXT);
    """)
    d.executemany("INSERT INTO energy_interval VALUES (?, ?)", [(f"2026-12-0{d_}T{h:02d}:00", h / 10) for d_ in (1, 2) for h in range(24)])
    d.executemany("INSERT INTO device_activity (device_id, name, kind, start, end) VALUES (?,?,?,?,?)", [
        ("thinq:1", "Dryer", "appliance", "2026-12-01T19:00", "2026-12-01T20:00"),
        ("thinq:1", "Dryer", "appliance", "2026-12-02T19:00", "2026-12-02T20:30"),
        ("kasa:2", "Heater", "plug", "2026-12-02T07:00", "2026-12-02T08:00")])
    d.execute("INSERT INTO sessions VALUES ('abc', 'me@example.com')")
    d.execute("INSERT INTO app_keys VALUES ('x', 'sk-secret')")
    return d


GROUPS = {"Electricity history": ["energy_interval", "device_activity"], "Sign-in": ["sessions"]}


def test_tables_list_counts_ranges_and_hides_sign_in(db):
    t = {r["table"]: r for r in dbr.tables(db, GROUPS)}
    assert t["energy_interval"]["rows"] == 48 and t["energy_interval"]["from"] == "2026-12-01T00:00"
    assert t["sessions"]["hidden"] and t["app_keys"]["group"] == "Other"
    with pytest.raises(HubError):
        dbr.query(db, "sessions")
    with pytest.raises(HubError):
        dbr.query(db, "nope; DROP TABLE energy_interval")


def test_sort_filter_and_paging(db):
    r = dbr.query(db, "energy_interval", limit=5)
    assert r["total"] == 48 and r["rows"][0][0] == "2026-12-02T23:00" and len(r["rows"]) == 5       # newest first
    r = dbr.query(db, "energy_interval", sort="kwh", direction="asc", limit=3)
    assert [row[1] for row in r["rows"]] == [0.0, 0.0, 0.1]
    r = dbr.query(db, "energy_interval", filters={"kwh": ">=2.2", "slot": "2026-12-02"})
    assert r["total"] == 2 and all(row[1] >= 2.2 for row in r["rows"])
    assert dbr.query(db, "device_activity", filters={"name": "=Dryer"})["total"] == 2
    assert dbr.query(db, "device_activity", filters={"name": "!=Dryer"})["total"] == 1
    assert dbr.query(db, "device_activity", filters={"kind": "!empty", "device_id": "kasa"})["total"] == 1
    assert dbr.query(db, "device_activity", q="heater")["total"] == 1
    assert dbr.query(db, "energy_interval", offset=40, limit=10)["rows"][-1][0] == "2026-12-01T00:00"
    with pytest.raises(HubError):
        dbr.query(db, "energy_interval", sort="kwh; DROP")


def test_group_by_with_aggregates(db):
    r = dbr.query(db, "device_activity", group="name", sort="count", direction="desc")
    assert r["columns"] == ["name", "count"] and r["rows"][0] == ["Dryer", 2]
    db.execute("ALTER TABLE device_activity ADD COLUMN minutes REAL")
    db.execute("UPDATE device_activity SET minutes = (julianday(end) - julianday(start)) * 1440")
    r = dbr.query(db, "device_activity", group="kind", aggs={"minutes": "sum", "id": "max"})
    rows = {row[0]: row for row in r["rows"]}
    assert r["columns"] == ["kind", "count", "sum(minutes)", "max(id)"] and rows["appliance"][2] == 150.0
    r = dbr.query(db, "energy_interval", group="slot", aggs={"kwh": "avg"}, filters={"slot": "T23"})
    assert r["total"] == 2
    with pytest.raises(HubError):
        dbr.query(db, "device_activity", group="kind", aggs={"minutes": "median"})


def test_secret_columns_are_masked_and_not_queryable(db):
    r = dbr.query(db, "app_keys")
    assert r["rows"] == [["x", "•••"]] and r["masked"] == ["api_key"]
    for bad in ({"filters": {"api_key": "sk"}}, {"sort": "api_key"}, {"group": "api_key"}):
        with pytest.raises(HubError):
            dbr.query(db, "app_keys", **bad)
    assert dbr.query(db, "app_keys", q="secret")["total"] == 0            # search skips masked columns
    assert "sk-secret" not in dbr.to_csv(dbr.query(db, "app_keys", export=True))


def test_csv_export_follows_the_query(db):
    csv = dbr.to_csv(dbr.query(db, "device_activity", filters={"name": "Dryer"}, export=True))
    lines = csv.strip().splitlines()
    assert lines[0].startswith("id,device_id,name") and len(lines) == 3


def test_backup_check_round_trips_with_the_key(tmp_path):
    live = sqlite3.connect(tmp_path / "hub.db")
    live.execute("CREATE TABLE watering (started TEXT, zone INTEGER, minutes INTEGER)")
    live.executemany("INSERT INTO watering VALUES (?, ?, ?)", [("2026-12-01T05:00", z, 10) for z in range(5)])
    live.commit()
    (tmp_path / "secrets.json").write_text("{}")
    (tmp_path / "photos").mkdir()
    (tmp_path / "photos" / "a.jpg").write_bytes(b"\xff\xd8")
    v = dbr.verify_backup(tmp_path, live)
    assert v["ok"] and v["integrity"] and v["has_settings"] and v["photos"] == 1
    assert v["tables"] == [{"table": "watering", "live": 5, "backup": 5, "ok": True}]
    (tmp_path / "secrets.json").unlink()
    assert not dbr.verify_backup(tmp_path, live)["ok"]                      # settings missing: not a complete backup


def test_routes_need_a_signed_in_person(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTHOME_HOME", str(tmp_path))
    from fastapi.testclient import TestClient
    from hub import app as app_module
    with TestClient(app_module.app) as client:
        hub = app_module.app.state.hub
        token = {"Authorization": f"Bearer {hub.secrets.access_token()}"}
        assert client.get("/api/admin/data", headers=token).status_code == 403
        hub.secrets.set("auth", {**hub.auth.config, "allowed_emails": ["me@example.com"]})
        client.cookies.set("hub_session", hub.auth.create_session("me@example.com", "google"))
        tables = {t["table"] for t in client.get("/api/admin/data").json()["tables"]}
        assert {"rooms", "energy_interval", "watering"} <= tables
        r = client.get('/api/admin/data/energy_interval?filters={"kwh":">1"}&sort=kwh&dir=asc').json()
        assert r["total"] == 0 and r["columns"] == ["slot", "kwh"]
        assert client.get("/api/admin/data/energy_interval?filters=notjson").status_code == 400
        csv = client.get("/api/admin/data/rooms.csv")
        assert csv.status_code == 200 and csv.headers["content-type"].startswith("text/csv")
        assert client.get("/api/admin/data/sessions").status_code == 403
