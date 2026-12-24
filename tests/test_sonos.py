"""Sonos alarm recurrence <-> hub days."""

from hub.adapters.sonos_adapter import days_to_recurrence, recurrence_to_days


def test_days_to_recurrence_uses_sunday_zero():
    assert days_to_recurrence(["mon", "tue", "wed", "thu", "fri"]) == "ON_12345"
    assert days_to_recurrence(["sun", "sat"]) == "ON_06"


def test_recurrence_keywords_and_digits():
    assert recurrence_to_days("DAILY") == ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    assert recurrence_to_days("WEEKENDS") == ["sat", "sun"]
    assert recurrence_to_days("ONCE") == []
    assert recurrence_to_days("ON_135") == ["mon", "wed", "fri"]


def test_round_trip():
    days = ["tue", "thu", "sun"]
    assert recurrence_to_days(days_to_recurrence(days)) == days


# Alarms and favorites on the speakers (soco is replaced by fakes)
import asyncio
import datetime as dt
from types import SimpleNamespace

import pytest

from hub.adapters import sonos_adapter
from hub.adapters.sonos_adapter import SonosAdapter
from hub.models import Action, HubError, ScheduleIn, StateIn, Trigger


class FakeSecrets(dict):
    def set(self, key, value):
        self[key] = value


class FakeAlarm:
    saved: dict = {}
    next_id = 1

    def __init__(self, zone, start_time, duration, recurrence, enabled, volume):
        self.zone, self.start_time, self.recurrence, self.enabled, self.volume = zone, start_time, recurrence, enabled, volume
        self.alarm_id = None

    def save(self):
        if self.alarm_id is None:
            self.alarm_id, FakeAlarm.next_id = FakeAlarm.next_id, FakeAlarm.next_id + 1
        FakeAlarm.saved[str(self.alarm_id)] = self

    def remove(self):
        FakeAlarm.saved.pop(str(self.alarm_id))
        self.alarm_id = None


class Fav:
    def __init__(self, title):
        self.title, self.resource, self.resource_meta_data = title, SimpleNamespace(uri=f"x-sonos:{title}"), "<meta/>"


class Player:
    def __init__(self, uid):
        self.uid, self.group, self.played = uid, None, []
        self.music_library = SimpleNamespace(get_sonos_favorites=lambda: [Fav("Jazz"), Fav("News")])

    def play_uri(self, uri, meta, title):
        self.played.append(title)


@pytest.fixture
def sonos(monkeypatch):
    FakeAlarm.saved, FakeAlarm.next_id = {}, 1
    monkeypatch.setattr(sonos_adapter.soco_alarms, "Alarm", FakeAlarm)
    monkeypatch.setattr(sonos_adapter.soco_alarms, "get_alarms", lambda zone: set(FakeAlarm.saved.values()))
    secrets = FakeSecrets()
    adapter = SonosAdapter(secrets)
    adapter._players = {"sonos:rincon_a": Player("RINCON_A"), "sonos:rincon_b": Player("RINCON_B")}
    return adapter, secrets


def spec(**kw):
    base = dict(name="Wake up", device_ids=["sonos:rincon_a"], action=Action(on=True, volume=30),
                trigger=Trigger(type="time", time="06:45"), days=["mon", "fri"], enabled=True)
    return ScheduleIn(**{**base, **kw})


def test_alarm_created_listed_toggled_and_deleted_on_the_speaker(sonos):
    adapter, secrets = sonos
    [made] = asyncio.run(adapter.create_schedule(spec(), ["sonos:rincon_a"]))
    assert made.id == "sonosalarm:1" and made.runs_on == "Sonos speaker" and made.origin == "hub"
    assert FakeAlarm.saved["1"].recurrence == "ON_15" and FakeAlarm.saved["1"].start_time == dt.time(6, 45)
    assert secrets["sonos_alarms"] == {"1": "Wake up"}
    # An alarm made in the Sonos app shows up too, unnamed.
    FakeAlarm(adapter._players["sonos:rincon_b"], dt.time(7, 0), None, "WEEKDAYS", True, 15).save()
    listed = {s.id: s for s in asyncio.run(adapter.schedules())}
    assert listed["sonosalarm:2"].origin == "app" and listed["sonosalarm:2"].days == ["mon", "tue", "wed", "thu", "fri"]
    assert listed["sonosalarm:1"].action.volume == 30 and listed["sonosalarm:1"].trigger.time == "06:45"
    asyncio.run(adapter.set_schedule_enabled("sonosalarm:1", False))
    assert FakeAlarm.saved["1"].enabled is False
    asyncio.run(adapter.delete_schedule("sonosalarm:1"))
    assert "1" not in FakeAlarm.saved and secrets["sonos_alarms"] == {}
    with pytest.raises(HubError):
        asyncio.run(adapter.delete_schedule("sonosalarm:1"))


def test_only_start_at_a_set_time_is_an_alarm(sonos):
    adapter, _ = sonos
    assert adapter.native_schedule(spec())
    assert not adapter.native_schedule(spec(action=Action(on=False)))
    assert not adapter.native_schedule(spec(trigger=Trigger(type="sunset", offset_min=0)))
    with pytest.raises(HubError):
        asyncio.run(adapter.create_schedule(spec(action=Action(on=False)), ["sonos:rincon_a"]))


def test_favorites_listed_and_played_on_the_group_coordinator(sonos):
    adapter, _ = sonos
    member, coordinator = adapter._players["sonos:rincon_a"], adapter._players["sonos:rincon_b"]
    member.group = SimpleNamespace(coordinator=coordinator)
    assert asyncio.run(adapter.favorites("sonos:rincon_a")) == ["Jazz", "News"]
    asyncio.run(adapter.set_state("sonos:rincon_a", StateIn(favorite="Jazz")))
    assert coordinator.played == ["Jazz"] and member.played == []
    with pytest.raises(HubError):
        asyncio.run(adapter.set_state("sonos:rincon_a", StateIn(favorite="Nope")))



def test_hub_routes_speaker_schedules_and_all_on_skips_speakers(tmp_path, monkeypatch):
    """Turn-on-at-a-time goes to the speaker as an alarm; turn-off runs in the hub. "All on" leaves speakers alone."""
    monkeypatch.setenv("SMARTHOME_HOME", str(tmp_path))
    from fastapi.testclient import TestClient
    from hub import app as appmod
    from hub.models import Device
    hub = appmod.Hub()
    hub._by_prefix = {p: a for a in hub.adapters for p in a.prefixes}     # set at startup
    speaker = Device(id="sonos:rincon_a", brand="sonos", name="Kitchen", kind="speaker",
                     capabilities=["onoff", "volume", "favorites", "schedule"])
    plug = Device(id="kasa:plug1", brand="kasa", name="Lamp", kind="plug", capabilities=["onoff"])
    hub.last_devices = {d.id: d for d in (speaker, plug)}
    calls = []

    def recorder(name):
        async def create(spec, ids):
            calls.append((name, ids))
            return []
        return create
    monkeypatch.setattr(hub.sonos, "create_schedule", recorder("sonos"))
    monkeypatch.setattr(hub.scheduler, "create_schedule", recorder("hub"))
    asyncio.run(hub.create_schedules(spec()))
    asyncio.run(hub.create_schedules(spec(action=Action(on=False))))
    assert calls == [("sonos", ["sonos:rincon_a"]), ("hub", ["sonos:rincon_a"])]

    room = hub.store.add_room("Kitchen")
    for d in ("sonos:rincon_a", "kasa:plug1"):
        hub.store.set_device_room(d, room["id"])
    switched = []

    async def set_state(device_id, state):
        switched.append((device_id, state.on))
    monkeypatch.setattr(hub, "set_state", set_state)
    appmod.app.state.hub = hub
    client = TestClient(appmod.app)
    auth = {"Authorization": f"Bearer {hub.secrets.access_token()}"}
    assert client.post(f"/api/rooms/{room['id']}/state", json={"on": True}, headers=auth).status_code == 200
    assert switched == [("kasa:plug1", True)]
    switched.clear()
    client.post(f"/api/rooms/{room['id']}/state", json={"on": False}, headers=auth)
    assert sorted(switched) == [("kasa:plug1", False), ("sonos:rincon_a", False)]     # "All off" pauses the music too
