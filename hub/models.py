"""Brand-neutral data shapes shared by every adapter and the web app."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

Day = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAYS: list[str] = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
HEX = r"^#[0-9a-fA-F]{6}$"


class HubError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class Device(BaseModel):
    id: str
    brand: str
    name: str
    model: str | None = None
    model_id: str | None = None        # the maker's model code (Hue "LCA001"), when it differs from the display model
    kind: Literal["plug", "dimmer", "light", "speaker", "tv", "appliance", "vacuum", "purifier", "pool", "lock", "meter", "sprinkler", "thermostat", "doorbell", "camera", "blind", "sensor"]
    room_id: int | None = None
    online: bool = True
    on: bool | None = None
    brightness: int | None = None
    color: str | None = None
    mirek: int | None = None
    mirek_min: int | None = None
    mirek_max: int | None = None
    # Speakers and TVs
    volume: int | None = None
    muted: bool | None = None
    playing: bool | None = None
    media: str | None = None           # what's playing, the TV's app, or an appliance's status
    source: str | None = None          # current input / app id
    sources: list[dict[str, str]] = []  # [{"id": ..., "label": ...}]
    # Appliances and robots: buttons such as Start / Pause / Dock, [{"id": ..., "label": ...}]
    actions: list[dict[str, str]] = []
    ready: bool | None = None          # LG laundry: Remote Start is on at the machine
    delay_max: int | None = None       # LG laundry: longest delayed start, in hours
    battery: int | None = None
    group: str | None = None           # a speaker group: where it was made ("Google Home", "Alexa", "Home Assistant")
    members: list[str] = []            # the ids of the speakers in it, when known (Google and Alexa don't say)
    level: int | None = None           # fan speed and similar 1..level_max settings
    level_max: int | None = None
    details: list[dict[str, str]] = []  # read-only readings, [{"label": ..., "value": ...}]
    zones: list[dict[str, Any]] = []   # sprinklers: [{"id", "label", "running"}]
    rain_delay: int | None = None      # sprinklers: rain delay in days
    # Thermostats: {"current", "humidity", "mode", "modes", "hvac", "heat", "cool", "eco", "fan"} in °F
    thermostat: dict[str, Any] | None = None
    watts: float | None = None        # power the device itself measures right now (energy-monitoring plugs, pool pump)
    # Home Assistant devices: extra controls, [{"id": entity id, "type": select|number|button|switch, "label", "value", …}]
    controls: list[dict[str, Any]] = []
    capabilities: list[str] = []


class StateIn(BaseModel):
    on: bool | None = None
    brightness: int | None = Field(None, ge=1, le=100)
    color: str | None = Field(None, pattern=HEX)
    mirek: int | None = Field(None, ge=50, le=1000)
    volume: int | None = Field(None, ge=0, le=100)
    muted: bool | None = None
    playback: Literal["play", "pause", "next", "previous"] | None = None
    source: str | None = Field(None, min_length=1, max_length=128)
    action: str | None = Field(None, pattern=r"^[A-Za-z_]{2,24}$")
    delay_start_hours: int | None = Field(None, ge=1, le=24)
    level: int | None = Field(None, ge=1, le=10)
    locked: bool | None = None         # locks: True locks, False unlocks
    zone: int | None = Field(None, ge=1, le=64)            # sprinklers: zone to run
    minutes: int | None = Field(None, ge=1, le=240)        # sprinklers: how long
    rain_delay_days: int | None = Field(None, ge=0, le=14)  # sprinklers: 0 cancels
    thermostat_mode: Literal["HEAT", "COOL", "HEATCOOL", "OFF"] | None = None
    heat_f: float | None = Field(None, ge=45, le=90)       # thermostats: heat to (°F)
    cool_f: float | None = Field(None, ge=50, le=95)       # thermostats: cool to (°F)
    eco: bool | None = None
    fan_minutes: int | None = Field(None, ge=0, le=720)    # thermostats: run the fan; 0 stops the timer
    position: int | None = Field(None, ge=0, le=100)       # blinds: 0 closed, 100 open
    favorite: str | None = Field(None, min_length=1, max_length=200)  # speakers: play a Sonos favorite
    control: str | None = Field(None, pattern=r"^[a-z_]+\.[a-z0-9_]+$", max_length=255)  # HA devices: which extra control
    value: str | float | bool | None = None                                             # …and what to set it to


class DevicePatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=32)
    room_id: int | None = None
    favorite: bool | None = None


class Action(BaseModel):
    on: bool
    brightness: int | None = Field(None, ge=1, le=100)
    volume: int | None = Field(None, ge=1, le=100)     # speakers: alarm / start volume
    position: int | None = Field(None, ge=0, le=100)   # blinds: 0 closed, 100 open


class Trigger(BaseModel):
    type: Literal["time", "sunrise", "sunset"] = "time"
    time: str | None = Field(None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    offset_min: int = Field(0, ge=-180, le=180)

    @model_validator(mode="after")
    def _time_required(self) -> Trigger:
        if self.type == "time" and not self.time:
            raise ValueError("time is required for a time trigger")
        return self


class ScheduleIn(BaseModel):
    name: str = Field("Schedule", min_length=1, max_length=32)
    device_ids: list[str] = Field(min_length=1)
    action: Action
    trigger: Trigger
    days: list[Day] = Field(min_length=1)
    enabled: bool = True


class ScheduleEdit(ScheduleIn):
    device_ids: list[str] = []         # a rule on a plug belongs to that plug


class Schedule(BaseModel):
    id: str
    brand: str
    runs_on: str
    origin: Literal["hub", "app"]
    name: str
    device_ids: list[str] = []
    device_names: list[str] = []
    action: Action | None = None
    trigger: Trigger | None = None
    days: list[str] = []
    enabled: bool = True
    can_delete: bool = True
    can_toggle: bool = True
    summary: str | None = None
    detail: list[str] = []             # more about it, one line each
    edit: list[str] = []               # what can be changed here: name, devices, action, time, days
    where: str | None = None           # the app to change it in, when that isn't here
    open: Literal["pool", "sprinklers"] | None = None     # the page here that changes it
    at: str | None = None              # its clock time today (sunrise and sunset worked out)
    also: list[str] = []               # other start times on the same days
    until: str | None = None           # when the first run ends, for what runs for a set time
    next_run: str | None = None


class Scene(BaseModel):
    id: str
    brand: str
    name: str
    group: str | None = None
    active: bool = False
    dynamic: bool = False
