"""The hub's rooms sent to Home Assistant's areas and the Hue Bridge: a stand-in for each, enforcing their rules."""
import asyncio
import json
from types import SimpleNamespace as N

import httpx
import pytest

from hub.adapters.ha_adapter import HomeAssistant
from hub.config import Secrets
from hub.models import Device, HubError
from hub.rooms_out import RoomsOut
from hub.store import Store


class Bridge:
    """Rooms on a Hue Bridge. A device can be in one room only."""

    def __init__(self):
        self.rooms = {"r1": ["Living room", ["b1", "b2"]], "r2": ["Den", ["b3"]]}
        self.fail_on, self.n = None, 0

    def __call__(self, req):
        parts = req.url.path.split("/")
        rid = parts[5] if len(parts) > 5 else None
        body = json.loads(req.content) if req.content else {}
        if req.method == "GET":
            return httpx.Response(200, json={"errors": [], "data": [{"id": i, "metadata": {"name": n}, "children": [{"rid": c, "rtype": "device"} for c in ch]}
                                                                    for i, (n, ch) in self.rooms.items()]})
        if req.method == "DELETE":
            self.rooms.pop(rid)
            return httpx.Response(200, json={"errors": [], "data": []})
        kids = [c["rid"] for c in body["children"]]
        taken = any(k in ch for i, (_, ch) in self.rooms.items() if i != rid for k in kids)
        if taken or (req.method, body.get("metadata", {}).get("name") or rid) == self.fail_on:
            self.fail_on = None
            return httpx.Response(400, json={"errors": [{"description": "device already in a room" if taken else "no"}], "data": []})
        if req.method == "POST":
            self.n += 1
            rid = f"new{self.n}"
            self.rooms[rid] = [body["metadata"]["name"], kids]
        else:
            self.rooms[rid][1] = kids
        return httpx.Response(200, json={"errors": [], "data": [{"rid": rid, "rtype": "room"}]})


@pytest.fixture
def hub(tmp_path):
    secrets = Secrets(tmp_path / "s.json")
    secrets.set("hue", {"host": "bridge", "app_key": "k"})
    ha = HomeAssistant(secrets)
    ha.connected, ha.areas = True, {"living": "Living Room"}
    ha.entities = {f"light.b{i}": {"platform": "hue", "device_id": f"d{i}", "area_id": None} for i in (1, 2, 3)}
    ha.entities |= {"switch.left": {"platform": "tplink", "device_id": "duo", "area_id": None}, "switch.right": {"platform": "tplink", "device_id": "duo", "area_id": None}}
    ha.devices_reg = {f"d{i}": {"area_id": "living", "identifiers": [["hue", f"b{i}"]]} for i in (1, 2, 3)} | {"duo": {"area_id": None}}
    ha.calls = []

    async def call(msg, timeout=20):
        ha.calls.append(msg)
        if msg["type"] == "config/area_registry/create":
            return {"area_id": msg["name"].lower(), "name": msg["name"]}
    ha._call = call
    h = N(store=Store(tmp_path / "hub.db"), secrets=secrets, ha=ha, last_devices={})
    for i, brand in {"light.b1": "hue", "light.b2": "hue", "light.b3": "hue", "switch.left": "kasa", "switch.right": "kasa", "light.yaml": "ha"}.items():
        h.last_devices[f"ha:{i}"] = Device(id=f"ha:{i}", brand=brand, name=i, kind="light")
    h.rooms_out, h.bridge = RoomsOut(h), Bridge()
    h.rooms_out.hue_transport = httpx.MockTransport(h.bridge)
    return h


def put(hub, **rooms):
    for name, ids in rooms.items():
        room = hub.store.room_by_name(name) or hub.store.add_room(name)
        for i in ids:
            hub.store.set_device_room(f"ha:{i}", room["id"])


def test_home_assistant_areas_are_set_and_undone(hub):
    put(hub, Kitchen=["light.b1", "switch.left"], Porch=["switch.right"], **{"living room": ["light.b2"]})
    r = asyncio.run(hub.rooms_out.send(["ha:light.b1", "ha:light.b2", "ha:switch.left", "ha:switch.right"]))
    assert r["sent"] == {"Home Assistant": 3} and not r["failed"]            # b2 is there already, whatever the capitals
    assert hub.ha.devices_reg["d1"]["area_id"] == "kitchen" and hub.ha.devices_reg["duo"]["area_id"] is None
    assert hub.ha.area("switch.left") == "Kitchen" and hub.ha.area("switch.right") == "Porch"      # a two-gang switch, two rooms
    assert [c["name"] for c in hub.ha.calls if c["type"].endswith("create")] == ["Kitchen", "Porch"]
    assert hub.bridge.rooms["r1"][1] == ["b1", "b2"]                         # Hue waits for the person
    asyncio.run(hub.rooms_out.undo(r["undo"]))
    assert hub.ha.area("light.b1") == "Living Room" and hub.ha.area("switch.left") is None and set(hub.ha.areas.values()) == {"Living Room"}
    with pytest.raises(HubError):
        asyncio.run(hub.rooms_out.undo(r["undo"]))


def test_a_cleared_room_clears_the_area_and_failures_are_reported(hub):
    r = asyncio.run(hub.rooms_out.send(["ha:light.b1"]))                      # no room in the hub any more
    assert r["sent"] == {"Home Assistant": 1} and hub.ha.area("light.b1") is None
    put(hub, Kitchen=["light.yaml"])
    r = asyncio.run(hub.rooms_out.send(["ha:light.yaml"]))
    assert not r["sent"] and "unique ID" in r["failed"][0]["error"]


def test_hue_rooms_change_only_when_asked_and_undo_restores_them(hub):
    put(hub, Den=["light.b1"], Kitchen=["light.b3"], **{"Living Room": ["light.b2"]})
    d = asyncio.run(hub.rooms_out.differences())
    assert [(m["name"], m["from"], m["to"], m["new"]) for m in d["moves"] if m["app"] == "Hue"] == [
        ("light.b1", "Living room", "Den", False), ("light.b3", "Den", "Kitchen", True)]
    assert hub.rooms_out.reminder.__self__._seen[1] == len(d["moves"])
    before = json.dumps(hub.bridge.rooms)
    ids = [f"ha:light.b{i}" for i in (1, 2, 3)]
    r = asyncio.run(hub.rooms_out.send(ids, ("Hue",)))
    assert r["sent"] == {"Hue": 3} and not r["failed"]
    assert {n: c for n, c in hub.bridge.rooms.values()} == {"Living room": ["b2"], "Den": ["b1"], "Kitchen": ["b3"]}
    asyncio.run(hub.rooms_out.undo(r["undo"]))
    assert {n: sorted(c) for n, c in hub.bridge.rooms.values()} == {n: c for n, c in json.loads(before).values()}


@pytest.mark.parametrize("step", [("PUT", "r2"), ("POST", "Kitchen")])
def test_a_refused_hue_step_changes_nothing(hub, step):
    put(hub, Den=["light.b1"], Kitchen=["light.b2"])
    before = json.dumps(hub.bridge.rooms)
    hub.bridge.fail_on = step
    r = asyncio.run(hub.rooms_out.send(["ha:light.b1", "ha:light.b2"], ("Hue",)))
    assert not r["sent"] and r["failed"][0]["error"].startswith("The Hue Bridge refused") and r["undo"] is None
    assert json.dumps(hub.bridge.rooms) == before


def test_keeping_them_different_stops_the_reminder(hub):
    put(hub, Den=["light.b1"])

    async def go():
        await hub.rooms_out.differences()
        first = hub.rooms_out.reminder()
        hub.rooms_out.keep()
        return first, hub.rooms_out.reminder()
    assert asyncio.run(go()) == (2, 0)
