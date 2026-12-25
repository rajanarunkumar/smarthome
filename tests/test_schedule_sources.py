"""Schedules read from the places that keep them, with stand-ins that use each one's own format."""
import asyncio
import json
from datetime import date, datetime
from types import SimpleNamespace as N
from zoneinfo import ZoneInfo

import httpx
import pytest

from hub import schedule_sources as src
from hub.adapters.ha_adapter import HomeAssistant
from hub.config import Secrets
from hub.models import DAYS, Action, Device, HubError, ScheduleEdit, ScheduleIn, Trigger
from hub.scheduler import HubScheduler
from hub.store import Store
from hub.sun import sun_time

HOME = {"latitude": 33.2, "longitude": -96.64}


def spec(cls=ScheduleEdit, **k):
    return cls(**{"action": Action(on=True), "trigger": Trigger(time="08:15"), "days": DAYS, **k})


@pytest.fixture
def hub(tmp_path):
    secrets = Secrets(tmp_path / "s.json")
    secrets.set("home_assistant", {"url": "http://ha", "token": "t"})
    ha = HomeAssistant(secrets)
    ha.connected = True
    ha.sent = []

    async def service(domain, verb, eid, data=None):
        ha.sent.append((domain, verb, eid, data))
    ha.call_service = service
    devs = {f"ha:{i}": Device(id=f"ha:{i}", brand=b, name=i, kind=k) for i, b, k in (
        ("cover.den", "tuya", "blind"), ("cover.bed", "tuya", "blind"), ("light.porch", "hue", "light"), ("switch.fan", "kasa", "plug"))}
    return N(secrets=secrets, ha=ha, last_devices=devs)


def test_sunrise_and_sunset_match_the_almanac():
    z = ZoneInfo("America/Chicago")
    for day, rise, sett in ((date(2026, 12, 25), "07:27", "17:25"), (date(2026, 6, 21), "06:17", "20:38")):
        for kind, want in (("sunrise", rise), ("sunset", sett)):
            got = sun_time(kind, day, HOME["latitude"], HOME["longitude"]).astimezone(z)
            assert abs((got.replace(tzinfo=None) - datetime.fromisoformat(f"{day}T{want}")).total_seconds()) <= 120
    assert sun_time("sunset", date(2026, 6, 21), 80, 0) is None


def test_the_hub_moves_blinds_at_sunset_and_a_schedule_can_be_changed(tmp_path):
    ran, place = [], [HOME]

    async def apply(i, st):
        ran.append((i, st.model_dump(exclude_none=True)))
    h = HubScheduler(Store(tmp_path / "hub.db").db, apply, lambda: place[0])

    async def go():
        s = (await h.create_schedule(spec(ScheduleIn, name="Dusk", device_ids=["ha:cover.den"], action=Action(on=True, position=30),
                                          trigger=Trigger(type="sunset", offset_min=-15)), ["ha:cover.den"]))[0]
        assert s.trigger == Trigger(type="sunset", offset_min=-15) and "time" in s.edit
        at = datetime.strptime(h._at("sunset-15", datetime(2026, 12, 25)), "%H:%M").replace(year=2026, month=12, day=25)
        assert await h.run_due(at.replace(minute=(at.minute + 1) % 60)) == [] and len(await h.run_due(at)) == 1 and await h.run_due(at) == []
        assert ran == [("ha:cover.den", {"on": True, "position": 30})]
        await h.update_schedule(s.id, spec(name="Up", device_ids=["ha:cover.bed"], days=["sat"]))
        new = (await h.schedules())[0]
        assert (new.id, new.name, new.trigger.time, new.days, new.device_ids) == (s.id, "Up", "08:15", ["sat"], ["ha:cover.bed"])
        with pytest.raises(HubError):
            await h.update_schedule("hubsched:1", spec(device_ids=["ha:cover.bed"]))
        place[0] = None
        with pytest.raises(HubError, match="city"):
            await h.create_schedule(spec(ScheduleIn, device_ids=["ha:cover.den"], trigger=Trigger(type="sunrise")), ["ha:cover.den"])
    asyncio.run(go())


AUTOMATIONS = {
    "automation.blinds": {"alias": "Blinds up", "triggers": [{"trigger": "sun", "event": "sunrise", "offset": "00:30:00"}], "mode": "single",
                          "conditions": [{"condition": "time", "weekday": ["mon", "tue"]}],
                          "actions": [{"action": "cover.open_cover", "target": {"entity_id": ["cover.den", "cover.bed"]}}]},
    "automation.old_style": {"alias": "Porch", "trigger": {"platform": "time", "at": "18:30:00"},
                             "action": [{"service": "light.turn_on", "entity_id": "light.porch", "data": {"brightness_pct": 40}}]},
    "automation.motion": {"alias": "Motion", "triggers": [{"trigger": "state", "entity_id": "binary_sensor.x"}], "actions": []},
    "automation.lock_up": {"alias": "Lock", "triggers": [{"trigger": "time", "at": ["22:00:00", "23:00:00"]}], "conditions": [{"condition": "state"}],
                           "actions": [{"action": "lock.lock", "target": {"entity_id": "lock.door"}}]},
}


@pytest.fixture
def automations(hub):
    saved = json.loads(json.dumps(AUTOMATIONS))
    for i, eid in enumerate(saved):
        hub.ha.states[eid] = {"state": "on", "attributes": {"id": f"id{i}", "friendly_name": saved[eid]["alias"]}}

    async def call(msg, timeout=20):
        return {"config": saved[msg["entity_id"]]}

    async def rest(method, path, body=None):
        eid = list(saved)[int(path.rsplit("id", 1)[1])]
        if method == "POST":
            saved[eid] = body
        return saved[eid]
    hub.ha._call, hub.ha.rest = call, rest
    return hub, saved, src.HaAutomations(hub)


def test_home_assistant_automations_on_the_clock_are_listed(automations):
    _, _, a = automations
    got = {s.id.split(".")[1]: s for s in asyncio.run(a.schedules())}
    assert set(got) == {"blinds", "old_style", "lock_up"}                      # motion isn't a schedule
    b, o, lock = got["blinds"], got["old_style"], got["lock_up"]
    assert b.trigger == Trigger(type="sunrise", offset_min=30) and b.days == ["mon", "tue"] and b.device_ids == ["ha:cover.den", "ha:cover.bed"] and b.action.on
    assert o.trigger.time == "18:30" and o.days == DAYS and o.action == Action(on=True, brightness=40) and o.edit == ["time", "days"]
    assert lock.action is None and not lock.edit and "11:00 PM" in lock.detail[0] and "other conditions" in lock.detail[1]


def test_changing_an_automation_touches_only_its_time_and_days(automations):
    hub, saved, a = automations

    async def go():
        await a.update_schedule("haauto:automation.blinds", spec(days=["sat", "sun"]))
        await a.update_schedule("haauto:automation.old_style", spec(trigger=Trigger(type="sunset", offset_min=-45), days=DAYS[:5]))
        await a.set_schedule_enabled("haauto:automation.motion", False)
        with pytest.raises(HubError):
            await a.update_schedule("haauto:automation.motion", spec())
    asyncio.run(go())
    b, o = saved["automation.blinds"], saved["automation.old_style"]
    assert b == {**AUTOMATIONS["automation.blinds"], "triggers": [{"trigger": "time", "at": "08:15:00"}], "conditions": [{"condition": "time", "weekday": ["sat", "sun"]}]}
    assert o["trigger"] == [{"platform": "sun", "event": "sunset", "offset": "-00:45:00"}] and o["condition"] == [{"condition": "time", "weekday": DAYS[:5]}]
    assert o["action"] == AUTOMATIONS["automation.old_style"]["action"] and hub.ha.sent == [("automation", "turn_off", "automation.motion", None)]


def test_sonos_alarms(hub):
    hub.ha.states["switch.sonos_alarm_3"] = {"state": "off", "attributes": {"alarm_id": "3", "time": "06:45:00", "volume": 0.2, "recurrence": "ON_016"}}
    hub.ha.entities["switch.sonos_alarm_3"] = {"platform": "sonos", "device_id": "d"}
    s = asyncio.run(src.SonosAlarms(hub).schedules())[0]
    assert (s.trigger.time, s.action.volume, s.days, s.enabled) == ("06:45", 20, ["mon", "sat", "sun"], False)


def test_hue_automations_and_old_bridge_schedules(hub):
    hub.secrets.set("hue", {"host": "bridge", "app_key": "K"})
    puts = []
    behaviors = [
        {"id": "b1", "enabled": True, "metadata": {"name": "Evening"}, "configuration": {"what": [{"group": {"rid": "r1", "rtype": "room"}, "recall": {"rid": "s1", "rtype": "scene"}}],
         "when": {"recurrence_days": ["sunday", "monday"], "time_point": {"type": "sunset", "offset": {"minutes": -20}}}}},
        {"id": "b2", "enabled": True, "metadata": {"name": "Dimmer"}, "configuration": {"buttons": {}}}]
    answers = {"behavior_instance": behaviors, "room": [{"id": "r1", "metadata": {"name": "Den"}}], "zone": [], "scene": [{"id": "s1", "metadata": {"name": "Relax"}}]}

    def bridge(req):
        if req.method == "PUT":
            puts.append((req.url.path, json.loads(req.content)))
            return httpx.Response(200, json={"errors": [], "data": []} if "clip" in req.url.path else [{"success": {}}])
        if req.url.path == "/api/K/schedules":
            return httpx.Response(200, json={"4": {"name": "Porch", "description": "smarthome-hub", "localtime": "W124/T21:30:00", "status": "enabled",
                                                   "command": {"address": "/api/K/lights/7/state", "body": {"on": True, "bri": 127}}}})
        if req.url.path == "/api/K/lights":
            return httpx.Response(200, json={"7": {"name": "Porch light"}})
        return httpx.Response(200, json={"errors": [], "data": answers[req.url.path.rsplit("/", 1)[1]]})
    h = src.HueApp(hub)
    h.transport = httpx.MockTransport(bridge)

    async def go():
        a, b = await h.schedules()
        await h.set_schedule_enabled(a.id, False)
        await h.set_schedule_enabled(b.id, False)
        return a, b
    a, b = asyncio.run(go())
    assert (a.trigger, a.days, a.device_names, a.summary) == (Trigger(type="sunset", offset_min=-20), ["mon", "sun"], ["Den"], "Evening (Relax)")
    assert (b.trigger.time, b.days, b.device_names, b.action.brightness, b.origin) == ("21:30", DAYS[:5], ["Porch light"], 50, "hub")
    assert puts == [("/clip/v2/resource/behavior_instance/b1", {"enabled": False}), ("/api/K/schedules/4", {"status": "disabled"})]


class Plug:
    """Keeps rules like a Kasa plug; add/edit need the end-time fields."""
    mac, alias = "AA:BB:CC:00:11:22", "Fan"

    def __init__(self, rules, ignore=False):
        self.rules, self.ignore = rules, ignore
        self.modules = {"schedule": N(data={"get_rules": {"rule_list": self.rules}}, call=self.call)}

    async def update(self): ...
    async def disconnect(self): ...

    async def call(self, method, arg):
        if method == "delete_rule":
            self.rules[:] = [r for r in self.rules if r["id"] != arg["id"]]
        else:
            assert {"etime_opt", "emin"} <= set(arg)
            if not self.ignore:
                self.rules[:] = [arg if r["id"] == arg["id"] else r for r in self.rules]


RULE = {"id": "R1", "name": "name", "enable": 1, "wday": [0, 1, 1, 1, 1, 1, 0], "stime_opt": 0, "smin": 1110, "sact": 1, "eact": -1, "repeat": 1}


def test_kasa_rules_are_read_and_changed_on_the_plug(hub):
    hub.ha.entities["switch.fan"] = {"platform": "tplink", "device_id": "d1"}
    hub.ha.devices_reg["d1"] = {"connections": [["mac", "aa:bb:cc:00:11:22"]]}
    k, plug = src.KasaRules(hub), Plug([dict(RULE)])

    class NoRules(Plug):
        async def update(self):
            raise RuntimeError("needs a login")

    async def found():
        return {"a": plug, "b": NoRules([])}
    k._discover = found

    async def go():
        s = (await k.schedules())[0]
        assert (s.trigger.time, s.days, s.device_ids, s.action.on, k.missing) == ("18:30", DAYS[:5], ["ha:switch.fan"], True, 1)
        await k.update_schedule(s.id, spec(action=Action(on=False), trigger=Trigger(type="sunset", offset_min=10), days=["sun"]))
        s = (await k.schedules())[0]
        assert (s.trigger, s.days, s.action.on) == (Trigger(type="sunset", offset_min=10), ["sun"], False)
        await k.set_schedule_enabled(s.id, False)
        assert not (await k.schedules())[0].enabled
        plug.ignore = True
        with pytest.raises(HubError, match="didn't keep"):
            await k.update_schedule(s.id, spec())
        await k.delete_schedule(s.id)
        assert await k.schedules() == []
    asyncio.run(go())


def test_sprinklers_pool_and_thermostat(hub):
    hub.last_devices["rainbird:c"] = Device(id="rainbird:c", brand="rainbird", name="Sprinklers", kind="sprinkler", details=[
        {"label": "Program A", "value": "5:00 AM, 6:30 PM · Mon Wed Fri · 45 min"}])
    hub.rainbird = N(active=True)
    hub.irrigation = N(programs=lambda: [{"id": 7, "name": "Lawn", "starts": ["05:30"], "days": ["tue"], "zones": [{"zone": 1, "minutes": 10}], "enabled": 0, "smart": 1}])
    mine, theirs = asyncio.run(src.Watering(hub).schedules())
    assert (mine.trigger.time, mine.enabled, theirs.trigger.time, theirs.days) == ("05:30", False, "05:00", ["mon", "wed", "fri"])
    assert (mine.until, theirs.also, theirs.until) == ("05:40", ["18:30"], "05:45")
    hub.pentair = N(active=True, readings=lambda: [{"id": "pentair:1", "name": "Pump", "programs": [
        {"number": 1, "name": "Skim", "type": "schedule", "enabled": True, "target": 40.0, "target_kind": "gpm", "start_min": 1320, "end_min": 60}]}])
    p = asyncio.run(src.PoolPump(hub).schedules())[0]
    assert (p.trigger.time, p.summary, p.open) == ("22:00", "Skim at 40 gpm until 1:00 AM", "pool") and p.until == "01:00"
    period = lambda sec, h, c: N(enabled=True, startTime=sec, hsp=h, csp=c)  # noqa: E731
    from lennoxs30api.lennox_schedule import lennox_schedule      # the library's own class: its field names, not ours
    week = lennox_schedule(2)
    week.name = "Winter"
    for i, (d, (m, h)) in enumerate((d, x) for d in range(7) for x in ((360, 70), (1320, 65))):
        vars(week.getOrCreatePeriod(i)).update(vars(period(d * 86400 + m * 60, h, 78)))
    system, zone = N(getSchedule=lambda i: week), N(id=0, scheduleId=2)
    hub.lennox = N(active=True, _api=1, _zones=lambda api: [(system, zone)], _hub_id=lambda s, z: "lennox:1:0")
    got = asyncio.run(src.LennoxWeek(hub).schedules())
    assert [(s.trigger.time, s.summary) for s in got] == [("06:00", "Heat to 70° / cool to 78°"), ("22:00", "Heat to 65° / cool to 78°")]
    week._periods.pop()
    assert "differ" in asyncio.run(src.LennoxWeek(hub).schedules())[0].detail[0]
    zone.scheduleId = 16
    assert asyncio.run(src.LennoxWeek(hub).schedules()) == []
