"""Sonos speakers over their local UPnP API (soco). No Sonos account needed.

Play/pause/next/previous go to the speaker's group coordinator, so grouped
speakers act together, as in the Sonos app. Volume and mute are per speaker.
Sonos favorites can be played. "Start playing at a set time" schedules are
Sonos alarms, stored and run on the speakers (the Mac needn't be awake);
other speaker schedules run in the hub.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time

import soco
from soco import alarms as soco_alarms
from soco.exceptions import SoCoUPnPException

from ..config import Secrets
from ..models import DAYS, Action, Device, HubError, Schedule, ScheduleIn, StateIn, Trigger
from .base import Adapter

log = logging.getLogger(__name__)
REDISCOVER_SECONDS = 300
DEFAULT_ALARM_VOLUME = 20
ALARM_DURATION = dt.time(1, 0)       # plays for an hour, as the Sonos app's default
# Sonos recurrence digits run Sunday=0 .. Saturday=6.
_SONOS_DIGIT = {"sun": "0", "mon": "1", "tue": "2", "wed": "3", "thu": "4", "fri": "5", "sat": "6"}
_KEYWORDS = {"DAILY": "ON_0123456", "WEEKDAYS": "ON_12345", "WEEKENDS": "ON_06", "ONCE": "ON_"}


def days_to_recurrence(days: list[str]) -> str:
    return "ON_" + "".join(sorted(_SONOS_DIGIT[d] for d in set(days)))


def recurrence_to_days(recurrence: str) -> list[str]:
    rec = _KEYWORDS.get(recurrence, recurrence)
    digits = set(rec[3:]) if rec.startswith("ON_") else set()
    return [d for d in DAYS if _SONOS_DIGIT[d] in digits]


def snapshot(player) -> dict:
    """Read one speaker's state (blocking: run in a thread)."""
    coordinator = player.group.coordinator if player.group else player
    transport = coordinator.get_current_transport_info().get("current_transport_state")
    if player.is_playing_tv:
        media = "TV"
    else:
        track = coordinator.get_current_track_info()
        media = " – ".join(x for x in (track.get("title"), track.get("artist")) if x) or None
    return {
        "name": player.player_name,
        "model": player.get_speaker_info().get("model_name"),
        "volume": player.volume,
        "muted": player.mute,
        "playing": transport == "PLAYING",
        "media": media,
    }


class SonosAdapter(Adapter):
    brand = "sonos"
    label = "Sonos"
    prefixes = ("sonos", "sonosalarm")

    def __init__(self, secrets: Secrets | None = None) -> None:
        self._secrets = secrets
        self._players: dict[str, object] = {}
        self._names: dict[str, str] = {}
        self._last_discovery = 0.0
        self._discovering = asyncio.Lock()

    async def start(self) -> None:
        asyncio.create_task(self.discover())

    async def discover(self) -> None:
        async with self._discovering:
            found = await asyncio.to_thread(soco.discover, timeout=4) or set()
            for p in found:
                self._players["sonos:" + p.uid.lower()] = p
            self._last_discovery = time.monotonic()

    def _get(self, device_id: str):
        player = self._players.get(device_id)
        if player is None:
            raise HubError(404, f"Unknown Sonos speaker {device_id}")
        return player

    async def _device(self, device_id: str, player) -> Device:
        try:
            s = await asyncio.to_thread(snapshot, player)
        except Exception as exc:  # noqa: BLE001 - one bad speaker must not stop the rest
            log.warning("Sonos %s did not answer: %s", device_id, exc)
            return Device(id=device_id, brand=self.brand, kind="speaker", online=False,
                          name=self._names.get(device_id, "Sonos speaker"))
        self._names[device_id] = s["name"]
        return Device(
            id=device_id, brand=self.brand, name=s["name"], model=s["model"], kind="speaker",
            on=s["playing"], playing=s["playing"], volume=s["volume"], muted=s["muted"], media=s["media"],
            capabilities=["onoff", "playback", "volume", "mute", "favorites", "schedule"],
        )

    async def devices(self) -> list[Device]:
        if not self._players or time.monotonic() - self._last_discovery > REDISCOVER_SECONDS:
            await self.discover()
        return list(await asyncio.gather(*(self._device(d, p) for d, p in self._players.items())))

    def names(self) -> dict[str, str]:
        return dict(self._names)

    async def set_state(self, device_id: str, state: StateIn) -> None:
        player = self._get(device_id)

        def apply() -> None:
            coordinator = player.group.coordinator if player.group else player
            # For a speaker, the power switch means play / pause.
            playback = state.playback or ({True: "play", False: "pause"}.get(state.on))
            if state.volume is not None:
                player.volume = state.volume
            if state.muted is not None:
                player.mute = state.muted
            if state.favorite:
                fav = next((f for f in player.music_library.get_sonos_favorites() if f.title == state.favorite), None)
                if fav is None:
                    raise HubError(404, f"No Sonos favorite called {state.favorite}")
                coordinator.play_uri(fav.resource.uri, fav.resource_meta_data, title=fav.title)
            elif playback:
                getattr(coordinator, playback)()

        try:
            await asyncio.to_thread(apply)
        except SoCoUPnPException as exc:
            # e.g. "next" on a radio station, or "play" with nothing queued
            raise HubError(409, f"Sonos said no: {exc.error_description or exc}") from exc

    async def rename(self, device_id: str, name: str) -> None:
        player = self._get(device_id)
        await asyncio.to_thread(setattr, player, "player_name", name)
        self._names[device_id] = name

    async def favorites(self, device_id: str) -> list[str]:
        player = self._get(device_id)
        favs = await asyncio.to_thread(player.music_library.get_sonos_favorites)
        return [f.title for f in favs]

    # Schedules: Sonos alarms, stored and run on the speakers
    def native_schedule(self, spec: ScheduleIn) -> bool:
        """Alarms can only start playing, at a set time; anything else runs in the hub."""
        return spec.action.on and spec.trigger.type == "time"

    def _hub_alarms(self) -> dict[str, str]:
        """Alarm IDs this hub created, with the names given here (Sonos alarms have no name)."""
        return (self._secrets.get("sonos_alarms") if self._secrets is not None else None) or {}

    def _remember(self, alarms: dict[str, str]) -> None:
        if self._secrets is not None:
            self._secrets.set("sonos_alarms", alarms)

    def _to_schedule(self, alarm) -> Schedule:
        hub_name = self._hub_alarms().get(str(alarm.alarm_id))
        return Schedule(
            id=f"sonosalarm:{alarm.alarm_id}", brand=self.brand, runs_on="Sonos speaker",
            origin="hub" if hub_name else "app", name=hub_name or "Sonos alarm",
            device_ids=["sonos:" + alarm.zone.uid.lower()],
            action=Action(on=True, volume=alarm.volume),
            trigger=Trigger(type="time", time=alarm.start_time.strftime("%H:%M")),
            days=recurrence_to_days(alarm.recurrence), enabled=alarm.enabled,
        )

    async def _alarms(self) -> dict[str, object]:
        if not self._players:
            await self.discover()
        if not self._players:
            return {}
        found = await asyncio.to_thread(soco_alarms.get_alarms, next(iter(self._players.values())))
        return {str(a.alarm_id): a for a in found}

    async def schedules(self) -> list[Schedule]:
        return [self._to_schedule(a) for a in (await self._alarms()).values()
                if "sonos:" + a.zone.uid.lower() in self._players]

    async def create_schedule(self, spec: ScheduleIn, device_ids: list[str]) -> list[Schedule]:
        if not self.native_schedule(spec):
            raise HubError(400, "Sonos alarms can only start playing, at a set time.")
        volume = spec.action.volume or spec.action.brightness or DEFAULT_ALARM_VOLUME
        start = dt.datetime.strptime(spec.trigger.time, "%H:%M").time()
        created = []
        for device_id in device_ids:
            alarm = soco_alarms.Alarm(self._get(device_id), start_time=start, duration=ALARM_DURATION,
                                      recurrence=days_to_recurrence(spec.days), enabled=spec.enabled, volume=volume)
            await asyncio.to_thread(alarm.save)
            self._remember({**self._hub_alarms(), str(alarm.alarm_id): spec.name})
            created.append(self._to_schedule(alarm))
        return created

    async def _alarm(self, schedule_id: str):
        alarm = (await self._alarms()).get(schedule_id.split(":", 1)[1])
        if alarm is None:
            raise HubError(404, "Schedule not found")
        return alarm

    async def delete_schedule(self, schedule_id: str) -> None:
        alarm = await self._alarm(schedule_id)
        alarm_id = str(alarm.alarm_id)          # remove() clears alarm_id
        await asyncio.to_thread(alarm.remove)
        mine = self._hub_alarms()
        if mine.pop(alarm_id, None) is not None:
            self._remember(mine)

    async def set_schedule_enabled(self, schedule_id: str, enabled: bool) -> None:
        alarm = await self._alarm(schedule_id)
        alarm.enabled = enabled
        await asyncio.to_thread(alarm.save)

    async def status(self) -> dict:
        return {"devices": len(self._players)}
