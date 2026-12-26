"""Home Assistant as the device layer (docs/PLAN-HOME-ASSISTANT.md).

The hub keeps one WebSocket open to HA: it reads every entity's state once, HA's area/device/entity registries
(which integration each entity comes from, and its area), then receives every state change as it happens.
No polling. Commands go back as HA service calls.

Brands are moved one at a time: while a brand's "source" is Home Assistant, the hub's own connector for it is
switched off and its devices come from HA's entities of the matching integration(s) instead (ids "ha:<entity_id>").
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

from ..config import Secrets
from ..models import Device, HubError, Scene, StateIn
from .base import Adapter

log = logging.getLogger(__name__)

# The hub's brands and the HA integrations (platforms) that replace them.
BRAND_PLATFORMS: dict[str, tuple[str, ...]] = {
    "hue": ("hue",), "kasa": ("tplink",), "sonos": ("sonos",), "lg": ("webostv",), "govee": ("govee_light_local", "govee"),
    "thinq": ("lg_thinq",), "dyson": ("dyson_local",), "ecovacs": ("ecovacs",), "schlage": ("schlage",), "ring": ("ring",),
    "nest": ("nest",), "lennox": ("lennoxs30",), "tuya": ("tuya",), "rainbird": ("rainbird",), "pentair": ("screenlogic",),
    "atmos": ("atmos_energy",),
}
# Brands the hub has no connector for any more: their devices always come from HA.
HA_ONLY_BRANDS = {"hue", "kasa", "sonos", "schlage", "lg", "ecovacs", "tuya"}
CONTROL_DOMAINS = {"light", "switch", "cover", "climate", "lock", "media_player", "vacuum", "fan", "camera"}
# Everything else a device has: shown on that device as readings and controls, or as a sensor device of its own.
AUX_DOMAINS = {"sensor", "binary_sensor", "select", "number", "button", "remote", "event", "input_boolean"}
# Main entity of a device first (a TV's media player before its remote).
PRIORITY = ["lock", "climate", "cover", "media_player", "vacuum", "fan", "light", "switch", "camera"]
KIND = {"light": "light", "switch": "plug", "cover": "blind", "climate": "thermostat", "lock": "lock",
        "media_player": "speaker", "vacuum": "vacuum", "fan": "purifier", "camera": "camera"}
BINARY = {"door": ("Open", "Closed"), "window": ("Open", "Closed"), "opening": ("Open", "Closed"), "garage_door": ("Open", "Closed"),
          "motion": ("Motion", "Clear"), "occupancy": ("Occupied", "Clear"), "presence": ("Home", "Away"), "moisture": ("Wet", "Dry"),
          "connectivity": ("Connected", "Disconnected"), "plug": ("Plugged in", "Unplugged"), "battery": ("Low", "OK"),
          "problem": ("Problem", "OK"), "running": ("Running", "Not running"), "power": ("On", "Off")}
ENTITY_ID = r"^[a-z_]+\.[a-z0-9_]+$"
SIZES = {"B": 1, "kB": 1e3, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12}


def tidy(value: str, unit: str) -> tuple[str, str]:
    """A sensor reading for people: 628.77443019 → 629, 3431611043 B → 3.4 GB."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return value, unit
    if unit in SIZES:
        v *= SIZES[unit]
        unit = next(u for u in ("TB", "GB", "MB", "kB", "B") if v >= SIZES[u] or u == "B")
        v /= SIZES[unit]
    text = f"{v:.0f}" if abs(v) >= 100 or v == int(v) else f"{v:.1f}" if abs(v) >= 10 else f"{v:.2f}".rstrip("0").rstrip(".")
    return text, unit
HVAC_TO_HUB = {"heat": "HEAT", "cool": "COOL", "heat_cool": "HEATCOOL", "auto": "HEATCOOL", "off": "OFF"}
HUB_TO_HVAC = {"HEAT": "heat", "COOL": "cool", "HEATCOOL": "heat_cool", "OFF": "off"}
BACKOFF_MAX = 300


# Speaker groups made in the Google Home and Alexa apps: the integrations that bring them, and how they mark a group.
GROUP_APPS = {"Google Home": ("cast",), "Alexa": ("alexa_devices", "alexa_media")}
ALEXA_GROUP_TYPE = "A3C9PE6TNYLTCH"
CAN_TURN_OFF, CAN_STOP = 256, 4096           # media_player supported_features


def norm(name: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


class HomeAssistant(Adapter):
    brand = "ha"
    label = "Home Assistant"
    prefixes = ("ha",)
    can_rename = False

    def __init__(self, secrets: Secrets, session_factory=None) -> None:
        self.secrets = secrets
        self._session_factory = session_factory
        self.states: dict[str, dict] = {}
        self.entities: dict[str, dict] = {}      # entity registry: entity_id -> {platform, device_id, area_id, name}
        self.devices_reg: dict[str, dict] = {}   # device registry: id -> {name, area_id, model, manufacturer}
        self.areas: dict[str, str] = {}          # area_id -> name
        self.connected = False
        self.version: str | None = None
        self.error: str | None = None
        self.moved: set[str] = set()             # hub brands whose devices come from HA (set by the hub)
        self.served_by_hub = lambda: set()        # brands the hub reads itself right now (set by the hub)
        self.on_change = None                    # callback(entity_id, old_state, new_state), set by the hub
        self._task: asyncio.Task | None = None
        self._ws: Any = None
        self._next = 1
        self._pending: dict[int, asyncio.Future] = {}
        self._ready = asyncio.Event()

    # ---- configuration ----
    @property
    def config(self) -> dict:
        return self.secrets.get("home_assistant") or {}

    @property
    def active(self) -> bool:
        return bool(self.config.get("token"))

    def _session(self):
        import aiohttp
        return self._session_factory() if self._session_factory else aiohttp.ClientSession()

    async def test(self, url: str, token: str) -> dict:
        """Check the address and token with HA's REST API; returns HA's version and location name."""
        import aiohttp
        url = url.rstrip("/")
        try:
            async with self._session() as session:
                async with session.get(f"{url}/api/config", headers={"Authorization": f"Bearer {token}"},
                                       timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    if resp.status == 401:
                        raise HubError(400, "Home Assistant rejected the token. Make a long-lived access token in HA: your profile → Security.")
                    if resp.status != 200:
                        raise HubError(502, f"Home Assistant answered {resp.status} at {url}.")
                    cfg = await resp.json()
        except HubError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise HubError(504, f"Can't reach Home Assistant at {url}. Check the address (e.g. http://homeassistant.local:8123) "
                                "and that the virtual machine is running.") from exc
        return {"version": cfg.get("version"), "name": cfg.get("location_name")}

    async def connect(self, url: str, token: str) -> dict:
        info = await self.test(url, token)
        self.secrets.set("home_assistant", {"url": url.rstrip("/"), "token": token})
        await self.close()
        await self.start()
        try:
            await asyncio.wait_for(self._ready.wait(), 20)
        except asyncio.TimeoutError:
            pass
        return {**info, "connected": self.connected, "entities": len(self.states)}

    async def disconnect(self) -> None:
        await self.close()
        self.secrets.set("home_assistant", None)
        self.states.clear()

    # ---- the WebSocket ----
    async def start(self) -> None:
        if self.active and (self._task is None or self._task.done()):
            self._ready = asyncio.Event()
            self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        delay = 5
        while self.active:
            try:
                await self._session_once()
                delay = 5
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.error = f"Lost the connection to Home Assistant: {exc}"
                log.warning("Home Assistant: %s", exc)
            self.connected = False
            await asyncio.sleep(delay)
            delay = min(delay * 2, BACKOFF_MAX)

    async def _session_once(self) -> None:
        cfg = self.config
        ws_url = re.sub(r"^http", "ws", cfg["url"]) + "/api/websocket"
        async with self._session() as session:
            async with session.ws_connect(ws_url, heartbeat=30, max_msg_size=0) as ws:
                hello = await ws.receive_json()
                if hello.get("type") != "auth_required":
                    raise RuntimeError(f"unexpected greeting {hello.get('type')}")
                await ws.send_json({"type": "auth", "access_token": cfg["token"]})
                auth = await ws.receive_json()
                if auth.get("type") != "auth_ok":
                    self.error = "Home Assistant rejected the token. Make a new long-lived access token and connect again."
                    raise RuntimeError("auth_invalid")
                self.version = auth.get("ha_version")
                self._ws = ws
                reader = asyncio.create_task(self._read(ws))
                try:
                    states, ents, devs, areas = await asyncio.gather(
                        self._call({"type": "get_states"}), self._call({"type": "config/entity_registry/list"}),
                        self._call({"type": "config/device_registry/list"}), self._call({"type": "config/area_registry/list"}))
                    self.states = {s["entity_id"]: s for s in states or []}
                    self.entities = {e["entity_id"]: e for e in ents or []}
                    self.devices_reg = {d["id"]: d for d in devs or []}
                    self.areas = {a["area_id"]: a["name"] for a in areas or []}
                    await self._call({"type": "subscribe_events", "event_type": "state_changed"})
                    # New integrations add entities and devices: re-read the registries when they change.
                    for ev in ("entity_registry_updated", "device_registry_updated", "area_registry_updated"):
                        await self._call({"type": "subscribe_events", "event_type": ev})
                    self.connected, self.error = True, None
                    self._ready.set()
                    await reader
                finally:
                    reader.cancel()
                    self._ws = None
                    for fut in self._pending.values():
                        if not fut.done():
                            fut.set_exception(HubError(503, "Home Assistant disconnected"))
                    self._pending.clear()

    async def _read(self, ws) -> None:
        import aiohttp
        async for msg in ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    break
                continue
            data = msg.json()
            for item in data if isinstance(data, list) else [data]:
                self._handle(item)

    def _handle(self, item: dict) -> None:
        if item.get("type") == "result":
            fut = self._pending.pop(item.get("id"), None)
            if fut and not fut.done():
                if item.get("success"):
                    fut.set_result(item.get("result"))
                else:
                    err = item.get("error") or {}
                    fut.set_exception(HubError(400, f"Home Assistant: {err.get('message') or err.get('code') or 'failed'}"))
        elif item.get("type") == "event":
            if (item.get("event") or {}).get("event_type", "state_changed").endswith("_registry_updated"):
                self._schedule_registry_reload()
                return
            ev = (item.get("event") or {}).get("data") or {}
            eid, new = ev.get("entity_id"), ev.get("new_state")
            if not eid:
                return
            old = self.states.get(eid)
            if new is None:
                self.states.pop(eid, None)
            else:
                self.states[eid] = new
            if self.on_change:
                try:
                    self.on_change(eid, old, new)
                except Exception as exc:  # noqa: BLE001
                    log.debug("on_change: %s", exc)

    def _schedule_registry_reload(self) -> None:
        """Registry events come in bursts when an integration is added; reload once, a moment later."""
        if getattr(self, "_reload", None) and not self._reload.done():
            return

        async def reload() -> None:
            await asyncio.sleep(2)
            try:
                ents, devs, areas = await asyncio.gather(
                    self._call({"type": "config/entity_registry/list"}), self._call({"type": "config/device_registry/list"}),
                    self._call({"type": "config/area_registry/list"}))
                self.entities = {e["entity_id"]: e for e in ents or []}
                self.devices_reg = {d["id"]: d for d in devs or []}
                self.areas = {a["area_id"]: a["name"] for a in areas or []}
                if self.on_change:
                    self.on_change("", None, None)
            except Exception as exc:  # noqa: BLE001
                log.debug("registry reload: %s", exc)
        self._reload = asyncio.get_running_loop().create_task(reload())

    async def _call(self, msg: dict, timeout: float = 20) -> Any:
        if self._ws is None:
            raise HubError(503, self.error or "Not connected to Home Assistant yet.")
        mid = self._next
        self._next += 1
        fut = asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        await self._ws.send_json({**msg, "id": mid})
        return await asyncio.wait_for(fut, timeout)

    async def rest(self, method: str, path: str, body: dict | None = None) -> Any:
        """Home Assistant's REST API, for the few things its WebSocket API doesn't do (saving an automation)."""
        import aiohttp
        cfg = self.config
        try:
            async with self._session() as session:
                async with session.request(method, cfg["url"] + path, headers={"Authorization": f"Bearer {cfg['token']}"}, json=body,
                                           timeout=aiohttp.ClientTimeout(total=15)) as resp:
                    if resp.status == 401:
                        raise HubError(403, "Home Assistant only lets an administrator's token do this.")
                    if resp.status == 404:
                        raise HubError(404, "Home Assistant's editor doesn't have this one: it's written in a file there.")
                    if resp.status >= 400:
                        raise HubError(502, f"Home Assistant refused the change ({resp.status}): {(await resp.text())[:200]}")
                    return await resp.json()
        except HubError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise HubError(504, "Home Assistant didn't answer.") from exc

    async def call_service(self, domain: str, service: str, entity_id: str, data: dict | None = None) -> None:
        await self._call({"type": "call_service", "domain": domain, "service": service,
                          "target": {"entity_id": entity_id}, "service_data": data or {}})

    # ---- entities ----
    def platform(self, entity_id: str) -> str | None:
        return (self.entities.get(entity_id) or {}).get("platform")

    def area(self, entity_id: str) -> str | None:
        e = self.entities.get(entity_id) or {}
        area_id = e.get("area_id") or (self.devices_reg.get(e.get("device_id")) or {}).get("area_id")
        return self.areas.get(area_id) if area_id else None

    def name(self, entity_id: str) -> str:
        st = self.states.get(entity_id) or {}
        return (st.get("attributes") or {}).get("friendly_name") or (self.entities.get(entity_id) or {}).get("name") or entity_id

    def entities_for(self, brand: str) -> list[str]:
        platforms = BRAND_PLATFORMS.get(brand, ())
        return sorted(eid for eid in self.states if self.is_device(eid) and self.platform(eid) in platforms)

    def _shown(self, entity_id: str) -> bool:
        """Not a setting or diagnostic toggle (Sonos crossfade, a plug's LED), not hidden or disabled in HA, not a Hue
        room or zone (HA lists those as lights, which would show every bulb twice and count its power twice), and not
        a duplicate of a brand the hub reads directly (Rain Bird, LG ThinQ, Govee…)."""
        reg = self.entities.get(entity_id) or {}
        if reg.get("entity_category") or reg.get("hidden_by") or reg.get("disabled_by"):
            return False
        a = (self.states.get(entity_id) or {}).get("attributes") or {}
        if a.get("is_hue_group") or (isinstance(a.get("entity_id"), list) and not self._speaker_group(entity_id)):
            return False
        return True

    def _speaker_group(self, entity_id: str) -> bool:
        """A media player group made in HA: shown, unlike light groups, because it's how all speakers play or stop at once."""
        a = (self.states.get(entity_id) or {}).get("attributes") or {}
        return entity_id.startswith("media_player.") and isinstance(a.get("entity_id"), list)

    def group_app(self, entity_id: str) -> str | None:
        """Where a speaker group was made, or None for anything that isn't one."""
        if self._speaker_group(entity_id):
            return "Home Assistant"
        if not entity_id.startswith("media_player."):
            return None
        platform = self.platform(entity_id)
        reg = self.devices_reg.get((self.entities.get(entity_id) or {}).get("device_id")) or {}
        model = (reg.get("model") or "").lower()
        if platform == "cast" and model == "google cast group":
            return "Google Home"
        if platform in GROUP_APPS["Alexa"] and (reg.get("model_id") == ALEXA_GROUP_TYPE or model == "speaker group"):
            return "Alexa"
        return None

    def speaker_groups(self) -> list[dict]:
        """Per app: whether Home Assistant is connected to it, and the groups it brings."""
        out = []
        for app, platforms in GROUP_APPS.items():
            players = [e for e in self.states if e.startswith("media_player.") and self.platform(e) in platforms]
            out.append({"app": app, "connected": any(self.platform(e) in platforms for e in self.entities),
                        "groups": sorted(self.name(e) for e in players if self.group_app(e) and self._shown_here(e))})
        return out

    async def sync_speaker_groups(self, wait: float = 20) -> list[dict]:
        """Have Home Assistant read the Google and Alexa speakers again, so a group made a moment ago appears."""
        for platforms in GROUP_APPS.values():
            for platform in platforms:
                eid = next((e for e in self.entities if self.platform(e) == platform and not self.entities[e].get("disabled_by")), None)
                if eid:
                    await self.call_service("homeassistant", "reload_config_entry", eid)
        end = time.monotonic() + wait
        while time.monotonic() < end:         # Google speakers are found again one by one
            await asyncio.sleep(min(2, wait))
            if all(g["groups"] for g in self.speaker_groups() if g["connected"]):
                break
        self._schedule_registry_reload()
        return self.speaker_groups()

    def _shown_here(self, entity_id: str) -> bool:
        brand = self._brand_of(entity_id)
        return self._shown(entity_id) and (brand is None or brand in self.moved or brand not in self.served_by_hub())

    def is_device(self, entity_id: str) -> bool:
        """A thing a person controls, shown as a device of its own."""
        return entity_id.split(".", 1)[0] in CONTROL_DOMAINS and self._shown(entity_id)

    def _brand_of(self, entity_id: str) -> str | None:
        p = self.platform(entity_id)
        return next((b for b, ps in BRAND_PLATFORMS.items() if p in ps), None)

    def _groups(self) -> dict[str, list[str]]:
        """Hub device id → the HA entities it shows: its main entity first, then the device's sensors, selects, buttons…
        A device with no control of its own (a printer, the router) becomes a sensor device."""
        by_dev: dict[str, list[str]] = {}
        groups = set()                       # HA devices that are Hue rooms or zones: none of their entities are devices
        for eid, st in self.states.items():
            a = st.get("attributes") or {}
            if a.get("is_hue_group") or (isinstance(a.get("entity_id"), list) and not self._speaker_group(eid)):
                groups.add((self.entities.get(eid) or {}).get("device_id"))
        groups.discard(None)
        for eid in sorted(self.states):
            dom = eid.split(".", 1)[0]
            if dom not in CONTROL_DOMAINS and dom not in AUX_DOMAINS or not self._shown_here(eid):
                continue
            dev = (self.entities.get(eid) or {}).get("device_id") or f"entity:{eid}"
            if dev in groups:
                continue
            by_dev.setdefault(dev, []).append(eid)
        out: dict[str, list[str]] = {}
        for eids in by_dev.values():
            mains = sorted((e for e in eids if e.split(".", 1)[0] in CONTROL_DOMAINS),
                           key=lambda e: PRIORITY.index(e.split(".", 1)[0]))
            aux = [e for e in eids if e.split(".", 1)[0] not in CONTROL_DOMAINS]
            if mains:
                for m in mains:
                    out[f"ha:{m}"] = [m]
                out[f"ha:{mains[0]}"] += aux
            else:
                out[f"ha:{aux[0]}"] = aux
        return out

    def _device_name(self, eid: str) -> str:
        reg = self.devices_reg.get((self.entities.get(eid) or {}).get("device_id")) or {}
        return reg.get("name_by_user") or reg.get("name") or self.name(eid)

    async def devices(self) -> list[Device]:
        out = [self._to_device(eids) for eids in self._groups().values()]
        return [d for d in out if d.kind != "sensor" or d.details or d.controls]

    # Scenes (Hue scenes and any other HA scene of a brand served from HA)
    async def scenes(self) -> list[Scene]:
        out = []
        for eid, st in self.states.items():
            if not eid.startswith("scene.") or self._brand_of(eid) not in self.moved:
                continue
            a = st.get("attributes") or {}
            out.append(Scene(id=f"ha:{eid}", brand=self._brand_of(eid) or "ha", name=a.get("name") or self.name(eid),
                             group=a.get("group_name") or self.area(eid), dynamic=bool(a.get("is_dynamic")),
                             active=False))
        return sorted(out, key=lambda s: ((s.group or ""), s.name))

    async def activate_scene(self, scene_id: str, dynamic: bool) -> None:
        eid = scene_id.split(":", 1)[1]
        if eid not in self.states:
            raise HubError(404, "Unknown scene")
        if dynamic and self.platform(eid) == "hue":
            return await self._call({"type": "call_service", "domain": "hue", "service": "activate_scene",
                                     "target": {"entity_id": eid}, "service_data": {"dynamic": True}})
        await self.call_service("scene", "turn_on", eid)

    def _to_device(self, eids: list[str]) -> Device:
        d = self._main_device(eids[0], sensor_only=eids[0].split(".", 1)[0] not in CONTROL_DOMAINS)
        if len(eids) > 1 or d.kind == "sensor":
            self._attach(d, eids if d.kind == "sensor" else eids[1:])
        return d

    def _label(self, eid: str, device_name: str) -> str:
        """'Router Download speed' on device 'Router' → 'Download speed'; leading words shared with the device are dropped."""
        name = self.name(eid)
        words, dev = name.split(), device_name.lower().split()
        n = 0
        while n < min(len(words), len(dev)) and words[n].lower() == dev[n]:
            n += 1
        return " ".join(words[n:]).strip(" -·:") or name

    def _attach(self, d: Device, aux: list[str]) -> None:
        """Readings (sensors) and controls (selects, numbers, buttons, a TV's remote) of the same HA device."""
        dev_name = self._device_name(aux[0]) if d.kind == "sensor" else d.name
        for eid in aux:
            st = self.states[eid]
            a, value, dom = st.get("attributes") or {}, st.get("state"), eid.split(".", 1)[0]
            label = self._label(eid, dev_name)
            if value in ("unavailable", "unknown", None) and dom not in ("button", "event"):
                continue
            if dom == "sensor":
                unit, dc = a.get("unit_of_measurement") or "", a.get("device_class")
                if dc == "power" and unit == "W" and d.watts is None:
                    try:
                        d.watts = round(float(value), 1)
                    except ValueError:
                        pass
                if dc == "battery" and unit == "%" and d.battery is None:
                    try:
                        d.battery = round(float(value))
                    except ValueError:
                        pass
                if dc == "timestamp":
                    value = value[:16].replace("T", " ")
                else:
                    value, unit = tidy(value, unit)
                d.details.append({"label": label, "value": f"{value} {unit}".strip()})
            elif dom == "binary_sensor":
                on, off = BINARY.get(a.get("device_class") or "", ("On", "Off"))
                d.details.append({"label": label, "value": on if value == "on" else off})
            elif dom == "event":
                if value not in ("unknown", "unavailable", None):
                    d.details.append({"label": label, "value": f"{a.get('event_type') or 'event'} at {value[11:16]}"})
            elif dom == "select":
                d.controls.append({"id": eid, "type": "select", "label": label, "value": value, "options": list(a.get("options") or [])})
            elif dom == "number":
                d.controls.append({"id": eid, "type": "number", "label": label, "value": value, "min": a.get("min"),
                                   "max": a.get("max"), "step": a.get("step"), "unit": a.get("unit_of_measurement")})
            elif dom == "button":
                d.controls.append({"id": eid, "type": "button", "label": label})
            elif dom in ("remote", "input_boolean"):
                d.controls.append({"id": eid, "type": "switch", "label": "Remote" if dom == "remote" and label == d.name else label,
                                   "value": value == "on"})
        if d.kind == "sensor":
            d.media = " · ".join(x["value"] for x in d.details[:2]) or None

    def _main_device(self, eid: str, sensor_only: bool = False) -> Device:
        st = self.states[eid]
        a = st.get("attributes") or {}
        domain, state = eid.split(".", 1)[0], st.get("state")
        online = state not in ("unavailable", "unknown")
        reg_dev = self.devices_reg.get((self.entities.get(eid) or {}).get("device_id")) or {}
        dev = dict(id=f"ha:{eid}", brand=self._brand_of(eid) or self.platform(eid) or "ha", name=self.name(eid),
                   kind="sensor" if sensor_only else KIND[domain], model=reg_dev.get("model"), model_id=reg_dev.get("model_id"),
                   online=online)
        if sensor_only:
            dev.update(name=self._device_name(eid), online=True)
            return Device(**dev, capabilities=[])
        if domain in ("light", "switch", "fan"):
            caps = ["onoff"]
            bri = a.get("brightness")
            modes = set(a.get("supported_color_modes") or [])
            if domain == "light" and (bri is not None or modes - {"onoff"}):
                caps.append("brightness")
            return Device(**dev, on=state == "on", brightness=round(bri / 2.55) or 1 if bri else None, capabilities=caps,
                          watts=a.get("current_power_w"))
        if domain == "cover":
            pos = a.get("current_position")
            moving = state in ("opening", "closing")
            media = state.title() + "…" if moving else "Open" if state == "open" and (pos is None or pos >= 98) else \
                "Closed" if state == "closed" else f"{pos}% open" if pos is not None else state
            return Device(**dev, on=state in ("open", "opening"), level=pos, level_max=100, media=media,
                          actions=[{"id": "open", "label": "Open"}, {"id": "stop", "label": "Stop"}, {"id": "close", "label": "Close"}],
                          capabilities=["onoff", "blind", "actions"] + (["position"] if pos is not None else []))
        if domain == "climate":
            hvac = a.get("hvac_action") or ""
            t = {"current": a.get("current_temperature"), "humidity": a.get("current_humidity"),
                 "mode": HVAC_TO_HUB.get(state, "OFF"), "modes": [HVAC_TO_HUB[m] for m in a.get("hvac_modes") or [] if m in HVAC_TO_HUB],
                 "hvac": "HEATING" if hvac == "heating" else "COOLING" if hvac == "cooling" else "OFF",
                 "heat": a.get("target_temp_low") or (a.get("temperature") if state == "heat" else None),
                 "cool": a.get("target_temp_high") or (a.get("temperature") if state == "cool" else None), "eco": None, "fan": None}
            return Device(**dev, on=t["hvac"] in ("HEATING", "COOLING"), thermostat=t, capabilities=["thermostat"],
                          media=f"{t['hvac'].title() if t['hvac'] != 'OFF' else t['mode'].title()} · {t['current']}° inside")
        if domain == "lock":
            return Device(**dev, on=state == "locked", media=state.title(), capabilities=["lock"])
        if domain == "media_player":
            if a.get("device_class") in ("tv", "receiver") or "tv" in eid or "television" in (reg_dev.get("model") or "").lower():
                dev["kind"] = "tv"
            sources = [{"id": x, "label": x} for x in a.get("source_list") or []]
            playing, media = state == "playing", a.get("media_title") or a.get("app_name") or a.get("source")
            if self._speaker_group(eid):          # HA says only "on" when some of them play
                n = sum((self.states.get(m) or {}).get("state") == "playing" for m in a["entity_id"])
                dev.update(kind="speaker", group="Home Assistant", members=[f"ha:{m}" for m in a["entity_id"]])
                playing, media = n > 0, f"{n} of {len(a['entity_id'])} speakers" if n else f"{len(a['entity_id'])} speakers"
            elif app := self.group_app(eid):
                dev.update(kind="speaker", group=app)
            caps = ["onoff"] + (["volume"] if "volume_level" in a or dev["kind"] == "speaker" else []) + (["mute"] if "is_volume_muted" in a else []) + ["playback"] + (["source"] if sources else [])
            return Device(**dev, on=state not in ("off", "standby"), playing=playing, media=media,
                          volume=round((a.get("volume_level") or 0) * 100) if a.get("volume_level") is not None else None,
                          muted=a.get("is_volume_muted"), source=a.get("source"), sources=sources, capabilities=caps)
        if domain == "vacuum":
            return Device(**dev, on=state == "cleaning", media=state.title(), battery=a.get("battery_level"),
                          actions=[{"id": "clean", "label": "Clean"}, {"id": "dock", "label": "Dock"}], capabilities=["actions"])
        return Device(**dev, media=state, capabilities=[])

    def names(self) -> dict[str, str]:
        return {i: self._device_name(e[0]) if e[0].split(".", 1)[0] not in CONTROL_DOMAINS else self.name(e[0]) for i, e in self._groups().items()}

    async def set_state(self, device_id: str, state: StateIn) -> None:
        eid = device_id.split(":", 1)[1]
        domain = eid.split(".", 1)[0]
        if eid not in self.states:
            raise HubError(404, "Unknown Home Assistant entity")
        if state.control:
            return await self._control(device_id, state.control, state.value)
        if domain == "lock":
            if state.locked is None:
                raise HubError(400, "Locks lock or unlock.")
            return await self.call_service("lock", "lock" if state.locked else "unlock", eid)
        if domain == "cover":
            if state.position is not None:
                return await self.call_service("cover", "set_cover_position", eid, {"position": state.position})
            action = state.action or {True: "open", False: "close"}.get(state.on)
            if action in ("open", "close", "stop"):
                return await self.call_service("cover", {"open": "open_cover", "close": "close_cover", "stop": "stop_cover"}[action], eid)
            raise HubError(400, "Blinds open, close, stop or go to a position.")
        if domain == "climate":
            if state.thermostat_mode:
                await self.call_service("climate", "set_hvac_mode", eid, {"hvac_mode": HUB_TO_HVAC[state.thermostat_mode]})
            if state.heat_f is not None and state.cool_f is not None:
                await self.call_service("climate", "set_temperature", eid, {"target_temp_low": state.heat_f, "target_temp_high": state.cool_f})
            elif state.heat_f is not None or state.cool_f is not None:
                await self.call_service("climate", "set_temperature", eid, {"temperature": state.heat_f if state.heat_f is not None else state.cool_f})
            return
        if domain == "vacuum" and state.action in ("clean", "dock"):
            return await self.call_service("vacuum", "start" if state.action == "clean" else "return_to_base", eid)
        if domain == "media_player" and state.volume is not None:
            return await self.call_service("media_player", "volume_set", eid, {"volume_level": state.volume / 100})
        if domain == "media_player" and state.source:
            if state.source not in ((self.states[eid].get("attributes") or {}).get("source_list") or []):
                raise HubError(400, "That isn't one of its inputs.")
            return await self.call_service("media_player", "select_source", eid, {"source": state.source})
        if domain == "media_player" and state.muted is not None:
            return await self.call_service("media_player", "volume_mute", eid, {"is_volume_muted": state.muted})
        if domain == "media_player" and state.playback:
            return await self.call_service("media_player", {"play": "media_play", "pause": "media_pause", "next": "media_next_track",
                                                            "previous": "media_previous_track"}[state.playback], eid)
        if state.brightness is not None and domain == "light":
            return await self.call_service("light", "turn_on", eid, {"brightness_pct": state.brightness})
        if domain == "media_player" and state.on is False:         # an Alexa speaker can't be turned off, only stopped
            can = (self.states[eid].get("attributes") or {}).get("supported_features") or 0
            if can & CAN_STOP and not can & CAN_TURN_OFF:
                return await self.call_service("media_player", "media_stop", eid)
        if state.on is not None:
            return await self.call_service(domain if domain in ("light", "switch", "fan", "media_player") else "homeassistant",
                                           "turn_on" if state.on else "turn_off", eid)
        raise HubError(400, "Home Assistant devices can't do that from the hub; use the HA app.")

    async def _control(self, device_id: str, control: str, value: Any) -> None:
        """One of a device's extra controls. Only entities that belong to this device, and never a lock."""
        if control not in (self._groups().get(device_id) or []) \
                or control.split(".", 1)[0] not in ("select", "number", "button", "remote", "input_boolean"):
            raise HubError(404, "That control isn't on this device.")
        dom, a = control.split(".", 1)[0], (self.states[control].get("attributes") or {})
        if dom == "select":
            if value not in (a.get("options") or []):
                raise HubError(400, "Pick one of the options.")
            return await self.call_service("select", "select_option", control, {"option": value})
        if dom == "number":
            try:
                v = float(value)
            except (TypeError, ValueError) as exc:
                raise HubError(400, "A number, please.") from exc
            lo, hi = a.get("min"), a.get("max")
            if lo is not None and v < lo or hi is not None and v > hi:
                raise HubError(400, f"Between {lo} and {hi}.")
            return await self.call_service("number", "set_value", control, {"value": v})
        if dom == "button":
            return await self.call_service("button", "press", control)
        if not isinstance(value, bool):
            raise HubError(400, "On or off.")
        return await self.call_service(dom, "turn_on" if value else "turn_off", control)

    async def status(self) -> dict:
        cfg = self.config
        return {"connected": bool(cfg.get("token")), "online": self.connected, "url": cfg.get("url"),
                "version": self.version, "entities": len(self.states), "error": self.error, "devices": len(self.names())}

    async def close(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self.connected = False
