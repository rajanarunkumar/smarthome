"""Send the hub's rooms to the apps that can take them.

Home Assistant: a device's area. Sent whenever a room is set in the hub.
Hue: the rooms in the Hue app, changed on the bridge itself (Home Assistant can't). Only after the person has seen
the list, because moving a light also changes which Hue scenes and wall dimmers reach it.
The other brands have no way in: their rooms can only be set in their own apps.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets as pysecrets
import time
from typing import Any

import httpx

from .adapters.ha_adapter import norm
from .models import HubError

log = logging.getLogger(__name__)
HA, HUE = "Home Assistant", "Hue"
HUE_NAME_MAX = 32
CHECK_S = 900                 # how old the comparison behind Home's reminder may get


class HueRooms:
    """The bridge's rooms, with the key the hub was paired with."""

    def __init__(self, config: dict, transport: httpx.AsyncBaseTransport | None = None) -> None:
        # The bridge's certificate is signed by Signify's own CA, not a public one.
        self.http = httpx.AsyncClient(base_url=f"https://{config['host']}", headers={"hue-application-key": config["app_key"]},
                                      timeout=8, trust_env=False, **({"transport": transport} if transport else {"verify": False}))

    async def __aenter__(self) -> "HueRooms":
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.http.aclose()

    async def _do(self, method: str, path: str = "", body: dict | None = None) -> list[dict]:
        try:
            r = await self.http.request(method, f"/clip/v2/resource/room{path}", json=body)
        except httpx.HTTPError as exc:
            raise HubError(504, "The Hue Bridge didn't answer.") from exc
        if r.status_code in (401, 403):
            raise HubError(409, "The Hue Bridge no longer accepts the hub's key.")
        data = r.json() if r.content else {}
        if r.status_code >= 400 or data.get("errors"):
            why = "; ".join(str(e.get("description")) for e in data.get("errors") or []) or f"error {r.status_code}"
            raise HubError(502, f"The Hue Bridge refused the change: {why}")
        return data.get("data") or []

    async def rooms(self) -> dict[str, dict]:
        """room id → {"name", "children": [{"rid", "rtype"}]}"""
        return {r["id"]: {"name": r["metadata"]["name"], "children": list(r.get("children") or [])} for r in await self._do("GET")}

    async def _children(self, room_id: str, children: list[dict]) -> None:
        await self._do("PUT", f"/{room_id}", {"children": children})

    async def move(self, want: dict[str, dict]) -> dict:
        """want: Hue device id → {"id": room id or None} or {"name": room name}. All or nothing: when the bridge refuses
        a step, everything touched is put back. A device can be in one room only, so rooms give up devices first."""
        before = await self.rooms()
        by_name = {norm(r["name"]): i for i, r in before.items()}
        was = {c["rid"]: i for i, r in before.items() for c in r["children"]}
        target: dict[str, str | None] = {}
        fresh: dict[str, list[str]] = {}               # names of rooms to create → devices
        for dev, w in want.items():
            room = by_name.get(norm(w["name"])) if "name" in w else w["id"]
            if "name" in w and room is None:
                fresh.setdefault(w["name"][:HUE_NAME_MAX], []).append(dev)
            elif room is not None and room not in before:
                raise HubError(409, "A Hue room that was there before is gone, so this can't be put back.")
            target[dev] = room
        after = {i: [c for c in r["children"] if c["rid"] not in want or target[c["rid"]] == i] for i, r in before.items()}
        losing = {i: c for i, c in after.items() if len(c) != len(before[i]["children"])}
        gaining: dict[str, list[dict]] = {}
        for dev, room in target.items():
            if room is not None and was.get(dev) != room:
                gaining.setdefault(room, list(after[room])).append({"rid": dev, "rtype": "device"})
        created: list[str] = []
        try:
            for i, children in losing.items():
                await self._children(i, children)
            for i, children in gaining.items():
                await self._children(i, children)
            for name, devs in fresh.items():
                made = await self._do("POST", "", {"type": "room", "metadata": {"name": name, "archetype": "other"},
                                                   "children": [{"rid": d, "rtype": "device"} for d in devs]})
                created.append(made[0]["rid"])
        except HubError as exc:
            await self._put_back(before, set(losing) | set(gaining), created, exc)
            raise
        return {"was": {d: was.get(d) for d in want}, "created": created}

    async def _put_back(self, before: dict, touched: set[str], created: list[str], cause: HubError) -> None:
        try:
            for i in created:
                await self._do("DELETE", f"/{i}")
            now = await self.rooms()
            home = {c["rid"]: i for i in touched for c in before[i]["children"]}
            for i in touched:            # first let go of what isn't theirs, then take back what is
                await self._children(i, [c for c in now[i]["children"] if home.get(c["rid"], i) == i])
            for i in touched:
                await self._children(i, before[i]["children"])
        except (HubError, KeyError) as exc:
            log.warning("Hue rooms could not be put back: %s", exc)
            raise HubError(502, f"{cause.message} Putting the Hue rooms back failed too; check them in the Hue app.") from exc

    async def remove_empty(self, ids: list[str]) -> None:
        rooms = await self.rooms()
        for i in ids:
            if i in rooms and not rooms[i]["children"]:
                await self._do("DELETE", f"/{i}")


class RoomsOut:
    def __init__(self, hub: Any) -> None:
        self.hub = hub
        self._undo: dict[str, dict] = {}
        self._lock = asyncio.Lock()
        self._seen: tuple[float, int, str] | None = None          # (when, how many differ, fingerprint)
        self._checking: asyncio.Task | None = None
        self.hue_transport: httpx.AsyncBaseTransport | None = None

    # ---- what differs ----
    def _wanted(self) -> dict[str, str]:
        """Device id → the hub's room name, for devices from Home Assistant that have a room."""
        names = {r["id"]: r["name"] for r in self.hub.store.rooms()}
        rooms = self.hub.store.room_map()
        return {i: names[rooms[i]] for i, d in self.hub.last_devices.items()
                if i.startswith("ha:") and not d.members and rooms.get(i) in names}

    def _hue_device(self, device_id: str) -> str | None:
        ha = self.hub.ha
        eid = device_id.split(":", 1)[1]
        if ha.platform(eid) != "hue" or not eid.startswith("light."):
            return None
        reg = ha.devices_reg.get((ha.entities.get(eid) or {}).get("device_id")) or {}
        return next((str(x[1]) for x in reg.get("identifiers") or [] if len(x) > 1 and x[0] == "hue"), None)

    def _hue(self) -> HueRooms | None:
        c = self.hub.secrets.get("hue") or {}
        return HueRooms(c, self.hue_transport) if c.get("host") and c.get("app_key") else None

    async def differences(self) -> dict:
        ha, want, moves, errors = self.hub.ha, self._wanted(), [], {}
        areas = {norm(n) for n in ha.areas.values()}

        def add(app: str, device_id: str, now: str | None, new: bool) -> None:
            moves.append({"app": app, "device_id": device_id, "name": self.hub.last_devices[device_id].name,
                          "from": now, "to": want[device_id], "new": new})
        if ha.connected:
            for i, room in want.items():
                now = ha.area(i.split(":", 1)[1])
                if norm(now) != norm(room):
                    add(HA, i, now, norm(room) not in areas)
        else:
            errors[HA] = ha.error or "Home Assistant isn't connected."
        lights = self._hue_lights(want)
        hue = self._hue()
        if lights and hue is None:
            errors[HUE] = "The hub has no key for the Hue Bridge."
        elif lights and hue:
            try:
                async with hue:
                    rooms = await hue.rooms()
                at = {c["rid"]: r["name"] for r in rooms.values() for c in r["children"]}
                for dev, i in lights.items():
                    if norm(at.get(dev)) != norm(want[i][:HUE_NAME_MAX]):
                        add(HUE, i, at.get(dev), norm(want[i][:HUE_NAME_MAX]) not in {norm(r["name"]) for r in rooms.values()})
            except HubError as exc:
                errors[HUE] = exc.message
        moves.sort(key=lambda m: (m["app"], m["to"].lower(), m["name"].lower()))
        print_ = hashlib.sha256("|".join(f"{m['app']}{m['device_id']}{m['to']}" for m in moves).encode()).hexdigest()[:16]
        self._seen = (time.monotonic(), len(moves), print_)
        return {"moves": moves, "errors": errors, "own_app_only": self._own_app_only()}

    def _hue_lights(self, want: dict[str, str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for i in want:
            dev = self._hue_device(i)
            if dev:
                out.setdefault(dev, i)
        return out

    def _own_app_only(self) -> list[str]:
        """Brands with a device in a room whose own app can't be told about it."""
        rooms = self.hub.store.room_map()
        return sorted({d.brand for i, d in self.hub.last_devices.items() if i in rooms and d.brand not in ("hue", "ha", "group", "hub")})

    def reminder(self) -> int:
        """How many rooms differ, for Home: from the last comparison, refreshed in the background."""
        if (self._seen is None or time.monotonic() - self._seen[0] > CHECK_S) and (self._checking is None or self._checking.done()) \
                and self.hub.last_devices and self.hub.ha.connected:
            async def check() -> None:
                try:
                    await self.differences()
                except Exception as exc:  # noqa: BLE001 - only a reminder
                    log.debug("room comparison: %s", exc)
            self._checking = asyncio.get_running_loop().create_task(check())
        if self._seen is None or self._seen[2] == self.hub.secrets.get("rooms_out_kept"):
            return 0
        return self._seen[1]

    def keep(self) -> None:
        """The person wants them to differ: no reminder until something changes."""
        if self._seen:
            self.hub.secrets.set("rooms_out_kept", self._seen[2])

    # ---- sending ----
    async def send(self, device_ids: list[str], apps: tuple[str, ...] = (HA,)) -> dict:
        """Returns {"sent": {app: n}, "failed": [{"app", "name", "error"}], "undo": id or None}. Never raises: the room is
        already saved in the hub, so a failure here is reported beside it."""
        async with self._lock:
            sent: dict[str, int] = {}
            failed: list[dict] = []
            back: dict[str, Any] = {"ha": [], "areas": [], "hue": None}
            want = self._wanted()
            if HA in apps:
                await self._send_ha(device_ids, want, sent, failed, back)
            if HUE in apps:
                await self._send_hue([i for i in device_ids if i in want], want, sent, failed, back)
            self._seen = None
            undo = None
            if sent:
                undo = pysecrets.token_hex(6)
                self._undo[undo] = back
                while len(self._undo) > 10:
                    self._undo.pop(next(iter(self._undo)))
            return {"sent": sent, "failed": failed, "undo": undo}

    async def _set_area(self, kind: str, key: str, area_id: str | None) -> None:
        ha = self.hub.ha
        await ha._call({"type": f"config/{kind}_registry/update", f"{kind}_id": key, "area_id": area_id})
        reg = ha.devices_reg if kind == "device" else ha.entities
        reg[key] = {**(reg.get(key) or {}), "area_id": area_id}       # Home Assistant's own event follows a moment later

    async def _send_ha(self, ids: list[str], want: dict[str, str], sent: dict, failed: list, back: dict) -> None:
        ha = self.hub.ha
        ids = [i for i in ids if i.startswith("ha:") and i in self.hub.last_devices and not self.hub.last_devices[i].members]
        siblings: dict[str, set[str | None]] = {}        # one HA device can be several here (a two-gang switch)
        for i in self.hub.last_devices:
            if i.startswith("ha:"):
                dev = (ha.entities.get(i.split(":", 1)[1]) or {}).get("device_id")
                siblings.setdefault(dev, set()).add(norm(want.get(i)))
        for i in ids:
            eid, room = i.split(":", 1)[1], want.get(i)
            if norm(ha.area(eid)) == norm(room):
                continue
            try:
                area_id = None
                if room is not None:
                    area_id = next((a for a, n in ha.areas.items() if norm(n) == norm(room)), None)
                    if area_id is None:
                        made = await ha._call({"type": "config/area_registry/create", "name": room})
                        area_id = made["area_id"]
                        ha.areas[area_id] = room
                        back["areas"].append(area_id)
                reg = ha.entities.get(eid) or {}
                dev = reg.get("device_id")
                if not dev and eid not in ha.entities:
                    raise HubError(400, "Home Assistant can't give it an area (it was set up without a unique ID).")
                own = reg.get("area_id")
                kind, key = ("device", dev) if dev and not own and len(siblings.get(dev, ())) < 2 else ("entity", eid)
                old = own if kind == "entity" else (ha.devices_reg.get(dev) or {}).get("area_id")
                await self._set_area(kind, key, area_id)
                back["ha"].append((kind, key, old))
                sent[HA] = sent.get(HA, 0) + 1
            except HubError as exc:
                failed.append({"app": HA, "name": self.hub.last_devices[i].name, "error": exc.message})
            except Exception as exc:  # noqa: BLE001 - a timeout, an unexpected answer
                failed.append({"app": HA, "name": self.hub.last_devices[i].name, "error": str(exc) or type(exc).__name__})

    async def _send_hue(self, ids: list[str], want: dict[str, str], sent: dict, failed: list, back: dict) -> None:
        lights = self._hue_lights({i: want[i] for i in ids})
        hue = self._hue()
        if not lights:
            return
        try:
            if hue is None:
                raise HubError(409, "The hub has no key for the Hue Bridge.")
            async with hue:
                back["hue"] = await hue.move({dev: {"name": want[i][:HUE_NAME_MAX]} for dev, i in lights.items()})
                now = await hue.rooms()                     # believe the bridge, not the request
            at = {c["rid"]: r["name"] for r in now.values() for c in r["children"]}
            for dev, i in lights.items():
                if norm(at.get(dev)) == norm(want[i][:HUE_NAME_MAX]):
                    sent[HUE] = sent.get(HUE, 0) + 1
                else:
                    failed.append({"app": HUE, "name": self.hub.last_devices[i].name, "error": "The bridge kept it where it was."})
        except HubError as exc:
            failed.append({"app": HUE, "name": f"{len(lights)} light{'s' if len(lights) > 1 else ''}", "error": exc.message})

    async def undo(self, undo_id: str) -> None:
        async with self._lock:
            back = self._undo.pop(undo_id, None)
            if back is None:
                raise HubError(404, "That can't be undone any more.")
            for kind, key, old in reversed(back["ha"]):
                await self._set_area(kind, key, old)
            used = {r.get("area_id") for r in [*self.hub.ha.devices_reg.values(), *self.hub.ha.entities.values()]}
            for area_id in back["areas"]:                   # only areas this made, and only while nothing is in them
                if area_id not in used:
                    await self.hub.ha._call({"type": "config/area_registry/delete", "area_id": area_id})
                    self.hub.ha.areas.pop(area_id, None)
            hue = self._hue() if back["hue"] else None
            if hue:
                async with hue:
                    await hue.move({d: {"id": r} for d, r in back["hue"]["was"].items()})
                    await hue.remove_empty(back["hue"]["created"])
            self._seen = None
