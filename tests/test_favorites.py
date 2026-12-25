"""Favorites, the "All off" groups, and keeping orjson out."""
import asyncio
import subprocess
import sys

from hub.models import Device
from hub.store import Store


def test_favorites_keep_their_order(tmp_path):
    s = Store(tmp_path / "hub.db")
    for i in ("b", "a", "b"):
        s.set_favorite(i, True)
    assert s.favorites() == ["b", "a"]
    s.set_favorite("b", False)
    assert s.favorites() == ["a"]


def test_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTHOME_HOME", str(tmp_path))
    from fastapi.testclient import TestClient
    from hub import app as app_module

    def dev(i, kind, **k):
        return Device(id=i, brand="hue", name=i, kind=kind, **{"on": True, "online": True, "capabilities": ["onoff"], **k})
    devices = [dev("lamp", "light"), dev("dim", "dimmer", on=False), dev("gone", "light", online=False), dev("door", "lock"),
               dev("plug", "plug"), dev("heat", "thermostat"), dev("pump", "pool"), dev("tv", "tv"), dev("sonos", "speaker", playing=True),
               dev("all", "speaker", playing=True, group="Home Assistant", members=["sonos", "quiet"]), dev("quiet", "speaker", on=True, playing=False)]
    with TestClient(app_module.app) as client:
        hub = app_module.app.state.hub
        token = {"Authorization": f"Bearer {hub.secrets.access_token()}"}
        sent = []

        async def listed(**_):
            return devices, []

        async def set_state(i, state):
            sent.append((i, state.on))
            if i == "tv":
                raise RuntimeError("no answer")
        monkeypatch.setattr(hub, "devices", listed)
        monkeypatch.setattr(hub, "set_state", set_state)
        assert client.patch("/api/devices/lamp", json={"favorite": True}, headers=token).status_code == 200
        assert client.get("/api/devices", headers=token).json()["favorites"] == ["lamp"]
        client.patch("/api/devices/lamp", json={"room_id": None}, headers=token)        # leaves favorites alone
        assert hub.store.favorites() == ["lamp"]
        assert client.post("/api/groups/lights/off", headers=token).json() == {"ok": True, "off": ["lamp"], "failed": []}
        r = client.post("/api/groups/media/off", headers=token).json()
        assert r == {"ok": False, "off": ["sonos"], "failed": ["tv"]}
        assert sorted(sent) == [("lamp", False), ("sonos", False), ("tv", False)]        # nothing else is ever touched
        for other in ("climate", "security", "locks"):
            assert client.post(f"/api/groups/{other}/off", headers=token).status_code == 404


def test_orjson_is_never_loaded():
    code = ("import sys, hub.app, hub.mcp_server\nassert sys.modules['orjson'] is None\n"
            "from fastapi import responses\nassert responses.orjson is None")
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)
