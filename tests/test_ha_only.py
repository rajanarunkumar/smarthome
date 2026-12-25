"""Brands that now come only from Home Assistant: devices, safety rules, scenes, carrying over old ids, and Admin's
start / stop / restart of Home Assistant."""

import asyncio
import json
import stat

import pytest
from fastapi.testclient import TestClient

from hub.adapters.ha_adapter import HA_ONLY_BRANDS
from hub.ha_control import HaControl
from hub.models import HubError

STATES = {
    "lock.front_door": {"state": "locked", "attributes": {"friendly_name": "Front door"}},
    "light.desk": {"state": "on", "attributes": {"friendly_name": "Desk", "brightness": 255, "supported_color_modes": ["xy"]}},
    "light.office_room": {"state": "on", "attributes": {"friendly_name": "Office", "is_hue_group": True, "entity_id": ["light.desk"]}},
    "switch.lamp_plug": {"state": "off", "attributes": {"friendly_name": "Lamp plug"}},
    "switch.lamp_plug_led": {"state": "on", "attributes": {"friendly_name": "Lamp plug LED"}},
    "switch.sonos_crossfade": {"state": "off", "attributes": {"friendly_name": "Kitchen crossfade"}},
    "scene.office_relax": {"state": "unknown", "attributes": {"friendly_name": "Office Relax", "name": "Relax", "group_name": "Office", "is_dynamic": True}},
}
ENTITIES = {
    "lock.front_door": {"platform": "schlage", "device_id": "d1"},
    "light.desk": {"platform": "hue", "device_id": "d2", "area_id": "office"},
    "light.office_room": {"platform": "hue", "device_id": "d3"},
    "switch.lamp_plug": {"platform": "tplink", "device_id": "d4"},
    "switch.lamp_plug_led": {"platform": "tplink", "device_id": "d4", "entity_category": "config"},
    "switch.sonos_crossfade": {"platform": "sonos", "device_id": "d5", "entity_category": "config"},
    "scene.office_relax": {"platform": "hue"},
}


@pytest.fixture
def hub_client(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTHOME_HOME", str(tmp_path))
    from hub import app as app_module
    with TestClient(app_module.app) as client:
        hub = app_module.app.state.hub
        ha = hub.ha
        ha.states = {k: {"entity_id": k, **v} for k, v in STATES.items()}
        ha.entities = {k: {"entity_id": k, **v} for k, v in ENTITIES.items()}
        ha.devices_reg = {"d2": {"model": "Hue color lamp", "model_id": "LCA001"}}
        ha.areas = {"office": "Office"}
        hub.secrets.set("home_assistant", {"url": "http://homeassistant.local", "token": "t" * 30})
        ha.connected = True
        calls = []

        async def call(msg, timeout=20):
            calls.append(msg)
        ha._call = call
        hub.apply_migration()
        yield client, hub, calls


def token(hub):
    return {"Authorization": f"Bearer {hub.secrets.access_token()}"}


def test_ha_only_brands_have_no_hub_connector_and_their_devices_come_from_ha(hub_client):
    client, hub, _ = hub_client
    assert {"hue", "kasa", "sonos", "schlage"} <= HA_ONLY_BRANDS <= hub.ha.moved
    assert not {"hue", "kasa", "sonos", "schlage", "lg", "ecovacs", "tuya"} & {a.brand for a in hub.adapters}
    devices = {d["id"]: d for d in client.get("/api/devices", headers=token(hub)).json()["devices"]}
    # Hue rooms/zones and settings toggles aren't devices: no bulb shows twice, no "LED" switch
    assert set(devices) == {"ha:lock.front_door", "ha:light.desk", "ha:switch.lamp_plug"}
    desk = devices["ha:light.desk"]
    assert desk["model_id"] == "LCA001" and desk["brand"] == "hue"          # bulb power estimates keep working
    rooms = {r["id"]: r["name"] for r in client.get("/api/rooms", headers=token(hub)).json()}
    assert rooms[desk["room_id"]] == "Office"                               # HA area → hub room


def test_unlock_rules_hold_for_home_assistant_locks(hub_client, monkeypatch):
    client, hub, calls = hub_client
    client.get("/api/devices", headers=token(hub))
    r = client.post("/api/devices/ha:lock.front_door/state", json={"locked": False}, headers=token(hub))
    assert r.status_code == 403 and calls == []                             # scripts may lock, never unlock
    assert client.post("/api/devices/ha:lock.front_door/state", json={"on": False}, headers=token(hub)).status_code == 400
    assert client.post("/api/devices/ha:lock.front_door/state", json={"locked": True}, headers=token(hub)).status_code == 200
    assert calls[-1]["service"] == "lock"
    room = hub.store.add_room("Entry")
    hub.store.set_device_room("ha:lock.front_door", room["id"])
    calls.clear()
    assert client.post(f"/api/rooms/{room['id']}/state", json={"on": False}, headers=token(hub)).status_code == 200
    assert calls == []                                                      # "All off" never touches the lock
    hub.secrets.set("auth", {"origins": ["https://hub.example.ts.net"]})
    monkeypatch.setattr(hub.auth, "session", lambda cookie: {"email": "me@example.com", "method": "passkey"})
    r = client.post("/api/devices/ha:lock.front_door/state", json={"locked": False}, headers={"Origin": "https://hub.example.ts.net"})
    assert r.status_code == 200 and calls[-1]["service"] == "unlock"


def test_hue_scenes_come_from_home_assistant(hub_client):
    client, hub, calls = hub_client
    scenes = client.get("/api/scenes", headers=token(hub)).json()
    scenes = scenes["scenes"] if isinstance(scenes, dict) else scenes
    assert [(s["id"], s["name"], s["group"], s["dynamic"]) for s in scenes] == [("ha:scene.office_relax", "Relax", "Office", True)]
    assert client.post("/api/scenes/ha:scene.office_relax/activate", json={"dynamic": True}, headers=token(hub)).status_code == 200
    assert calls[-1]["domain"] == "hue" and calls[-1]["service"] == "activate_scene"


def test_room_watts_and_schedules_carry_over_from_old_ids(hub_client):
    client, hub, _ = hub_client
    db = hub.store.db
    room = hub.store.add_room("Study")
    hub.store.set_device_room("kasa:abc", room["id"])
    db.execute("INSERT INTO device_activity (device_id, name, kind, start, end) VALUES ('kasa:abc', 'Lamp plug', 'plug', '2026-12-01T10:00', '2026-12-01T11:00')")
    db.execute("INSERT INTO device_watts (device_id, watts) VALUES ('kasa:abc', 60)")
    db.execute("INSERT INTO hub_schedules (name, device_ids, action, time, days, enabled) VALUES ('Evening', ?, ?, '19:00', ?, 1)",
               (json.dumps(["kasa:abc"]), json.dumps({"on": True}), json.dumps(["mon"])))
    db.commit()
    devices = {d["id"]: d for d in client.get("/api/devices", headers=token(hub)).json()["devices"]}
    assert devices["ha:switch.lamp_plug"]["room_id"] == room["id"]
    assert db.execute("SELECT watts FROM device_watts WHERE device_id = 'ha:switch.lamp_plug'").fetchone()[0] == 60
    assert json.loads(db.execute("SELECT device_ids FROM hub_schedules").fetchone()[0]) == ["ha:switch.lamp_plug"]
    assert hub.secrets.get("ha_carryover") == {"kasa:abc": "ha:switch.lamp_plug"}
    assert client.put("/api/migration/kasa", json={"source": "hub"}, headers=token(hub)).status_code == 409


# ---- Admin → Home Assistant ----
def fake_utmctl(tmp_path, vms):
    """A stand-in utmctl: `list` prints the table from a file; start/stop rewrite that file and log the call."""
    state, log = tmp_path / "vms.json", tmp_path / "utm.log"
    state.write_text(json.dumps(vms))
    script = tmp_path / "utmctl"
    script.write_text(f"""#!/usr/bin/env python3
import json, sys
vms = json.load(open({str(state)!r}))
open({str(log)!r}, "a").write(" ".join(sys.argv[1:]) + "\\n")
if sys.argv[1] == "list":
    print("UUID                                 Status   Name")
    for name, st in vms.items():
        print("8C8C73E8-883E-41FA-8292-690D176FA6A5", st, name)
else:
    vms[sys.argv[2]] = "started" if sys.argv[1] == "start" else "stopped"
    json.dump(vms, open({str(state)!r}, "w"))
""")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script), log


class FakeHa:
    def __init__(self, connected=True, fail=False):
        self.connected, self.fail, self.calls = connected, fail, []
        self.version, self.config, self.states, self.error = "2026.12.3", {"url": "http://homeassistant.local"}, {}, None

    async def _call(self, msg, timeout=20):
        self.calls.append(msg)
        if self.fail:
            raise HubError(503, "Home Assistant disconnected")


class Settings(dict):
    def set(self, k, v):
        self[k] = v


def test_admin_picks_the_running_home_assistant_machine_and_restarts_ha(tmp_path):
    utm, log = fake_utmctl(tmp_path, {"Home Assistant": "stopped", "Thorntree Home Assistant": "started", "Windows": "stopped"})
    ha = FakeHa()
    ctl = HaControl(ha, Settings(), utmctl=utm)
    st = asyncio.run(ctl.status())
    assert st["vm"] == {"name": "Thorntree Home Assistant", "status": "started"} and len(st["machines"]) == 3
    r = asyncio.run(ctl.run("restart"))
    assert "Restarting Home Assistant" in r["message"] and ha.calls[-1]["service"] == "restart"
    assert "stop" not in log.read_text()                                    # HA restarts itself; the machine keeps running


def test_admin_stop_falls_back_to_the_machine_and_start_boots_it(tmp_path, monkeypatch):
    utm, log = fake_utmctl(tmp_path, {"Thorntree Home Assistant": "started"})
    monkeypatch.setattr("hub.ha_control.STOP_WAIT", 3)
    ha = FakeHa(fail=True)
    ctl = HaControl(ha, Settings(), utmctl=utm)
    r = asyncio.run(ctl.run("stop"))
    assert ha.calls[0]["endpoint"] == "/host/shutdown" and "stop Thorntree Home Assistant" in log.read_text()
    assert "stopped" in r["message"]
    assert asyncio.run(ctl.status())["vm"]["status"] == "stopped"
    r = asyncio.run(ctl.run("start"))
    assert "start Thorntree Home Assistant" in log.read_text() and "Starting" in r["message"]
    ctl.choose("Windows")
    with pytest.raises(HubError):
        asyncio.run(ctl.run("start"))                                       # the chosen machine isn't there
    with pytest.raises(HubError):
        ctl.choose('bad"name')


def test_restart_when_ha_is_down_restarts_the_machine(tmp_path):
    utm, log = fake_utmctl(tmp_path, {"Home Assistant": "started"})
    ctl = HaControl(FakeHa(connected=False), Settings(), utmctl=utm)
    r = asyncio.run(ctl.run("restart"))
    calls = log.read_text().splitlines()
    assert calls.index("stop Home Assistant") < calls.index("start Home Assistant")
    assert "machine was restarted" in r["message"]


def test_admin_routes_need_a_signed_in_person(hub_client):
    client, hub, _ = hub_client
    for method, path in (("GET", "/api/admin/ha"), ("POST", "/api/admin/ha/stop"), ("PUT", "/api/admin/ha/vm")):
        assert client.request(method, path, headers=token(hub), json={}).status_code in (401, 403)
