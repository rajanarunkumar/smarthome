"""Schedules that live in other places: read here, so one list shows everything that runs in the house.

Changed here where the place allows it (Kasa plugs, Home Assistant automations, on/off for the Hue app's automations and
Sonos alarms); the rest is shown with where to change it. Each source stands alone: one that fails is reported and
the others still show.
"""
from __future__ import annotations

import asyncio
import copy
import logging
import re
import time
from typing import Any

import httpx

from .adapters.base import Adapter
from .models import DAYS, Action, HubError, Schedule, ScheduleIn, Trigger

log = logging.getLogger(__name__)
HUE_DAYS = {"monday": "mon", "tuesday": "tue", "wednesday": "wed", "thursday": "thu", "friday": "fri", "saturday": "sat", "sunday": "sun"}


def _list(x: Any) -> list:
    return x if isinstance(x, list) else [] if x is None else [x]


def _pct(value: Any) -> int | None:
    return None if value is None else max(1, min(100, round(float(value))))


def _clock(hhmm: str) -> str:
    h, m = map(int, hhmm.split(":")[:2])
    return f"{h % 12 or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"


class Source(Adapter):
    can_rename = False

    def __init__(self, hub: Any) -> None:
        self.hub = hub


# ---- Home Assistant automations ----
SERVICES = {"turn_on": True, "turn_off": False, "open_cover": True, "close_cover": False}


def parse_offset(value: Any) -> int | None:
    """Home Assistant's sun offset ("-00:30:00", seconds, or {"minutes": 5}) in minutes."""
    if value in (None, "", 0):
        return 0
    if isinstance(value, dict):
        try:
            return round(float(value.get("hours", 0)) * 60 + float(value.get("minutes", 0)) + float(value.get("seconds", 0)) / 60)
        except (TypeError, ValueError):
            return None
    if isinstance(value, (int, float)):
        return round(value / 60)
    m = re.fullmatch(r"([+-]?)(\d+):(\d{2})(?::(\d{2}))?", str(value).strip())
    return None if not m else (-1 if m[1] == "-" else 1) * (int(m[2]) * 60 + int(m[3]))


class HaAutomations(Source):
    brand, label, prefixes = "ha_automations", "Home Assistant automations", ("haauto",)

    @property
    def active(self) -> bool:
        return self.hub.ha.active

    async def _config(self, eid: str) -> dict:
        return ((await self.hub.ha._call({"type": "automation/config", "entity_id": eid})) or {}).get("config") or {}

    async def schedules(self) -> list[Schedule]:
        ha = self.hub.ha
        ids = sorted(e for e in ha.states if e.startswith("automation."))
        if not ids:
            return []
        if not ha.connected:
            raise HubError(503, ha.error or "Home Assistant isn't connected.")
        gate = asyncio.Semaphore(8)

        async def one(eid: str) -> Schedule | None:
            async with gate:
                return self._read(eid, await self._config(eid))
        found = await asyncio.gather(*(one(e) for e in ids), return_exceptions=True)
        if all(isinstance(f, BaseException) for f in found):
            raise HubError(502, f"The automations couldn't be read: {found[0]}")
        return [f for f in found if isinstance(f, Schedule)]

    @staticmethod
    def _triggers(cfg: dict) -> list[dict]:
        return [t for t in _list(cfg.get("triggers", cfg.get("trigger"))) if isinstance(t, dict)]

    @staticmethod
    def _type(t: dict) -> str | None:
        return t.get("trigger") or t.get("platform")

    @staticmethod
    def _weekday(cfg: dict) -> dict | None:
        """The part of the automation that says which days: on its trigger, or a time condition with only weekdays."""
        for t in HaAutomations._triggers(cfg):
            if t.get("weekday"):
                return t
        for c in _list(cfg.get("conditions", cfg.get("condition"))):
            if isinstance(c, dict) and c.get("condition") == "time" and c.get("weekday"):
                return c
        return None

    def _read(self, eid: str, cfg: dict) -> Schedule | None:
        """None for automations that react to something (motion, a button) instead of the clock."""
        timed = [t for t in self._triggers(cfg) if self._type(t) in ("time", "sun")]
        if not timed:
            return None
        times: list[Trigger] = []
        for t in timed:
            if self._type(t) == "sun":
                off = parse_offset(t.get("offset"))
                if t.get("event") in ("sunrise", "sunset") and off is not None and abs(off) <= 180:
                    times.append(Trigger(type=t["event"], offset_min=off))
            else:
                times += [Trigger(time=str(a)[:5]) for a in _list(t.get("at")) if re.match(r"^([01]\d|2[0-3]):[0-5]\d", str(a))]
        when = self._weekday(cfg)
        days = [d for d in DAYS if when is None or d in _list(when.get("weekday"))]
        others = [c for c in _list(cfg.get("conditions", cfg.get("condition"))) if c is not when]
        targets, action, what = self._actions(cfg)
        simple = len(self._triggers(cfg)) == 1 and len(times) == 1 and not isinstance(timed[0].get("at"), list)
        detail = [w for w in (
            "Also runs at " + ", ".join(self._when(t) for t in times[1:]) if len(times) > 1 else None,
            "Can also be started by something else" if len(self._triggers(cfg)) > len(timed) else None,
            "Its time comes from a Home Assistant setting" if not times else None,
            "Only when its other conditions are met" if others else None) if w]
        st = self.hub.ha.states.get(eid) or {}
        editable = simple and bool((st.get("attributes") or {}).get("id"))
        return Schedule(id=f"haauto:{eid}", brand="ha", runs_on="Home Assistant", origin="app", name=self.hub.ha.name(eid),
                        device_ids=targets, action=action, trigger=times[0] if times else None, days=days, summary=what, detail=detail,
                        enabled=st.get("state") == "on", can_delete=False, edit=["time", "days"] if editable else [],
                        where=None if editable else "Home Assistant → Settings → Automations")

    @staticmethod
    def _when(t: Trigger) -> str:
        return _clock(t.time) if t.type == "time" else t.type + (f" {t.offset_min:+d} min" if t.offset_min else "")

    def _actions(self, cfg: dict) -> tuple[list[str], Action | None, str | None]:
        """(devices, the one thing it does to them, or a description when it does more than that)"""
        ha, ids, actions, words = self.hub.ha, [], [], []
        steps = [a for a in _list(cfg.get("actions", cfg.get("action"))) if isinstance(a, dict)]
        for step in steps:
            service = str(step.get("action") or step.get("service") or "")
            if "." not in service:
                actions.append(None)
                continue
            data = {**(step.get("data") or {})}
            target = {**(step.get("target") or {}), **{k: v for k, v in {**step, **data}.items() if k in ("entity_id", "device_id", "area_id")}}
            domain, verb = service.split(".", 1)
            eids = [e for e in _list(target.get("entity_id")) if isinstance(e, str)]
            for dev in _list(target.get("device_id")):
                eids += [e for e, r in ha.entities.items() if r.get("device_id") == dev and f"ha:{e}" in self.hub.last_devices]
            for area in _list(target.get("area_id")):
                eids += [i[3:] for i in self.hub.last_devices if i.startswith(f"ha:{domain}.")
                         and ha.areas.get(area) and ha.area(i[3:]) == ha.areas[area]]
            ids += [f"ha:{e}" for e in eids if f"ha:{e}" in self.hub.last_devices and f"ha:{e}" not in ids]
            words.append(f"{verb.replace('_', ' ').capitalize()}" + (f": {', '.join(ha.name(e) for e in eids[:4])}" if eids else ""))
            if verb == "set_cover_position" and isinstance(data.get("position"), (int, float)):
                actions.append(Action(on=data["position"] > 0, position=int(data["position"])))
            elif verb in SERVICES and domain != "lock":
                bri = data.get("brightness_pct") if SERVICES[verb] else None
                actions.append(Action(on=SERVICES[verb], brightness=_pct(bri) if isinstance(bri, (int, float)) and bri else None))
            else:
                actions.append(None)
        one = actions[0] if actions and actions[0] is not None and ids and all(a == actions[0] for a in actions) else None
        return ids, one, None if one else "; ".join(words)[:200] or "Runs its own steps in Home Assistant"

    async def set_schedule_enabled(self, schedule_id: str, enabled: bool) -> None:
        eid = schedule_id.split(":", 1)[1]
        if not eid.startswith("automation.") or eid not in self.hub.ha.states:
            raise HubError(404, "Schedule not found")
        await self.hub.ha.call_service("automation", "turn_on" if enabled else "turn_off", eid)
        self.hub.ha.states[eid] = {**self.hub.ha.states[eid], "state": "on" if enabled else "off"}

    async def update_schedule(self, schedule_id: str, spec: ScheduleIn) -> None:
        """Changes only its time and days; everything else in the automation stays as it is."""
        eid = schedule_id.split(":", 1)[1]
        uid = ((self.hub.ha.states.get(eid) or {}).get("attributes") or {}).get("id")
        if not eid.startswith("automation.") or not uid:
            raise HubError(400, "This automation can only be changed in Home Assistant.")
        path = f"/api/config/automation/config/{uid}"
        cfg = await self.hub.ha.rest("GET", path)        # not found: it's written in a file Home Assistant's editor can't change
        triggers = self._triggers(cfg)
        if len(triggers) != 1 or self._type(triggers[0]) not in ("time", "sun"):
            raise HubError(409, "This automation changed in Home Assistant. Refresh and look again.")
        new = copy.deepcopy(cfg)
        old = self._triggers(new)[0]
        kind = "trigger" if "trigger" in old else "platform"
        keep = {k: v for k, v in old.items() if k in ("id", "alias", "enabled", "weekday")}
        t = spec.trigger
        if t.type == "time":
            trig = {**keep, kind: "time", "at": f"{t.time}:00"}
        else:
            sign, off = "-" if t.offset_min < 0 else "", abs(t.offset_min)
            trig = {**keep, kind: "sun", "event": t.type, **({"offset": f"{sign}{off // 60:02d}:{off % 60:02d}:00"} if off else {})}
            trig.pop("weekday", None)                    # only time triggers have it: the days go in a condition instead
        new["triggers" if "triggers" in new else "trigger"] = [trig]
        when = self._weekday(new)
        if when is not None:
            when["weekday"] = list(spec.days)
        elif len(spec.days) < 7:
            key = "conditions" if "conditions" in new or "triggers" in new else "condition"
            new[key] = [*_list(new.get(key)), {"condition": "time", "weekday": list(spec.days)}]
        await self.hub.ha.rest("POST", path, new)
        saved = self._read(eid, await self.hub.ha.rest("GET", path))
        if saved is None or saved.trigger != t or set(saved.days) != set(spec.days):
            raise HubError(502, "Home Assistant didn't keep the change. Check the automation there.")


# ---- Sonos alarms (Home Assistant lists each as a switch) ----
class SonosAlarms(Source):
    brand, label, prefixes = "sonos_alarms", "Sonos alarms", ("sonosalarm",)

    @property
    def active(self) -> bool:
        return self.hub.ha.active

    def _days(self, rec: str) -> list[str]:
        rec = (rec or "").upper()
        if rec == "WEEKDAYS":
            return DAYS[:5]
        if rec == "WEEKENDS":
            return DAYS[5:]
        if rec.startswith("ON_"):                       # digits, Sunday = 0
            return [d for i, d in enumerate(DAYS) if str((i + 1) % 7) in rec[3:]]
        return list(DAYS) if rec == "DAILY" else []

    async def schedules(self) -> list[Schedule]:
        out, ha = [], self.hub.ha
        for eid, st in sorted(ha.states.items()):
            a = st.get("attributes") or {}
            if not eid.startswith("switch.") or ha.platform(eid) != "sonos" or "alarm_id" not in a or not re.match(r"\d\d:\d\d", str(a.get("time"))):
                continue
            dev = (ha.entities.get(eid) or {}).get("device_id")
            speakers = [i for i in self.hub.last_devices if dev and i.startswith("ha:media_player.") and (ha.entities.get(i[3:]) or {}).get("device_id") == dev]
            vol = a.get("volume")
            vol = _pct(vol * 100 if isinstance(vol, float) and vol <= 1 else vol) if vol else None
            days = self._days(str(a.get("recurrence")))
            out.append(Schedule(id=f"sonosalarm:{eid}", brand="sonos", runs_on="Sonos", origin="app", name="Sonos alarm", device_ids=speakers,
                                device_names=[] if speakers else [ha.name(eid)], action=Action(on=True, volume=vol), trigger=Trigger(time=str(a["time"])[:5]),
                                days=days, detail=[] if days else ["Plays once"], enabled=st.get("state") == "on", can_delete=False,
                                where="the Sonos app → Alarms"))
        return out

    async def set_schedule_enabled(self, schedule_id: str, enabled: bool) -> None:
        eid = schedule_id.split(":", 1)[1]
        st = self.hub.ha.states.get(eid)
        if not st or "alarm_id" not in (st.get("attributes") or {}):
            raise HubError(404, "Schedule not found")
        await self.hub.ha.call_service("switch", "turn_on" if enabled else "turn_off", eid)
        self.hub.ha.states[eid] = {**st, "state": "on" if enabled else "off"}


# ---- Hue: automations made in the Hue app, and older schedules kept on the bridge ----
def _find(node: Any, key: str) -> Any:
    if isinstance(node, dict):
        if key in node:
            return node[key]
        node = list(node.values())
    if isinstance(node, list):
        for x in node:
            hit = _find(x, key)
            if hit is not None:
                return hit
    return None


class HueApp(Source):
    brand, label, prefixes = "hue_app", "Hue", ("hueapp", "huev1")
    transport: httpx.AsyncBaseTransport | None = None

    @property
    def config(self) -> dict:
        return self.hub.secrets.get("hue") or {}

    @property
    def active(self) -> bool:
        return bool(self.config.get("host") and self.config.get("app_key"))

    async def _do(self, method: str, path: str, body: dict | None = None) -> Any:
        # The bridge's certificate is signed by Signify's own CA, not a public one.
        async with httpx.AsyncClient(base_url=f"https://{self.config['host']}", headers={"hue-application-key": self.config["app_key"]}, timeout=8,
                                     trust_env=False, **({"transport": self.transport} if self.transport else {"verify": False})) as c:
            try:
                r = await c.request(method, path.replace("{key}", self.config["app_key"]), json=body)
            except httpx.HTTPError as exc:
                raise HubError(504, "The Hue Bridge didn't answer.") from exc
        if r.status_code in (401, 403):
            raise HubError(409, "The Hue Bridge no longer accepts the hub's key.")
        data = r.json() if r.content else {}
        errors = data.get("errors") if isinstance(data, dict) else [x["error"] for x in data if isinstance(x, dict) and "error" in x]
        if r.status_code >= 400 or errors:
            raise HubError(502, "The Hue Bridge refused: " + "; ".join(str(e.get("description")) for e in errors or [{"description": r.status_code}]))
        return data

    async def _v2(self, resource: str) -> list[dict]:
        return (await self._do("GET", f"/clip/v2/resource/{resource}")).get("data") or []

    async def schedules(self) -> list[Schedule]:
        behaviors, rooms, zones, scenes, old = await asyncio.gather(
            self._v2("behavior_instance"), self._v2("room"), self._v2("zone"), self._v2("scene"), self._do("GET", "/api/{key}/schedules"))
        names = {x["id"]: x["metadata"]["name"] for x in rooms + zones + scenes}
        out = [s for s in (self._behavior(b, names) for b in behaviors) if s]
        if old:
            lights = await self._do("GET", "/api/{key}/lights")
            out += [self._v1(i, s, lights) for i, s in old.items()]
        return out

    def _behavior(self, b: dict, names: dict[str, str]) -> Schedule | None:
        cfg = b.get("configuration") or {}
        point = _find(cfg, "time_point")
        if not isinstance(point, dict):
            return None                                  # a dimmer or motion sensor, not a schedule
        trigger = None
        if point.get("type") == "time" and "hour" in (point.get("time") or {}):
            trigger = Trigger(time=f"{point['time']['hour']:02d}:{point['time'].get('minute', 0):02d}")
        elif point.get("type") in ("sunrise", "sunset"):
            off = int((point.get("offset") or {}).get("minutes") or 0)
            trigger = Trigger(type=point["type"], offset_min=max(-180, min(180, off)))
        rec = _find(cfg, "recurrence_days")
        days = [HUE_DAYS[d] for d in HUE_DAYS if d in rec] if isinstance(rec, list) else []
        where, scenes = [], []

        def walk(x: Any) -> None:
            if isinstance(x, dict):
                if x.get("rid") in names:
                    (scenes if x.get("rtype") == "scene" else where).append(names[x["rid"]])
                x = list(x.values())
            if isinstance(x, list):
                for y in x:
                    walk(y)
        walk(cfg)
        title = (b.get("metadata") or {}).get("name") or "Hue automation"
        return Schedule(id=f"hueapp:{b['id']}", brand="hue", runs_on="Hue Bridge", origin="app", name=title, device_names=list(dict.fromkeys(where)),
                        trigger=trigger, days=days, enabled=bool(b.get("enabled")), can_delete=False,
                        summary=title + (f" ({', '.join(dict.fromkeys(scenes))})" if scenes else ""),
                        detail=[] if days else ["Doesn't repeat, or repeats in a way the hub can't read"], where="the Hue app → Automations")

    @staticmethod
    def _v1(sid: str, s: dict, lights: dict) -> Schedule:
        m = re.match(r"^W(\d+)/T(\d{2}:\d{2})", s.get("localtime") or "")
        body = (s.get("command") or {}).get("body") or {}
        light = re.search(r"/lights/(\d+)/", (s.get("command") or {}).get("address") or "")
        action = Action(on=body["on"], brightness=_pct(body["bri"] / 2.54) if body["on"] and body.get("bri") else None) if isinstance(body.get("on"), bool) else None
        return Schedule(id=f"huev1:{sid}", brand="hue", runs_on="Hue Bridge", origin="hub" if s.get("description") == "smarthome-hub" else "app",
                        name=s.get("name") or "Hue schedule", device_names=[(lights.get(light[1]) or {}).get("name", "Hue light")] if light else [],
                        action=action, trigger=Trigger(time=m[2]) if m else None, days=[d for i, d in enumerate(DAYS) if m and int(m[1]) & (1 << (6 - i))],
                        enabled=s.get("status") == "enabled", summary=None if action else "Kept on the Hue Bridge")

    async def set_schedule_enabled(self, schedule_id: str, enabled: bool) -> None:
        kind, rid = schedule_id.split(":", 1)
        if kind == "huev1":
            await self._do("PUT", f"/api/{{key}}/schedules/{rid}", {"status": "enabled" if enabled else "disabled"})
            return
        await self._do("PUT", f"/clip/v2/resource/behavior_instance/{rid}", {"enabled": enabled})

    async def delete_schedule(self, schedule_id: str) -> None:
        kind, rid = schedule_id.split(":", 1)
        if kind != "huev1":
            raise HubError(400, "Delete this one in the Hue app.")
        await self._do("DELETE", f"/api/{{key}}/schedules/{rid}")


# ---- Kasa: rules stored on the plug or switch, read over the home network ----
SUN_OPT = {0: "time", 1: "sunrise", 2: "sunset"}
SUNDAY_FIRST = DAYS[6:] + DAYS[:6]


def read_rule(rule: dict) -> tuple[Action, Trigger, list[str]] | None:
    dim = rule.get("s_dimmer") or {}
    if rule.get("sact") in (0, 1):
        action = Action(on=rule["sact"] == 1)
    elif rule.get("sact") == 3:
        on = bool(dim.get("on_off", 1))
        action = Action(on=on, brightness=_pct(dim.get("brightness")) if on else None)
    else:
        return None
    kind = SUN_OPT.get(rule.get("stime_opt", 0))
    if kind is None or abs(int(rule.get("soffset") or 0)) > 180:
        return None
    m = int(rule.get("smin", 0)) % 1440
    trigger = Trigger(time=f"{m // 60:02d}:{m % 60:02d}") if kind == "time" else Trigger(type=kind, offset_min=int(rule.get("soffset", 0)))
    chosen = {d for d, f in zip(SUNDAY_FIRST, rule.get("wday") or [1] * 7) if f}
    return action, trigger, [d for d in DAYS if d in chosen]


def write_rule(rule: dict, spec: ScheduleIn, sun_min: int) -> dict:
    """The stored rule with a new time, days and action. Stored rules omit the end-time fields, but the plug wants them."""
    new = {"etime_opt": -1, "emin": 0, **rule, "wday": [int(d in spec.days) for d in SUNDAY_FIRST]}
    t = spec.trigger
    new["stime_opt"] = {v: k for k, v in SUN_OPT.items()}[t.type]
    if t.type == "time":
        h, m = map(int, t.time.split(":"))
        new["smin"] = h * 60 + m
        new.pop("soffset", None)
    else:
        new["soffset"], new["smin"] = t.offset_min, (sun_min + t.offset_min) % 1440      # the plug works out the real time itself
    if "s_dimmer" in rule:
        if spec.action.on and spec.action.brightness:
            new["sact"], new["s_dimmer"] = 3, {"transition_period": 1000, **rule["s_dimmer"], "on_off": 1, "brightness": spec.action.brightness}
        else:
            new["sact"], new["s_dimmer"] = int(spec.action.on), {"transition_period": 1000}
    else:
        new["sact"] = int(spec.action.on)
    return new


class KasaRules(Source):
    brand, label, prefixes = "kasa_rules", "Kasa", ("kasarule",)
    REDISCOVER_S = 600

    def __init__(self, hub: Any) -> None:
        super().__init__(hub)
        self.devs: dict[str, Any] = {}
        self.missing = 0                                  # answered, but its rules can't be read
        self._at = float("-inf")
        self._lock = asyncio.Lock()

    @property
    def active(self) -> bool:
        return any(r.get("platform") == "tplink" for r in self.hub.ha.entities.values())

    async def _discover(self) -> dict:
        try:
            from kasa import Discover
        except ImportError as exc:
            raise HubError(501, "Reading Kasa schedules needs the python-kasa package: update the hub from Admin.") from exc
        return await Discover.discover(timeout=4)

    async def _read(self) -> None:
        if self.devs and time.monotonic() - self._at < self.REDISCOVER_S:
            todo = list(self.devs.values())
        else:
            todo, self.missing = list((await self._discover()).values()), 0
            old, self.devs, self._at = self.devs, {}, time.monotonic()
            for dev in old.values():
                if dev not in todo:
                    await dev.disconnect()

        async def one(dev: Any) -> None:
            try:
                await asyncio.wait_for(dev.update(), 6)
                if "schedule" not in dev.modules:
                    raise HubError(400, "no schedules over the network")
                self.devs[dev.mac.replace(":", "").replace("-", "").lower()] = dev
            except Exception as exc:  # noqa: BLE001 - one device must not hide the others
                self.missing += dev not in self.devs.values()
                log.info("Kasa schedules at a device: %s", type(exc).__name__)
                if dev not in self.devs.values():
                    await dev.disconnect()
        await asyncio.gather(*(one(d) for d in todo))

    @staticmethod
    def _rules(dev: Any) -> list[dict]:
        return (dev.modules["schedule"].data.get("get_rules") or {}).get("rule_list") or []

    def _hub_id(self, mac: str) -> str | None:
        ha = self.hub.ha
        for did, reg in ha.devices_reg.items():
            if any(len(c) > 1 and c[0] == "mac" and str(c[1]).replace(":", "").lower() == mac for c in reg.get("connections") or []):
                return next((i for i in self.hub.last_devices if i.startswith("ha:") and (ha.entities.get(i[3:]) or {}).get("device_id") == did), None)
        return None

    async def schedules(self) -> list[Schedule]:
        async with self._lock:
            await self._read()
            out = []
            for mac, dev in self.devs.items():
                hub_id = self._hub_id(mac)
                for rule in self._rules(dev):
                    got = read_rule(rule)
                    # The Kasa app calls every rule "name"; anything else was made by an earlier version of this hub.
                    mine = rule.get("name") not in (None, "", "name")
                    out.append(Schedule(id=f"kasarule:{mac}:{rule['id']}", brand="kasa", runs_on="Kasa device", origin="hub" if mine else "app",
                                        name=rule["name"] if mine else "Kasa schedule", device_ids=[hub_id] if hub_id else [],
                                        device_names=[dev.alias or "Kasa device"], enabled=bool(rule.get("enable", 1)),
                                        action=got and got[0], trigger=got and got[1], days=got[2] if got else [],
                                        summary=None if got else "In a format the hub can't read", edit=["action", "time", "days"] if got else [],
                                        where=None if got else "the Kasa app"))
            return out

    def _rule(self, schedule_id: str) -> tuple[Any, dict]:
        _, mac, rid = schedule_id.split(":", 2)
        dev = self.devs.get(mac)
        rule = next((r for r in self._rules(dev) if r.get("id") == rid), None) if dev else None
        if rule is None:
            raise HubError(404, "That schedule isn't on the device any more. Refresh the list.")
        return dev, rule

    async def _call(self, dev: Any, method: str, arg: dict) -> None:
        try:
            await dev.modules["schedule"].call(method, arg)
            await dev.update()
        except Exception as exc:  # noqa: BLE001
            raise HubError(502, f"{dev.alias} didn't take the change ({type(exc).__name__}).") from exc

    async def set_schedule_enabled(self, schedule_id: str, enabled: bool) -> None:
        async with self._lock:
            dev, rule = self._rule(schedule_id)
            await self._call(dev, "edit_rule", {"etime_opt": -1, "emin": 0, **rule, "enable": int(enabled)})

    async def delete_schedule(self, schedule_id: str) -> None:
        async with self._lock:
            dev, rule = self._rule(schedule_id)
            await self._call(dev, "delete_rule", {"id": rule["id"]})

    async def update_schedule(self, schedule_id: str, spec: ScheduleIn) -> None:
        async with self._lock:
            dev, rule = self._rule(schedule_id)
            sun = next((int(r["smin"]) - int(r.get("soffset") or 0) for d in self.devs.values() for r in self._rules(d)
                        if SUN_OPT.get(r.get("stime_opt")) == spec.trigger.type != "time"), 360 if spec.trigger.type == "sunrise" else 1080)
            await self._call(dev, "edit_rule", write_rule(rule, spec, sun))
            got = read_rule(self._rule(schedule_id)[1])
            if got is None or got[1] != spec.trigger or set(got[2]) != set(spec.days) or got[0].on != spec.action.on:
                raise HubError(502, f"{dev.alias} didn't keep the change. Check it in the Kasa app.")

    async def close(self) -> None:
        for dev in self.devs.values():
            await dev.disconnect()


# ---- sprinklers, pool pump and thermostat: shown here, changed on their own pages ----
def _after(start: str | None, minutes: float) -> str | None:
    if not start or not minutes:
        return None
    end = int(start[:2]) * 60 + int(start[3:5]) + round(minutes)
    return f"{end // 60 % 24:02d}:{end % 60:02d}"


class Watering(Source):
    """Programs kept on the Rain Bird controller, and the hub's own smart programs."""
    brand, label, prefixes = "watering", "Sprinklers", ("water",)

    @property
    def active(self) -> bool:
        return self.hub.rainbird.active

    async def schedules(self) -> list[Schedule]:
        dev = next((d for d in self.hub.last_devices.values() if d.id.startswith("rainbird:")), None)
        ids, out = [dev.id] if dev else [], []
        for p in self.hub.irrigation.programs():
            zones = [z for z in p["zones"] if z["minutes"]]
            out.append(Schedule(id=f"water:hub-{p['id']}", brand="rainbird", runs_on="Hub (this Mac)", origin="hub", name=p["name"], device_ids=ids,
                                trigger=Trigger(time=min(p["starts"])) if p["starts"] else None, days=p["days"], enabled=bool(p["enabled"]),
                                summary=f"{p['name']}: {len(zones)} zones, {sum(z['minutes'] for z in zones)} min",
                                also=sorted(p["starts"])[1:], until=_after(min(p["starts"], default=None), sum(z["minutes"] for z in zones)),
                                detail=(["Adjusts for the weather"] if p["smart"] else []) + (["Also starts at " + ", ".join(map(_clock, sorted(p["starts"])[1:]))] if len(p["starts"]) > 1 else []),
                                can_delete=False, open="sprinklers"))
        common = dict(brand="rainbird", runs_on="Rain Bird controller", origin="app", device_ids=ids, can_toggle=False, can_delete=False)
        for zone in (dev.zones if dev else None) or []:
            z = zone.get("schedule")
            if z and z["minutes"] and z["starts"]:
                label = zone.get("label") or f"Zone {zone['id']}"
                out.append(Schedule(**common, id=f"water:zone-{zone['id']}", name=label, trigger=Trigger(time=min(z["starts"])),
                                    days=z["days"] or (list(DAYS) if z["frequency"] == "CUSTOM" else []), summary=f"{label}, {z['minutes']} min", open="sprinklers",
                                    also=sorted(z["starts"])[1:], until=_after(min(z["starts"]), z["minutes"]),
                                    detail=["Also starts at " + ", ".join(map(_clock, sorted(z["starts"])[1:]))] if len(z["starts"]) > 1 else []))
        if not any(s.id.startswith("water:zone") for s in out):
            for i, d in enumerate(dev.details or [] if dev else []):
                if str(d.get("label", "")).startswith("Program"):
                    out.append(Schedule(**common, id=f"water:program-{i}", name=d["label"], **self._program(d["value"]), summary=d["label"], detail=[d["value"]],
                                        where="the Rain Bird app"))
        return out

    @staticmethod
    def _program(value: str) -> dict:
        """The time and days from the controller's one-line description ("5:00 AM, 6:30 PM · Mon Wed Fri · 45 min")."""
        starts = sorted(f"{int(h) % 12 + 12 * (p == 'P'):02d}:{m}" for h, m, p in re.findall(r"(\d+):(\d\d) ([AP])M", value.split(" · ")[0]))
        length = re.search(r"· (\d+) min", value)
        days = [d for d in DAYS if re.search(rf"\b{d}\b", value.split(" · ")[1], re.I)] if value.count(" · ") > 1 else []
        return {"trigger": Trigger(time=starts[0]) if starts else None, "days": days, "also": starts[1:],
                "until": _after(starts[0], int(length[1])) if starts and length else None}

    async def set_schedule_enabled(self, schedule_id: str, enabled: bool) -> None:
        p = next((p for p in self.hub.irrigation.programs() if schedule_id == f"water:hub-{p['id']}"), None)
        if p is None:
            raise HubError(400, "Change this one on the controller or in the Rain Bird app.")
        self.hub.irrigation.save({**p, "enabled": enabled}, p["id"])


class PoolPump(Source):
    brand, label, prefixes = "pool_pump", "Pool pump", ("pumpprog",)

    @property
    def active(self) -> bool:
        return self.hub.pentair.active

    async def schedules(self) -> list[Schedule]:
        out = []
        for pump in self.hub.pentair.readings():
            for p in pump["programs"]:
                target = f"{p['target']:g} {'gpm' if p['target_kind'] == 'gpm' else '% speed'}"
                timed = p["type"] == "schedule"
                out.append(Schedule(id=f"pumpprog:{pump['id']}:{p['number']}", brand="pentair", runs_on="Pool pump", origin="app", name=p["name"], device_ids=[pump["id"]],
                                    device_names=[pump["name"]], trigger=Trigger(time=f"{p['start_min'] // 60 % 24:02d}:{p['start_min'] % 60:02d}") if timed else None,
                                    days=list(DAYS) if timed else [], enabled=p["enabled"], can_toggle=False, can_delete=False, open="pool",
                                    until=f"{p['end_min'] // 60 % 24:02d}:{p['end_min'] % 60:02d}" if timed else None,
                                    summary=f"{p['name']} at {target}" + (f" until {_clock(f'{p['end_min'] // 60 % 24}:{p['end_min'] % 60:02d}')}" if timed else f" ({p['type']})")))
        return out


class LennoxWeek(Source):
    """The program the thermostat is following. Its days are only named when they are all the same."""
    brand, label, prefixes = "lennox_week", "Lennox", ("lennoxweek",)

    @property
    def active(self) -> bool:
        return self.hub.lennox.active and self.hub.lennox._api is not None

    async def schedules(self) -> list[Schedule]:
        out = []
        for system, zone in self.hub.lennox._zones(self.hub.lennox._api):
            sid = getattr(zone, "scheduleId", None)
            if sid is None or sid >= 16:                 # held by hand, away or an override: no program is running
                continue
            sched = system.getSchedule(sid)
            week: dict[int, list] = {}
            for p in getattr(sched, "_periods", None) or []:      # the library has no public list of them
                if p.enabled and p.startTime is not None:
                    week.setdefault(int(p.startTime) // 86400, []).append((int(p.startTime) % 86400 // 60, p.hsp, p.csp))
            if not week:
                continue
            same = len(week) == 7 and len({tuple(sorted(v)) for v in week.values()}) == 1
            common = dict(brand="lennox", runs_on="Thermostat", origin="app", name=f"{sched.name} program", device_ids=[self.hub.lennox._hub_id(system, zone)],
                          can_toggle=False, can_delete=False, where="the thermostat or the Lennox iComfort app")
            if not same:
                out.append(Schedule(**common, id=f"lennoxweek:{zone.id}", summary=f"{sched.name} program", detail=["Its times differ from day to day"]))
                continue
            for i, (m, heat, cool) in enumerate(sorted(week[0])):
                temps = " / ".join(f"{w} to {t:g}°" for w, t in (("heat", heat), ("cool", cool)) if t is not None)
                out.append(Schedule(**common, id=f"lennoxweek:{zone.id}-{i}", trigger=Trigger(time=f"{m // 60:02d}:{m % 60:02d}"), days=list(DAYS), summary=temps.capitalize()))
        return out


SOURCES = (HaAutomations, SonosAlarms, HueApp, KasaRules, Watering, PoolPump, LennoxWeek)
# Brands whose schedules nothing outside their own app can read.
OWN_APP_ONLY = {"govee": "Govee", "nest": "Nest", "dyson": "Dyson", "thinq": "LG ThinQ", "tuya": "Smart Life", "leviton": "Leviton"}
