"""HTTP API and web app for the hub."""

from __future__ import annotations

import asyncio
import json
import httpx
import re
import hmac
import logging
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from typing import Any, Literal

from fastapi import Body, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.routing import Route
from pydantic import BaseModel, Field, field_validator

from .adapters.base import Adapter
from .adapters.dyson_adapter import DysonAdapter
from .adapters.govee_adapter import GoveeAdapter
from .adapters.lennox_adapter import LennoxAdapter
from .adapters.nest_adapter import NestAdapter
from .adapters.pentair_adapter import PentairAdapter
from .adapters.rainbird_adapter import RainBirdAdapter
from .adapters.ring_adapter import RingAdapter
from .adapters.smt_adapter import SmartMeterTexasAdapter
from .adapters.thinq_adapter import ThinQAdapter
from .adapters.ha_adapter import HomeAssistant
from . import carryover, migration
from .adapters.ha_adapter import HA_ONLY_BRANDS
from .ha_control import HaControl
from .ha_energy import HaEnergy
from .gas import GasStore, build_gas, plausible
from .ha_setup import HaSetup
from .adapters.atmos_adapter import AtmosAdapter
from .adapters.leviton_adapter import LevitonAdapter
from .leviton import LevitonStore, match as leviton_match, scales as leviton_scales, summary as leviton_summary
from .adapters.water_adapter import WaterAdvisorAdapter
from .auth import SESSION_COOKIE, Auth
from .cache import LoadingCache
from .telemetry import Telemetry
from .mcp_clients import McpClients
from . import backup as backup_mod
from .chat import GEMINI_MODEL, Chat
from .localai import JobQueue, Machines
from .ollama_setup import OllamaSetup
from .camera import Camera
from .updater import Updater
from .config import Secrets, data_dir
from . import weather as weather_api
from .energy import EnergyStore, build_energy, device_power
from .hvac import ACTIONS as HVAC_ACTIONS, HvacStore, build_hvac
from .pool import ACTIONS as POOL_ACTIONS, SKIM_GPM, SKIM_HOURS, PoolStore, build_pool
from .tou import tou_report
from .bills import BillStore, bills_report, import_folder, tariff_from
from .history import HistoryStore, align_hourly, build_insights, confirm_with_meter, missing_runs
from .irrigation import SmartPrograms
from .flowtest import FlowTests
from .waterevents import WaterEvents
from .winter import MODES as WINTER_MODES, status as winter_status, watered as winter_watered
from . import deploy
from .ranges import Period
from .rooms_out import RoomsOut
from .trials import Trials, hvac_report, pool_report, zone_report
from .history import minutes_by_hour
from .photos import PHOTO_MODELS, PhotoStore, assess_with_claude, zone_advice
from .schedule_sources import OWN_APP_ONLY, SOURCES
from .scheduler import HubScheduler
from .sun import local_clock
from .sync import SECRETS, Gone, Sync
from .models import DAYS, Device, DevicePatch, HubError, Schedule, ScheduleEdit, ScheduleIn, StateIn

log = logging.getLogger("hub")
WEB_DIR = Path(__file__).parent / "web"
DEVICE_TIMEOUT = 4.0       # a request waits this long for one brand, then shows its last known state
# Work follows use: while someone has used the app in the last IN_USE_SECONDS, screens are kept current;
# otherwise the hub only records what insights need and collects data every COLLECT_SECONDS.
IN_USE_SECONDS = 600
FIRST_BACKFILL_DAYS = 28      # nothing stored yet: the 4-week backfill
CATCH_UP_MAX_DAYS = 90        # after a long stop, fetch at most this far back in one go
COLLECT_SECONDS = 4 * 3600
RECORD_SECONDS = 120          # thermostats (in memory, no network) and, while in use, everything cached
IDLE_RECORD_SECONDS = 600     # other brands that feed insights, while nobody uses the app
CLOUD_BRANDS = {"thinq", "pentair", "smt", "water", "ring", "nest", "govee", "atmos", "leviton"}
CLOUD_WARM_SECONDS = 60
INSIGHT_BRANDS = {"ha", "govee", "thinq", "pentair", "dyson", "lennox", "nest"}
FREE_BRANDS = {"lennox", "ha"}      # state already in memory (Lennox keeps its own connection): reading it costs nothing
INSIGHT_TTL = {"/api/insights": COLLECT_SECONDS, "/api/energy": COLLECT_SECONDS, "/api/tou": COLLECT_SECONDS,
               "/api/reconcile": COLLECT_SECONDS, "/api/hvac": 120, "/api/pool": 120}
LOAD_CAP = 60.0            # a brand's load is abandoned after this long
RAW_TIMEOUT = 15.0         # manual "refresh raw data" waits longer
RAW_MIN_GAP = 10.0         # per-brand rate limit for manual raw refreshes
LOCKOUT_PAUSE = 60.0
DISCOVERY_BRANDS = ("govee",)
# Settings routes under /api/<segment>/… that change a brand's account or pairing.
PATH_BRAND = {"lgtv": "lg"}


class Hub:
    def __init__(self) -> None:
        from .store import Store

        self.secrets = Secrets()
        self.store = Store(data_dir() / "hub.db")
        self.auth = Auth(self.secrets, self.store.db)
        self.govee = GoveeAdapter(self.secrets)
        self.thinq = ThinQAdapter(self.secrets)
        self.dyson = DysonAdapter(self.secrets)
        self.pentair = PentairAdapter(self.secrets)
        self.smt = SmartMeterTexasAdapter(self.secrets)
        self.water = WaterAdvisorAdapter(self.secrets)
        self.atmos = AtmosAdapter(self.secrets)
        self.leviton = LevitonAdapter(self.secrets)
        self.rainbird = RainBirdAdapter(self.secrets)
        self.ring = RingAdapter(self.secrets)
        self.nest = NestAdapter(self.secrets)
        self.lennox = LennoxAdapter(self.secrets)
        self.ha = HomeAssistant(self.secrets)
        # Hue, Kasa, Sonos, Schlage, LG TV, Ecovacs and Smart Life come from Home Assistant only (HA_ONLY_BRANDS).
        self.adapters: list[Adapter] = [self.govee, self.thinq, self.dyson, self.pentair, self.smt, self.water, self.atmos,
                                        self.leviton, self.rainbird, self.ring, self.nest, self.lennox, self.ha]
        self.scheduler = HubScheduler(self.store.db, self._apply, lambda: self.secrets.get("location"))
        self.adapters.append(self.scheduler)
        self.last_devices: dict[str, Device] = {}
        self.machines = Machines(self.secrets)
        self.ollama = OllamaSetup(fetch_json=lambda url, timeout: self.machines._fetch(url, timeout))
        self.collecting = False
        self.jobs = JobQueue(self.store.db, self.machines, gates=lambda: {
            "chat_running": self.chat.running > 0, "collecting": self.collecting, "in_use": self.in_use()})
        self.chat = Chat(self)
        self.camera = Camera(self.secrets, self.store.db, data_dir() / "camera", jobs=self.jobs)
        self.ha_setup = HaSetup(self.ha)
        self.ha_control = HaControl(self.ha, self.secrets)
        self.ha_energy = HaEnergy(self.ha, self.store.db, self.secrets, price=lambda t: electricity_price(self, t))
        self.ha.on_change = lambda eid, old, new: self.device_cache.invalidate("ha")
        self.ha.served_by_hub = lambda: {a.brand for a in self.adapters if a.brand != "ha" and a.active}
        self.apply_migration()
        self.lennox.idle = lambda: not self.in_use()
        self.rainbird.idle = lambda: not self.in_use()
        self.updater = Updater()
        self.history = HistoryStore(self.store.db)
        self.gas = GasStore(self.store.db)
        self.leviton_store = LevitonStore(self.store.db)
        self.irrigation = SmartPrograms(self.store.db, self.history, self.rainbird)
        self.energy = EnergyStore(self.store.db)
        self.pool = PoolStore(self.store.db)
        self.bills = BillStore(self.store.db)
        self.hvac = HvacStore(self.store.db)
        # Nest events land in the HVAC samples the moment heating or cooling starts or stops.
        from datetime import datetime
        self.nest.on_update = lambda device_id, name, th: self.hvac.record(device_id, name, th, datetime.now())
        self.photos = PhotoStore(self.store.db, data_dir() / "photos")
        self.flowtests = FlowTests(self.store.db, self.rainbird)
        self.water_events = WaterEvents(self.store.db)
        self.trials = Trials(self.store.db, self)
        self.rooms_out = RoomsOut(self)
        self.schedule_sources = [source(self) for source in SOURCES]        # schedules kept elsewhere (hub/schedule_sources.py)
        self.irrigation.hold = self.trials.holding_sprinklers
        self.irrigation.winter = self.winter
        self.backups = backup_mod.Backups(self.secrets, self.store.db, data_dir(),
                                          client_factory=lambda cfg: backup_mod.make_client(cfg))
        # Replica hubs (hub/sync.py): every hub serves the app; only the leader runs automations and collectors.
        self.sync = Sync(self.secrets, self.store.db, data_dir(), origins=lambda: self.auth.origins)
        for part in (self.scheduler, self.irrigation, self.flowtests, self.trials, self.backups):
            part.coord = self.sync
        self.sync.on_applied.append(self._synced)
        self.sync.on_leader.append(self._catch_up)
        self.rainbird.on_run = lambda *a: self.history.log_run(*a) if self.sync.leader() else None
        self.smt.may_poll = self.sync.leader   # Smart Meter Texas allows ~2 reads an hour for both hubs together
        self._collector: asyncio.Task | None = None
        self._recorder: asyncio.Task | None = None
        self._meter_filler: asyncio.Task | None = None
        self._ha_energy_task: asyncio.Task | None = None
        self._warmer: asyncio.Task | None = None
        self._by_brand = {a.brand: a for a in self.adapters}
        self.telemetry = Telemetry(data_dir())
        self.mcp_clients = McpClients()
        # L1 caches (see hub/cache.py): a slow brand never holds up the others.
        self.device_cache = LoadingCache("devices", self._load_brand_devices, max_size=64,
                                         refresh_after=10, expire_after=120, timeout=DEVICE_TIMEOUT)
        self.scene_cache = LoadingCache("scenes", self._load_scenes, max_size=4,
                                        refresh_after=30, expire_after=600, timeout=8)
        self.schedule_cache = LoadingCache("schedules", self._load_schedules, max_size=4,
                                           refresh_after=30, expire_after=600, timeout=25)
        self._failing: dict[str, str] = {}       # brand -> why its last load failed
        self.caches = {c.name: c for c in (self.device_cache, self.scene_cache, self.schedule_cache)}
        self._devices_wanted = float("-inf")
        self.last_use = float("-inf")     # last request from a person using the app
        self.data_version = 0             # bumped by new data or any change; insight results older than it are recomputed
        self.insight_cache: dict[str, tuple[int, float, bytes, str]] = {}
        self._raw_last: dict[str, float] = {}
        self._raw_task: asyncio.Task | None = None
        self._refresh_soon: dict[str, asyncio.Task] = {}

    def catch_up_days(self) -> int:
        """How far back the next collection must reach: from the day after the newest stored water and electricity
        data (whichever is older) to today, so a hub that was off for weeks fills the whole gap. At least 3 days
        (late corrections), at most CATCH_UP_MAX_DAYS; 28 when a source has nothing stored yet."""
        from datetime import date
        today = date.today()
        gaps = []
        for active, last in ((self.water.active, self.history.last_water_day), (self.smt.active, self.energy.last_interval_day)):
            if active:
                day = last()
                gaps.append((today - day).days if day else FIRST_BACKFILL_DAYS)
        return max(3, min(CATCH_UP_MAX_DAYS, max(gaps, default=3) + 1))

    async def collect_once(self, days: int = 3) -> dict:
        """Pull weather, water, electricity and past sprinkler runs into the database.

        `days` is how far back to fetch water and electricity (28 for the 4-week
        backfill). Returns counts of what was stored and anything that failed.
        """
        from datetime import date, timedelta

        report: dict = {"problems": []}
        problems = report["problems"]
        location = self.secrets.get("location")
        tz_name = (location or {}).get("timezone", "America/Chicago")
        if location:
            try:
                rows = await weather_api.daily(location["latitude"], location["longitude"])
                self.history.put_weather(rows)
                report["weather_days"] = len(rows)
            except HubError as exc:
                problems.append(f"Weather: {exc.message}")
        if self.water.active:
            try:
                daily, hourly = await self.water.history(days=days, tz_name=tz_name)
                self.history.put_water_daily(daily)
                self.history.put_water_hourly(hourly)
                report["water_days"], report["water_hours"] = len(daily), len(hourly)
                report["hourly_days_with_data"] = self.water.diagnostics.get("hourly_days_with_data")
                from datetime import datetime
                since = date.today() - timedelta(days=30)
                busy = set(minutes_by_hour(self.history.runs(since)))
                report["flow_tests_measured"] = self.flowtests.update_measurements(
                    self.history.aligned_hourly(since, None, tz_name)[0], busy, datetime.now())
            except HubError as exc:
                problems.append(f"Water: {exc.message}")
        if self.atmos.active:
            try:
                # the current billing period and the one before (late readings); everything (about 2 years) the first time
                back = 1 if self.gas.count() else 30
                report["gas_days"] = self.gas.put(await self.atmos.daily(back=back))
            except HubError as exc:
                problems.append(f"Gas: {exc.message}")
        if self.leviton.active:
            try:   # this week and today; about two months the first time
                report["leviton_days"] = self.leviton_store.put(await self.leviton.daily(weeks=self.leviton_store.weeks_needed(date.today())))
            except HubError as exc:
                self.leviton.error = exc.message
                problems.append(f"Leviton: {exc.message}")
        if self.smt.active:
            try:
                have = self.energy.interval_days(date.today() - timedelta(days=days + 1))
                rows = await self.smt.intervals(days=days, have=have)
                self.energy.put_intervals(rows)
                report["energy_slots"] = len(rows)
            except HubError as exc:
                problems.append(f"Electricity: {exc.message}")
            except Exception as exc:  # noqa: BLE001 - the library raises its own errors
                problems.append(f"Electricity: {exc}")
        if self.rainbird.active:
            try:
                first, last = date.today() - timedelta(days=max(days, 28)), date.today() - timedelta(days=1)
                recorded = [r for r in self.history.runs(first) if r["source"] != "inferred"]
                # Replay the controller's programs for every day the hub saw nothing: before it started watching,
                # and any day the Mac was asleep or the hub restarting at watering time.
                replayed = missing_runs(await self.rainbird.past_runs(first, last), recorded)
                # Work out the meter's clock from the unfiltered replay first; a meter that is off would otherwise
                # reject every replayed run and leave nothing to detect the offset from.
                hourly, _ = align_hourly(self.history.water_hourly(first), recorded + replayed, tz_name)
                runs = confirm_with_meter(replayed, hourly) if hourly else []
                self.history.replace_inferred(runs, first, last)
                report["sprinkler_runs_reconstructed"] = len(runs)
            except Exception as exc:  # noqa: BLE001
                problems.append(f"Sprinkler history: {exc}")
        return report

    async def _ha_energy_loop(self) -> None:
        """Hourly, and soon after new meter data: send electricity and water to Home Assistant's Energy dashboard.
        Only the leader sends; a replica gets the same data through sync."""
        await asyncio.sleep(30)
        while True:
            try:
                if self.sync.leader() and self.ha.connected and self.ha_energy.due():
                    await self.ha_energy.sync()
            except Exception as exc:  # noqa: BLE001 - keep trying; the status shows the error
                from datetime import datetime
                self.ha_energy.last = {"ok": False, "error": str(getattr(exc, "message", exc))[:300],
                                       "at": datetime.now().isoformat(timespec="seconds")}
                log.warning("Home Assistant Energy: %s", exc)
            await asyncio.sleep(600)

    async def _collect_loop(self) -> None:
        """Right after start, then every 4 hours: fetch from where the stored data stops (a hub that was off for a
        month catches up the whole month), and at least the last 3 days."""
        while True:
            if not self.sync.leader():   # the leader collects; its data arrives here through sync
                await asyncio.sleep(60)
                continue
            started, t0 = time.time(), time.monotonic()
            try:
                days = self.catch_up_days()
                if days > 3:
                    log.warning("History: catching up %d days of water and electricity data", days)
                self.collecting = True
                try:
                    report = await self.collect_once(days=days)
                finally:
                    self.collecting = False
                    self.jobs.poke()
                self.ha_energy.last = {}      # new meter data: send it to Home Assistant on the next pass
                for p in report["problems"]:
                    log.warning("History: %s", p)
                self.telemetry.job("history collector", started, (time.monotonic() - t0) * 1000,
                                   not report["problems"], "; ".join(report["problems"]) or f"{days} days", COLLECT_SECONDS)
                self.data_version += 1
            except Exception as exc:  # noqa: BLE001
                log.warning("History collector: %s", exc)
                self.telemetry.job("history collector", started, (time.monotonic() - t0) * 1000, False, str(exc), COLLECT_SECONDS)
            await asyncio.sleep(COLLECT_SECONDS)

    async def _meter_backfill_loop(self) -> None:
        """Fill the meter history back to the oldest imported bill, so every bill can be checked against it.
        10 days per batch, stored as it goes; after the first catch-up it only fills gaps."""
        from datetime import date, timedelta
        from .reconcile import days_needed
        await asyncio.sleep(90)  # let the first collector pass go first
        while True:
            if not self.sync.leader():
                await asyncio.sleep(300)
                continue
            started, t0 = time.time(), time.monotonic()
            fetched, ok, msg = 0, True, ""
            try:
                if self.smt.active:
                    bills = self.bills.all()
                    since = date.fromisoformat(min(b["period_start"] for b in bills)) if bills else date.today()
                    need = days_needed(bills, self.energy.interval_days(since - timedelta(days=1)))
                    tried: set[str] = set()
                    while need:
                        batch = [d for d in need if d not in tried][:10]
                        if not batch:
                            break
                        tried.update(batch)
                        rows = await self.smt.intervals_for(batch)
                        self.energy.put_intervals(rows)
                        fetched += len(batch)
                        need = days_needed(bills, self.energy.interval_days(since - timedelta(days=1)))
                    msg = f"{fetched} day(s) fetched, {len(need)} still missing"
            except Exception as exc:  # noqa: BLE001
                ok, msg = False, str(exc)
                log.warning("Meter backfill: %s", exc)
            self.telemetry.job("meter backfill for bills", started, (time.monotonic() - t0) * 1000, ok, msg, 6 * 3600)
            await asyncio.sleep(6 * 3600)

    def in_use(self) -> bool:
        return time.monotonic() - self.last_use < IN_USE_SECONDS

    def note_use(self) -> None:
        self.last_use = time.monotonic()

    async def _record_loop(self) -> None:
        """Note which devices are running, for the energy, HVAC and pool insights. While the app is in use it reads
        what the screens already loaded (no extra calls). Otherwise thermostats every 2 minutes (in memory, free)
        and the other brands that feed insights every 10 minutes; brands that don't feed insights aren't touched."""
        from datetime import datetime
        last_full = float("-inf")
        while True:
            await asyncio.sleep(RECORD_SECONDS)
            if not self.sync.leader():
                continue
            started, t0 = time.time(), time.monotonic()
            try:
                active = {a.brand for a in self.active_adapters()}
                if self.in_use():
                    brands = active
                    devices = [d for b in brands for d in (self.device_cache.get_if_present(b) or [])]
                else:
                    brands = active & (FREE_BRANDS | {"nest"})
                    if t0 - last_full >= IDLE_RECORD_SECONDS:
                        brands |= active & INSIGHT_BRANDS
                        last_full = t0
                    results = await asyncio.gather(*(self.device_cache.get(b) for b in brands), return_exceptions=True)
                    devices = [d for r in results if isinstance(r, list) for d in r]
                    brands = {b for b, r in zip(brands, results) if isinstance(r, list)}
                scope = tuple(f"{p}:" for a in self.adapters if a.brand in brands for p in a.prefixes)
                self.energy.observe([d for d in devices if not d.group], datetime.now(), scope=scope)
                self.hvac.record_devices(devices, datetime.now())
                if "pentair" in brands:
                    for pump in self.pentair.readings():
                        self.pool.record(pump["reading"], datetime.now())
                self.telemetry.job("activity recorder", started, (time.monotonic() - t0) * 1000, True,
                                   f"{len(devices)} devices from {len(brands)} brand(s)" + ("" if self.in_use() else " (idle)"),
                                   RECORD_SECONDS)
            except Exception as exc:  # noqa: BLE001
                log.debug("Activity recorder: %s", exc)
                self.telemetry.job("activity recorder", started, (time.monotonic() - t0) * 1000, False, str(exc), 120)

    async def _warm_loop(self) -> None:
        """Keep the screens current only while someone uses the app: local devices every 15 s, cloud brands every
        60 s. Nothing when nobody does: the next visit shows the last known state at once and refreshes it."""
        while True:
            started, t0 = time.time(), time.monotonic()
            try:
                if not self.in_use():
                    await asyncio.sleep(15)
                    continue
                keys = [a.brand for a in self.active_adapters()
                        if a.brand not in CLOUD_BRANDS or (self.device_cache.age(a.brand) or float("inf")) >= CLOUD_WARM_SECONDS]
                n = self.device_cache.warm(keys)
                self.telemetry.job("cache warmer", started, (time.monotonic() - t0) * 1000, True,
                                   f"{n} refresh(es) started", 15)
            except Exception as exc:  # noqa: BLE001
                self.telemetry.job("cache warmer", started, (time.monotonic() - t0) * 1000, False, str(exc), 15)
            await asyncio.sleep(15)

    def winter(self, alert: bool = False) -> dict:
        """Winter mode's status; with alert=True also the latest watering that happened anyway (hub/winter.py)."""
        from datetime import date, datetime, timedelta
        today = date.today()
        out = winter_status(self.secrets.get("winter_mode"), self.history.weather(today - timedelta(days=20)), today)
        if alert:
            out["alert"] = winter_watered(self.history, self.rainbird.zone_label, datetime.now(),
                                          (self.secrets.get("location") or {}).get("timezone", "America/Chicago"),
                                          self.water_events.all()) if out["active"] else None
        return out

    def photo_advice(self, zone: int, week_in, need_in, tmean7) -> dict | None:
        photos = self.photos.for_zone(zone, limit=2)
        if not photos:
            return {**zone_advice(None, None, None, week_in, need_in, tmean7), "photo": None}
        latest = photos[0]
        prev = photos[1]["green_share"] if len(photos) > 1 else None
        advice = zone_advice(latest["green_share"], prev, latest["ai"], week_in, need_in, tmean7)
        return {**advice, "photo": {"id": latest["id"], "taken": latest["taken"], "green_share": latest["green_share"],
                                    "ai": latest["ai"]}}

    def claude_context(self, zone: int) -> str:
        """What Claude is told alongside a zone photo: zone, size and the last week's water and weather."""
        from datetime import date, timedelta
        data = build_insights(self.history, self.rainbird.zone_label, self.rainbird.zone_areas(), 7,
                              measured=self.flowtests.measured_gpm())
        z = next((x for x in data["zones"] if x["zone"] == zone), {})
        lines = [f"Zone: {self.rainbird.zone_label(zone)}", f"Date: {date.today().isoformat()}"]
        if z.get("area_sqft"):
            lines.append(f"Area: {z['area_sqft']:.0f} sq ft")
        s = data["summary"]
        lines.append(f"Last 7 days: rain {s['rain_in']} in, reference evapotranspiration {s['et0_in']} in"
                     + (f", mean temperature {data['tmean7_f']} °F" if data.get("tmean7_f") else ""))
        if z.get("week_in") is not None and data.get("need_week_in") is not None:
            lines.append(f"Irrigation applied to this zone in the last 7 days: {z['week_in']} in; estimated need {data['need_week_in']} in")
        lines.append("Assess this zone's watering from the photo.")
        return "\n".join(lines)

    def _synced(self, touched: set[str]) -> None:
        """Another hub's changes arrived: drop what was computed from the old data."""
        self.data_version += 1
        self.insight_cache.clear()
        self.schedule_cache.invalidate_all()
        if touched & {"device_names", "rooms", "device_rooms"}:
            self.device_cache.invalidate_all()
        restart = {key.split(":", 1)[1] for key in touched if key.startswith(SECRETS + ":")}
        brands = {"govee" if k == "govee_api_key" else k for k in restart}
        for adapter in self.adapters:
            if adapter.brand in brands:   # an account connected or changed on another hub
                asyncio.get_running_loop().create_task(self._restart_adapter(adapter))

    async def _restart_adapter(self, adapter: Adapter) -> None:
        try:
            await adapter.close()
            await adapter.start()
        except Exception as exc:  # noqa: BLE001
            log.warning("%s didn't restart with the synced settings: %s", adapter.label, exc)
        self.device_cache.invalidate(adapter.brand)

    async def _catch_up(self) -> None:
        """Just became the leader: run what fell due in the last few minutes (the one-time locks stop doubles)."""
        from datetime import datetime, timedelta
        from .sync import CATCH_UP_MINUTES
        now = datetime.now()
        for minutes in range(CATCH_UP_MINUTES, 0, -1):
            await self.scheduler.run_due(now - timedelta(minutes=minutes))
            await self.irrigation.run_due(now - timedelta(minutes=minutes))

    def start_background(self) -> None:
        self.flowtests.start()
        self.trials.start()
        self.backups.start()
        self.jobs.start()
        self.camera.start()
        self.irrigation.start()
        self._collector = asyncio.create_task(self._collect_loop())
        self._recorder = asyncio.create_task(self._record_loop())
        self._meter_filler = asyncio.create_task(self._meter_backfill_loop())
        self._warmer = asyncio.create_task(self._warm_loop())
        self._ha_energy_task = asyncio.create_task(self._ha_energy_loop())
        self.telemetry.start()
        logging.getLogger().addHandler(self.telemetry.logs)
        self._by_prefix = {p: a for a in [*self.adapters, *self.schedule_sources] for p in a.prefixes}

    async def _apply(self, device_id: str, state: StateIn) -> None:
        await self.set_state(device_id, state)

    async def set_state(self, device_id: str, state: StateIn) -> None:
        """Change a device, then update the cached copy so the app shows it straight away."""
        adapter = self.adapter_for(device_id)
        op = self.telemetry.op(adapter.brand, "set_state")
        t0 = time.monotonic()
        try:
            await adapter.set_state(device_id, state)
        except Exception as exc:
            op.record((time.monotonic() - t0) * 1000, str(getattr(exc, "message", None) or exc))
            raise
        op.record((time.monotonic() - t0) * 1000)
        self._patch_cached(adapter.brand, device_id, state)
        self.refresh_brand_soon(adapter.brand)

    def _patch_cached(self, brand: str, device_id: str, state: StateIn) -> None:
        for d in self.device_cache.get_if_present(brand) or []:
            if d.id != device_id:
                continue
            if state.on is not None:
                d.on = state.on
                if d.kind == "speaker":
                    d.playing = state.on
            for f in ("brightness", "volume", "muted", "locked"):
                v = getattr(state, f)
                if v is not None and hasattr(d, f):
                    setattr(d, f, v)

    def refresh_brand_soon(self, brand: str, delay: float = 1.5) -> None:
        """Re-read one brand shortly after a change, so the cache settles on the device's real state."""
        if brand in self._refresh_soon and not self._refresh_soon[brand].done():
            return

        async def later():
            await asyncio.sleep(delay)
            try:
                await self.device_cache.refresh(brand)
            except Exception:  # noqa: BLE001 - shown via cache stats and the next read
                pass

        self._refresh_soon[brand] = asyncio.create_task(later())

    async def _load_scenes(self, _key=None) -> list:
        results = await asyncio.gather(*(a.scenes() for a in self.active_adapters()))
        return [scene for scenes in results for scene in scenes]

    async def _load_schedules(self, _key=None) -> tuple[list[Schedule], list[str]]:
        if not self.last_devices:
            await self.devices()
        adapters = [*self.active_adapters(), *(a for a in self.schedule_sources if a.active)]
        results = await asyncio.gather(*(asyncio.wait_for(a.schedules(), 20) for a in adapters), return_exceptions=True)
        schedules: list[Schedule] = []
        errors: list[str] = []
        for adapter, result in zip(adapters, results):
            if isinstance(result, BaseException):
                errors.append(f"{adapter.label or adapter.brand} schedules: {getattr(result, 'message', None) or str(result) or 'no answer in time'}")
            else:
                schedules.extend(result)
        return schedules, errors

    def invalidate_brand(self, brand: str) -> None:
        self.device_cache.invalidate(brand)
        self.scene_cache.invalidate_all()
        self.schedule_cache.invalidate_all()

    async def raw_refresh(self, brands: list[str] | None = None, collect: bool = False,
                          backfill_days: int | None = None) -> dict:
        """Go back to the devices and clouds, bypassing the caches (Admin → Refresh raw data).
        Single flight: a second call while one runs joins it."""
        if self._raw_task and not self._raw_task.done():
            return await asyncio.shield(self._raw_task)
        self._raw_task = asyncio.create_task(self._raw_refresh(brands, collect, backfill_days))
        return await asyncio.shield(self._raw_task)

    async def _raw_refresh(self, brands, collect, backfill_days) -> dict:
        active = {a.brand: a for a in self.active_adapters() if a.brand != "hub"}
        wanted = [b for b in (brands or list(active)) if b in active]

        async def one(brand: str) -> dict:
            now = time.monotonic()
            wait = self._raw_last.get(brand, float("-inf")) - now
            if wait > 0:
                return {"ok": False, "skipped": True, "error": f"refreshed moments ago; try again in {wait:.0f} s"}
            self._raw_last[brand] = now + RAW_MIN_GAP
            t0 = time.monotonic()
            try:
                adapter = active[brand]
                if brand in DISCOVERY_BRANDS:
                    await asyncio.wait_for(adapter.discover(), RAW_TIMEOUT)
                result = await self.device_cache.refresh(brand, timeout=RAW_TIMEOUT)
                return {"ok": True, "ms": round((time.monotonic() - t0) * 1000), "devices": len(result)}
            except Exception as exc:  # noqa: BLE001
                text = "no answer in time" if isinstance(exc, asyncio.TimeoutError) else str(getattr(exc, "message", None) or exc)
                if "lock" in text.lower():
                    self._raw_last[brand] = time.monotonic() + LOCKOUT_PAUSE
                return {"ok": False, "ms": round((time.monotonic() - t0) * 1000), "error": text}

        results = await asyncio.gather(*(one(b) for b in wanted))
        out: dict = {"brands": dict(zip(wanted, results))}
        if brands is None:
            self.scene_cache.invalidate_all()
            self.schedule_cache.invalidate_all()
        if collect or backfill_days:
            t0 = time.monotonic()
            try:
                report = await self.collect_once(days=backfill_days or 3)
                out["history"] = {"ok": not report["problems"], "ms": round((time.monotonic() - t0) * 1000), **report}
            except Exception as exc:  # noqa: BLE001
                out["history"] = {"ok": False, "ms": round((time.monotonic() - t0) * 1000), "error": str(exc)}
        return out

    def adapter_for(self, item_id: str) -> Adapter:
        adapter = self._by_prefix.get(item_id.split(":", 1)[0])
        if adapter is None:
            raise HubError(404, f"Unknown item {item_id}")
        return adapter

    def active_adapters(self) -> list[Adapter]:
        """Connected brands; a brand moved to Home Assistant is served by the HA adapter instead of its own."""
        return [a for a in self.adapters if a.active and a.brand not in self.ha.moved]

    def apply_migration(self) -> None:
        state = self.secrets.get("ha_migration") or {}
        self.ha.moved = {b for b, st in state.items() if (st or {}).get("source") == "ha"} | HA_ONLY_BRANDS
        if hasattr(self, "device_cache"):          # not yet during start-up
            for b in list(self.ha.moved) + ["ha"]:
                self.invalidate_brand(b)

    async def _load_brand_devices(self, brand: str) -> list[Device]:
        """Cache loader: ask one brand for its devices, timed for the Admin tab."""
        adapter = self._by_brand[brand]
        op = self.telemetry.op(brand, "devices")
        t0 = time.monotonic()

        def failing(why: str) -> None:           # one line when it starts, not one for every try
            if self._failing.get(brand) != why:
                self._failing[brand] = why
                log.warning("%s: %s", brand, why)
        try:
            result = await asyncio.wait_for(adapter.devices(), LOAD_CAP)
        except asyncio.TimeoutError:
            op.record((time.monotonic() - t0) * 1000, f"no answer in {LOAD_CAP:.0f} s", timeout=True)
            failing(f"no answer in {LOAD_CAP:.0f} s")
            raise
        except Exception as exc:
            why = str(getattr(exc, "message", None) or exc) or type(exc).__name__
            op.record((time.monotonic() - t0) * 1000, why)
            failing(why)
            raise
        op.record((time.monotonic() - t0) * 1000)
        if self._failing.pop(brand, None):
            log.warning("%s: answering again", brand)
        return result

    async def devices(self, fresh: bool = False, interactive: bool = True) -> tuple[list[Device], list[str]]:
        """All devices. Served from the L1 cache: each brand gets DEVICE_TIMEOUT seconds, after which
        its last known devices are shown (or it's reported as still loading)."""
        if interactive:
            self._devices_wanted = time.monotonic()
        adapters = self.active_adapters()
        cache = self.device_cache

        async def one(a: Adapter):
            if fresh:
                return await cache.refresh(a.brand, timeout=RAW_TIMEOUT)
            return await cache.get(a.brand)

        results = await asyncio.gather(*(one(a) for a in adapters), return_exceptions=True)
        devices: list[Device] = []
        errors: list[str] = []
        for adapter, result in zip(adapters, results):
            entry = cache.entry(adapter.brand)
            if isinstance(result, BaseException):
                if isinstance(result, asyncio.TimeoutError):
                    msg = "slow to answer, still trying"
                else:
                    msg = str(getattr(result, "message", None) or result)
                if entry is not None:  # fresh=True failed: keep showing what we had
                    devices.extend(entry.value)
                    msg += ", showing last known state"
                errors.append(f"{adapter.brand}: {msg}")
            else:
                devices.extend(result)
                if entry is not None and entry.stale and entry.error:
                    errors.append(f"{adapter.brand}: {entry.error}, showing last known state")
        self._import_ha_areas(devices)
        rooms = self.store.room_map()
        local_names = self.store.device_names()
        for d in devices:
            d.room_id = rooms.get(d.id)
            d.name = local_names.get(d.id, d.name)
        devices.sort(key=lambda d: d.name.lower())
        self.last_devices = {d.id: d for d in devices}
        return devices, errors

    def _import_ha_areas(self, devices: list[Device]) -> None:
        """Devices from Home Assistant: first carry over what the hub knew under their old ids (room, watts,
        schedules), then put any still without a room into a room named after their HA area."""
        ha_devices = [d for d in devices if d.id.startswith("ha:")]
        if not ha_devices:
            return
        carryover.run(self, ha_devices)
        assigned = self.store.room_map()
        for d in ha_devices:
            area = self.ha.area(d.id.split(":", 1)[1])
            if d.id in assigned or not area:
                continue
            room = self.store.room_by_name(area) or self.store.add_room(area)
            self.store.set_device_room(d.id, room["id"])

    async def rename_device(self, device_id: str, name: str) -> None:
        """Names are written back to the brand, so its own app shows the same name. Brands without a
        rename API keep the name in the hub instead."""
        adapter = self.adapter_for(device_id)
        if adapter.can_rename:
            await adapter.rename(device_id, name.strip())
        else:
            self.store.set_device_name(device_id, name.strip())
        self.invalidate_brand(adapter.brand)

    async def create_schedules(self, spec: ScheduleIn) -> list[Schedule]:
        """Create the schedule natively in each brand (one rule per device); others run in the hub."""
        if not self.last_devices:
            await self.devices()
        by_adapter: dict[object, list[str]] = {}
        for device_id in spec.device_ids:
            device = self.last_devices.get(device_id)
            if device is None:
                raise HubError(404, f"Unknown device {device_id}")
            if device.kind == "lock":
                raise HubError(400, "Locks can't be scheduled.")
            if spec.action.position is not None and device.kind != "blind":
                raise HubError(400, f"{device.name} isn't a blind, so it has no position.")
            native = "schedule" in device.capabilities and self.adapter_for(device_id).native_schedule(spec)
            by_adapter.setdefault(self.adapter_for(device_id) if native else self.scheduler, []).append(device_id)
        created: list[Schedule] = []
        for adapter, ids in by_adapter.items():
            created.extend(await adapter.create_schedule(spec, ids))
        self.schedule_cache.invalidate_all()
        return created

    async def named_schedules(self, fresh: bool = False) -> tuple[list[Schedule], list[str]]:
        schedules, errors = await (self.schedule_cache.refresh() if fresh else self.schedule_cache.get())
        schedules = list(schedules)
        names = self.device_names()
        from datetime import datetime
        now = datetime.now()
        for s in schedules:
            if s.device_ids:
                s.device_names = [names.get(d, d) for d in s.device_ids]
            s.at, s.next_run = self._when(s, now)
        schedules.sort(key=lambda s: (s.at or "99", s.name))
        return schedules, errors

    def _when(self, s: Schedule, now: "datetime") -> tuple[str | None, str | None]:
        """Its clock time today, and when it runs next."""
        from datetime import timedelta
        if s.trigger is None:
            return None, None
        t, place = s.trigger, self.secrets.get("location")
        clock = lambda day: t.time if t.type == "time" else local_clock(t.type, t.offset_min, day, place)  # noqa: E731
        for i in range(8 if s.enabled else 0):
            day = now.date() + timedelta(days=i)
            at = clock(day)
            if at and DAYS[day.weekday()] in s.days and f"{day}T{at}" > now.isoformat()[:16]:
                return clock(now.date()), f"{day}T{at}"
        return clock(now.date()), None

    def device_names(self) -> dict[str, str]:
        names: dict[str, str] = {}
        for adapter in self.adapters:
            names.update(adapter.names())
        return {**names, **self.store.device_names()}


@asynccontextmanager
async def lifespan(app: FastAPI):
    deploy.running()         # note the version now, before any pull changes the files
    hub = Hub()
    app.state.hub = hub
    if deploy.rehearsing():  # a new version tried out before the switch: it answers, but touches no device or schedule
        async with mcp_endpoint(app, hub):
            yield
        return
    await hub.sync.start()   # learn whether this hub leads before any schedule can run
    for adapter in hub.adapters:
        try:
            await adapter.start()
        except Exception as exc:  # noqa: BLE001 - one brand failing must not stop the hub
            log.warning("%s did not start: %s", adapter.label, exc)
    hub.start_background()
    settled = asyncio.get_running_loop().call_later(deploy.SETTLE_S, deploy.confirm)
    async with mcp_endpoint(app, hub):
        yield
    settled.cancel()
    hub.irrigation.close()
    hub.flowtests.close()
    hub.trials.close()
    hub.backups.close()
    hub.jobs.close()
    hub.ollama.close()
    await hub.camera.aclose()
    await hub.machines.close()
    for task in (hub._collector, hub._recorder, hub._warmer, hub._meter_filler, hub._ha_energy_task):
        if task:
            task.cancel()
    await hub.sync.close()
    hub.telemetry.stop()
    logging.getLogger().removeHandler(hub.telemetry.logs)
    for adapter in hub.adapters:
        await adapter.close()


app = FastAPI(title="Smart home hub", lifespan=lifespan)


# MCP over HTTP at /mcp (streamable HTTP), for Claude Desktop, Claude Code and other MCP clients on the tailnet.
# Same tools as `python -m hub.mcp_server`. Callers need the hub's API token (Bearer); the tools then run against
# the hub's own API in-process, so they get the same checks, caches and logs as the app.
@asynccontextmanager
async def mcp_endpoint(app: FastAPI, hub: "Hub"):
    from urllib.parse import urlparse
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from mcp.server.transport_security import TransportSecuritySettings
    from .mcp_server import build_server

    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://hub", timeout=120,
                               headers={"Authorization": f"Bearer {hub.secrets.access_token()}"})
    hosts = sorted({urlparse(o).netloc for o in hub.auth.origins if urlparse(o).netloc})
    security = TransportSecuritySettings(          # DNS-rebinding protection: only the hub's own names
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts + ["127.0.0.1:*", "localhost:*", "[::1]:*"],
        allowed_origins=list(hub.auth.origins) + ["http://127.0.0.1:*", "http://localhost:*"])
    manager = StreamableHTTPSessionManager(app=build_server(app.openapi(), client), stateless=True,
                                           json_response=True, security_settings=security)
    app.state.mcp = manager
    try:
        async with manager.run():
            yield
    finally:
        app.state.mcp = None
        await client.aclose()


class McpApp:
    """ASGI endpoint for /mcp (a class, so Starlette passes the raw request through to the MCP transport)."""

    async def __call__(self, scope, receive, send):
        manager = getattr(scope["app"].state, "mcp", None) if "app" in scope else None
        if manager is None:
            return await JSONResponse({"detail": "MCP isn't running"}, status_code=503)(scope, receive, send)
        # Read the request body once to note who's calling (Admin → MCP clients), then hand it on unchanged.
        messages = []
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request" or not message.get("more_body"):
                break
        try:
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
            body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.request")
            ip = headers.get("x-forwarded-for", "").split(",")[0] or (scope.get("client") or [None])[0]
            scope["app"].state.hub.mcp_clients.note_http(ip, headers.get("user-agent"), headers.get("tailscale-user-login"),
                                                         body if len(body) < 1_000_000 else b"")
        except Exception:  # noqa: BLE001 - tracking must never break MCP
            log.debug("Couldn't note the MCP client", exc_info=True)

        async def replay():
            return messages.pop(0) if messages else await receive()

        await manager.handle_request(scope, replay, send)


def _is_mcp(path: str) -> bool:
    return path == "/mcp" or path.startswith("/mcp/")


def hub_of(request: Request) -> Hub:
    return request.app.state.hub


PUBLIC_PATHS = {
    "/api/health",
    "/api/auth/me",
    "/api/auth/google/start",
    "/api/auth/google",
    "/api/auth/passkey/login/options",
    "/api/auth/passkey/login",
    "/api/auth/logout",
    "/api/auth/app/token",
}
# Code exchange for the iPhone app: no browser, so no Origin header; the PKCE verifier protects it.
NO_ORIGIN_PATHS = {"/api/auth/app/token"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _deny(status: int, message: str) -> JSONResponse:
    return JSONResponse({"detail": message}, status_code=status)


@app.middleware("http")
async def authenticate(request: Request, call_next):
    """Web app: session cookie (Google or Face ID). Scripts: Bearer API token."""
    path = request.url.path
    if not path.startswith("/api/") and not _is_mcp(path):
        return await call_next(request)
    hub: Hub = request.app.state.hub
    request.state.user = None
    if path.startswith("/api/sync/peer/"):   # another replica hub, with the token derived from the sync key
        if not hub.sync.peer_ok(request.headers.get("x-sync-token")):
            return _deny(401, "Wrong sync token")
        request.state.user = {"email": None, "method": "sync-peer"}
        return await call_next(request)
    if _is_mcp(path) and not request.headers.get("authorization", "").startswith("Bearer "):
        # MCP clients send the API token; a browser cookie alone is never enough here.
        return JSONResponse({"detail": "Send the hub's API token: Authorization: Bearer <token>"}, status_code=401,
                            headers={"WWW-Authenticate": 'Bearer realm="smarthome"'})

    authorization = request.headers.get("authorization", "")
    if authorization.startswith("Bearer "):
        bearer = authorization[7:].strip()
        if hmac.compare_digest(bearer, hub.secrets.access_token()):
            request.state.user = {"email": None, "method": "api-token"}
            if mcp_client := request.headers.get("x-mcp-client"):
                hub.mcp_clients.note_stdio(mcp_client)   # the stdio MCP server on this Mac
        elif bearer.startswith("app_") and (app_user := hub.auth.app_user(bearer)):
            request.state.user = app_user  # iPhone app, unlocked with Face ID on the phone
        else:
            return _deny(401, "Wrong API token")
    else:
        session = hub.auth.session(request.cookies.get(SESSION_COOKIE))
        # Cookie-authenticated or sign-in requests that change state must come
        # from the hub's own pages (cross-site request forgery protection).
        if request.method not in SAFE_METHODS and (session or path in PUBLIC_PATHS) and path not in NO_ORIGIN_PATHS:
            if request.headers.get("origin") not in hub.auth.origins:
                return _deny(403, "Request from an address that isn't allowed")
        request.state.user = session

    if path not in PUBLIC_PATHS and request.state.user is None:
        return _deny(401, "Sign in required")
    if request.state.user is not None and not path.startswith("/api/admin/"):
        hub.note_use()   # watching Admin (CPU, logs) doesn't count as using the app, or it would measure itself busy
    if request.method == "GET" and path in INSIGHT_TTL:
        return await _cached_insight(hub, request, call_next)
    response = await call_next(request)
    if response.status_code < 400 and hub.sync.enabled:
        if path.startswith("/api/auth/") and path != "/api/auth/me":
            # A sign-in step: hand it to the other hubs before answering, so the next request can land on any of them.
            await hub.sync.replicate()
        elif request.method not in SAFE_METHODS:
            hub.sync.note_change()
    return response


async def _cached_insight(hub: "Hub", request: Request, call_next):
    """Insight results are computed on demand and reused until new data arrives (the 4-hourly collection or any
    change made in the app), for at most their TTL. ?fresh=1 recomputes."""
    from fastapi.responses import Response as RawResponse
    query = sorted((k, v) for k, v in request.query_params.multi_items() if k != "fresh")
    key = request.url.path + "?" + "&".join(f"{k}={v}" for k, v in query)
    hit = hub.insight_cache.get(key)
    fresh = request.query_params.get("fresh") in ("1", "true")
    if hit and not fresh and hit[0] == hub.data_version and time.monotonic() - hit[1] < INSIGHT_TTL[request.url.path]:
        return RawResponse(hit[2], media_type=hit[3], headers={"X-Insight-Cache": "hit"})
    response = await call_next(request)
    if response.status_code != 200:
        return response
    body = b"".join([chunk async for chunk in response.body_iterator])
    media = response.headers.get("content-type", "application/json")
    hub.insight_cache[key] = (hub.data_version, time.monotonic(), body, media)
    if len(hub.insight_cache) > 64:
        hub.insight_cache.pop(next(iter(hub.insight_cache)))
    return RawResponse(body, media_type=media, headers={"X-Insight-Cache": "miss"})


@app.middleware("http")
async def observe(request: Request, call_next):
    """Outermost: times every request for the Admin tab, keeps caches honest after changes,
    and makes the browser revalidate the app's files (ETag, 304) instead of guessing."""
    t0 = time.monotonic()
    path = request.url.path
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
    finally:
        hub = getattr(request.app.state, "hub", None)
        if hub is not None:
            route = request.scope.get("route")
            template = getattr(route, "path", None) if route is not None else None
            if template is None:
                template = path if path.startswith("/api/") else "(static files)"
            hub.telemetry.record_request(template, status, (time.monotonic() - t0) * 1000, request.method)
            if request.method not in SAFE_METHODS and path.startswith("/api/") and status < 400:
                _after_change(hub, path)
                hub.data_version += 1
    if not path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-cache")
    elif getattr(request.state, "user", None) is not None:
        response.headers["X-Hub-Version"] = deploy.running()["commit"] or ""     # open pages notice an update by this
    return response


def _after_change(hub: "Hub", path: str) -> None:
    parts = path.split("/")
    segment = parts[2] if len(parts) > 2 else ""
    if segment == "schedules" or segment == "irrigation":
        hub.schedule_cache.invalidate_all()
    elif segment in ("devices", "rooms", "scenes", "admin", "auth"):
        pass  # handled by the route itself, or not device data
    else:
        brand = PATH_BRAND.get(segment, segment)
        if brand in hub._by_brand:
            hub.invalidate_brand(brand)


app.add_middleware(GZipMiddleware, minimum_size=1024)


@app.exception_handler(HubError)
async def hub_error(_: Request, exc: HubError):
    return JSONResponse({"detail": exc.message}, status_code=exc.status)


@app.exception_handler(RequestValidationError)
async def validation_error(_: Request, exc: RequestValidationError):
    """Say what's wrong without sending the rejected value back: it may be a password or key."""
    errors = [{"loc": list(e.get("loc", [])), "msg": e.get("msg", "Invalid value"), "type": e.get("type")} for e in exc.errors()]
    return JSONResponse({"detail": errors}, status_code=422)


@app.exception_handler(sqlite3.IntegrityError)
async def integrity_error(_: Request, exc: sqlite3.IntegrityError):
    return JSONResponse({"detail": "A room with that name already exists"}, status_code=409)


# Health and status
@app.get("/api/health")
async def health():
    return {"ok": True}


@app.get("/api/version")
async def version(request: Request):
    """The version answering right now: `state` is "trying" while an update is tried in a copy beside it, "switching",
    "checking" just after a switch (it goes back by itself if it stops), or "live"."""
    job = hub_of(request).updater.job or {}
    state = {"running": "trying", "restarting": "switching"}.get(job.get("state")) or ("checking" if deploy.pending() else "live")
    return {**deploy.running(), "state": state}


@app.get("/api/version/notes")
async def version_notes(request: Request):
    return {"live": await version(request), **await hub_of(request).updater.version_notes(deploy.running()["commit"])}


@app.get("/api/status")
async def status(request: Request):
    hub = hub_of(request)
    brands = await asyncio.gather(*(a.status() for a in hub.adapters))
    return {
        **{a.brand: s for a, s in zip(hub.adapters, brands)},
        "claude": {"connected": bool(hub.secrets.get("anthropic_api_key"))},
        "chat": {"provider": hub.chat.provider(), "gemini": bool((hub.secrets.get("gemini") or {}).get("api_key")),
                 "openai": bool((hub.secrets.get("openai") or {}).get("api_key")),
                 "model": (hub.secrets.get("gemini") or {}).get("model") or GEMINI_MODEL,
                 "choice": (hub.secrets.get("chat") or {}).get("provider"), **hub.chat.choices(),
                 "photo_model": hub.secrets.get("photo_model") or PHOTO_MODELS[-1]},
        "user": (request.state.user or {}).get("email"),
    }


# Devices
@app.get("/api/devices")
async def list_devices(request: Request, fresh: bool = False):
    hub = hub_of(request)
    devices, errors = await hub.devices(fresh=fresh)
    return {"devices": devices, "rooms": hub.store.rooms(), "favorites": hub.store.favorites(), "errors": errors}


@app.post("/api/devices/{device_id}/state")
async def set_device_state(request: Request, device_id: str, state: StateIn):
    if state.locked is False and not (request.state.user or {}).get("email"):
        # Scripts with the API token (e.g. Siri Shortcuts) may lock, never unlock.
        raise HubError(403, "Unlocking needs you to be signed in with Google or Face ID.")
    await hub_of(request).set_state(device_id, state)
    return {"ok": True}


@app.patch("/api/devices/{device_id}")
async def patch_device(request: Request, device_id: str, patch: DevicePatch):
    hub = hub_of(request)
    if "name" in patch.model_fields_set and patch.name:
        await hub.rename_device(device_id, patch.name)
    if "room_id" in patch.model_fields_set:
        if patch.room_id is not None and hub.store.room(patch.room_id) is None:
            raise HubError(404, "Unknown room")
        hub.store.set_device_room(device_id, patch.room_id)
    if patch.favorite is not None:
        hub.store.set_favorite(device_id, patch.favorite)
    if "room_id" in patch.model_fields_set and device_id.startswith("ha:"):
        return {"ok": True, "sent": await hub.rooms_out.send([device_id])}
    return {"ok": True}


# "All off" on Home's Lights and Media pages. Only these kinds: never locks, thermostats, pumps or appliances.
OFF_GROUPS = {"lights": ("light", "dimmer"), "media": ("speaker", "tv")}


@app.post("/api/groups/{group}/off")
async def group_off(request: Request, group: str):
    if group not in OFF_GROUPS:
        raise HubError(404, "Unknown group")
    hub = hub_of(request)
    devices, _ = await hub.devices()
    targets = [d.id for d in devices if d.kind in OFF_GROUPS[group] and not d.group and d.online and "onoff" in d.capabilities
               and (d.playing if d.kind == "speaker" else d.on)]
    results = await asyncio.gather(*(hub.set_state(i, StateIn(on=False)) for i in targets), return_exceptions=True)
    failed = [i for i, r in zip(targets, results) if isinstance(r, BaseException)]
    return {"ok": not failed, "off": [i for i in targets if i not in failed], "failed": failed}


# Rooms
class RoomIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)


@app.get("/api/rooms")
async def list_rooms(request: Request):
    return hub_of(request).store.rooms()


@app.post("/api/rooms")
async def add_room(request: Request, room: RoomIn):
    return hub_of(request).store.add_room(room.name)


@app.patch("/api/rooms/{room_id}")
async def rename_room(request: Request, room_id: int, room: RoomIn):
    store = hub_of(request).store
    if store.room(room_id) is None:
        raise HubError(404, "Unknown room")
    store.rename_room(room_id, room.name)
    return {"ok": True}


# The hub's rooms in Home Assistant (areas) and the Hue app
class RoomsSendIn(BaseModel):
    ha: list[str] = Field(default=[], max_length=1000)
    hue: list[str] = Field(default=[], max_length=1000)


@app.get("/api/rooms/out")
async def rooms_out(request: Request):
    hub = hub_of(request)
    await hub.devices()
    return await hub.rooms_out.differences()


@app.post("/api/rooms/out")
async def rooms_out_send(request: Request, body: RoomsSendIn):
    out = hub_of(request).rooms_out
    parts = [await out.send(ids, (app_,)) for ids, app_ in ((body.ha, "Home Assistant"), (body.hue, "Hue")) if ids]
    return {"sent": {k: v for p in parts for k, v in p["sent"].items()}, "failed": [f for p in parts for f in p["failed"]],
            "undo": [p["undo"] for p in parts if p["undo"]]}


@app.post("/api/rooms/out/keep")
async def rooms_out_keep(request: Request):
    hub_of(request).rooms_out.keep()
    return {"ok": True}


@app.post("/api/rooms/out/{undo_id}/undo")
async def rooms_out_undo(request: Request, undo_id: str):
    await hub_of(request).rooms_out.undo(undo_id)
    return {"ok": True}


@app.post("/api/rooms/suggest")
async def suggest_rooms(request: Request):
    """A plan putting every device without a room into one, from its name; new rooms are created on apply."""
    from .rooms import suggest
    hub = hub_of(request)
    devices, _ = await hub.devices()
    moves, unsure = suggest([{"id": d.id, "name": d.name, "kind": d.kind, "room_id": d.room_id} for d in devices
                             if not d.group and d.kind != "meter"],
                            hub.store.rooms())
    if not moves:
        return {"plan": None, "unsure": unsure}
    plan = await hub.chat._make_plan({"summary": "Put devices into rooms",
                                      "changes": [{"type": "move", **m} for m in moves]})
    new = {m["device_id"]: m["new"] for m in moves}
    for c in plan["changes"]:
        c["new_room"] = new.get(c["device_id"], False)
    return {"plan": plan, "unsure": unsure, "rooms": [r["name"] for r in hub.store.rooms()]}


@app.delete("/api/rooms/{room_id}")
async def delete_room(request: Request, room_id: int):
    hub_of(request).store.delete_room(room_id)
    return {"ok": True}


@app.post("/api/rooms/{room_id}/state")
async def set_room_state(request: Request, room_id: int, state: StateIn):
    hub = hub_of(request)
    # Locks and blinds are never part of "All on / All off" (turning the lights off shouldn't close the blinds),
    # and "All on" doesn't start the music.
    # A speaker group reaches into other rooms, so a room never switches one.
    skip = {d.id for d in hub.last_devices.values() if d.group or d.kind in ("blind", "lock") or (state.on and d.kind == "speaker")}
    targets = [d for d, r in hub.store.room_map().items()
               if r == room_id and d not in skip]
    results = await asyncio.gather(
        *(hub.set_state(d, state) for d in targets), return_exceptions=True
    )
    failed = [d for d, r in zip(targets, results) if isinstance(r, BaseException)]
    return {"ok": not failed, "failed": failed}


# Scenes
@app.get("/api/scenes")
async def list_scenes(request: Request, fresh: bool = False):
    cache = hub_of(request).scene_cache
    return await (cache.refresh() if fresh else cache.get())


@app.post("/api/scenes/{scene_id}/activate")
async def activate_scene(request: Request, scene_id: str, dynamic: bool = Body(False, embed=True)):
    hub = hub_of(request)
    await hub.adapter_for(scene_id).activate_scene(scene_id, dynamic)
    hub.scene_cache.invalidate_all()
    hub.refresh_brand_soon(hub.adapter_for(scene_id).brand)
    return {"ok": True}


# Schedules
@app.get("/api/schedules")
async def list_schedules(request: Request, fresh: bool = False):
    schedules, errors = await hub_of(request).named_schedules(fresh)
    from datetime import date
    hub = hub_of(request)
    brands = {d.brand for d in hub.last_devices.values()}
    kasa = next((a.missing for a in hub.schedule_sources if a.brand == "kasa_rules"), 0)
    return {"schedules": schedules, "errors": errors, "own_app_only": [label for b, label in OWN_APP_ONLY.items() if b in brands],
            "kasa_missing": kasa, "sun": {k: local_clock(k, 0, date.today(), hub.secrets.get("location")) for k in ("sunrise", "sunset")}}


@app.post("/api/schedules")
async def create_schedule(request: Request, spec: ScheduleIn):
    """Create the schedule natively in each brand: one rule per device."""
    return {"created": await hub_of(request).create_schedules(spec)}


class EnabledIn(BaseModel):
    enabled: bool


@app.get("/api/devices/{device_id}/favorites")
async def device_favorites(request: Request, device_id: str):
    """Sonos favorites a speaker can play (empty for other devices)."""
    adapter = hub_of(request).adapter_for(device_id)
    return await adapter.favorites(device_id) if hasattr(adapter, "favorites") else []


@app.patch("/api/schedules/{schedule_id}")
async def toggle_schedule(request: Request, schedule_id: str, body: EnabledIn):
    await hub_of(request).adapter_for(schedule_id).set_schedule_enabled(schedule_id, body.enabled)
    return {"ok": True}


@app.put("/api/schedules/{schedule_id}")
async def update_schedule(request: Request, schedule_id: str, spec: ScheduleEdit):
    """Change a schedule where it lives. Fields that place can't change are ignored (see each schedule's "edit")."""
    hub = hub_of(request)
    for device_id in spec.device_ids:
        d = hub.last_devices.get(device_id)
        if d is not None and (d.kind == "lock" or spec.action.position is not None and d.kind != "blind"):
            raise HubError(400, "Locks can't be scheduled." if d.kind == "lock" else f"{d.name} isn't a blind, so it has no position.")
    await hub.adapter_for(schedule_id).update_schedule(schedule_id, spec)
    return {"ok": True}


@app.delete("/api/schedules/{schedule_id}")
async def delete_schedule(request: Request, schedule_id: str):
    await hub_of(request).adapter_for(schedule_id).delete_schedule(schedule_id)
    return {"ok": True}


# Sign-in
def _origin(request: Request) -> str:
    return hub_of(request).auth.check_origin(request.headers.get("origin"))


def _signed_in(request: Request, email: str, method: str) -> JSONResponse:
    hub = hub_of(request)
    token = hub.auth.create_session(email, method)
    response = JSONResponse({"ok": True, "email": email})
    response.set_cookie(
        SESSION_COOKIE, token, max_age=hub.auth.session_seconds, path="/",
        httponly=True, samesite="strict", secure=_origin(request).startswith("https://"),
    )
    return response


def _email(request: Request) -> str:
    user = request.state.user or {}
    if not user.get("email"):
        raise HubError(403, "Sign in with Google or Face ID first.")
    return user["email"]


@app.get("/api/auth/me")
async def auth_me(request: Request):
    hub = hub_of(request)
    user = request.state.user
    email = (user or {}).get("email")
    return {
        "signed_in": bool(user),
        "email": email,
        "method": (user or {}).get("method"),
        "google": bool(hub.auth.config.get("google_client_id")),
        "passkeys": len(hub.auth.passkeys(email)) if email else 0,
    }


@app.post("/api/auth/google/start")
async def google_start(request: Request):
    return {"url": hub_of(request).auth.google_start(_origin(request))}


class GoogleIn(BaseModel):
    id_token: str = Field(min_length=20, max_length=8192)
    state: str = Field(min_length=8, max_length=64)


@app.post("/api/auth/google")
async def google_finish(request: Request, body: GoogleIn):
    email = await hub_of(request).auth.google_finish(_origin(request), body.id_token, body.state)
    return _signed_in(request, email, "google")


class PasskeyIn(BaseModel):
    challenge_id: str = Field(max_length=64)
    credential: dict
    label: str = Field("", max_length=40)


@app.post("/api/auth/passkey/login/options")
async def passkey_login_options(request: Request):
    return hub_of(request).auth.login_options(_origin(request))


@app.post("/api/auth/passkey/login")
async def passkey_login(request: Request, body: PasskeyIn):
    email = hub_of(request).auth.login_finish(_origin(request), body.challenge_id, body.credential)
    return _signed_in(request, email, "passkey")


@app.post("/api/auth/passkey/register/options")
async def passkey_register_options(request: Request):
    return hub_of(request).auth.register_options(_email(request), _origin(request))


@app.post("/api/auth/passkey/register")
async def passkey_register(request: Request, body: PasskeyIn):
    hub_of(request).auth.register_finish(
        _email(request), _origin(request), body.challenge_id, body.credential, body.label
    )
    return {"ok": True}


@app.get("/api/auth/passkeys")
async def list_passkeys(request: Request):
    return hub_of(request).auth.passkeys(_email(request))


@app.delete("/api/auth/passkeys/{passkey_id}")
async def delete_passkey(request: Request, passkey_id: str):
    hub_of(request).auth.delete_passkey(_email(request), passkey_id)
    return {"ok": True}


class AppCodeIn(BaseModel):
    code_challenge: str


class AppTokenIn(BaseModel):
    code: str = Field(max_length=64)
    code_verifier: str = Field(min_length=43, max_length=128)
    label: str = Field("iPhone app", max_length=60)


@app.post("/api/auth/app/code")
async def app_code(request: Request, body: AppCodeIn):
    """Signed-in web page -> one-time code for the iPhone app's smarthome:// callback."""
    code = hub_of(request).auth.app_code(_email(request), body.code_challenge)
    return {"redirect": f"{Auth.APP_REDIRECT}?code={code}"}


@app.post("/api/auth/app/token")
async def app_token(request: Request, body: AppTokenIn):
    token, email = hub_of(request).auth.app_token(body.code, body.code_verifier, body.label)
    return {"token": token, "email": email}


@app.get("/api/auth/apps")
async def list_app_tokens(request: Request):
    return hub_of(request).auth.app_tokens(_email(request))


@app.delete("/api/auth/apps/{token_id}")
async def revoke_app_token(request: Request, token_id: str):
    hub_of(request).auth.revoke_app_token(_email(request), token_id)
    return {"ok": True}


@app.post("/api/auth/logout")
async def logout(request: Request):
    hub_of(request).auth.end_session(request.cookies.get(SESSION_COOKIE))
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


# Brand accounts. Keys are saved in ~/.smarthome/secrets.json and never sent back.
# Pasted keys often carry spaces, line breaks, quotes or invisible characters (from email, Notes or a PDF),
# so keys are cleaned first and then checked with a message that says what's wrong.
_KEY_JUNK = re.compile(r"[\s\u00a0\u200b-\u200f\u2028\u2029\u2060\ufeff\"'`<>]")
_KEY_CHARS = re.compile(r"^[A-Za-z0-9._\-]+$")


def clean_key(value):
    if value is None:
        return None
    key = _KEY_JUNK.sub("", str(value))
    key = re.sub(r"^(?:Bearer|bearer|BEARER)(?=[A-Za-z0-9])", "", key)
    for prefix in ("api_key=", "API_KEY=", "GEMINI_API_KEY=", "OPENAI_API_KEY=", "ANTHROPIC_API_KEY=", "GOVEE_API_KEY="):
        if key.startswith(prefix):
            key = key[len(prefix):]
    return key


def check_key(key: str, name: str, where: str, *, prefix: str | None = None, min_len: int = 20, max_len: int = 300) -> str:
    """Raise a plain-language error for a key that can't be right."""
    if not key:
        raise ValueError(f"Paste your {name} first.")
    if key.startswith("sk-ant-") and prefix != "sk-ant-":
        raise ValueError("That's an Anthropic (Claude) key. Add it under Settings → Photo analysis instead.")
    if key.startswith("AIza") and name != "Gemini key":
        raise ValueError("That's a Google Gemini key. Add it with “Add Gemini” instead.")
    if prefix and not key.startswith(prefix):
        raise ValueError(f"A {name} starts with “{prefix}”. Copy it again from {where}.")
    if not _KEY_CHARS.match(key):
        raise ValueError(f"That {name} has characters keys don't use. Copy it again from {where}.")
    if len(key) < min_len:
        raise ValueError(f"That {name} is too short ({len(key)} characters); part of it may be missing. Copy it again from {where}.")
    if len(key) > max_len:
        raise ValueError(f"That's longer than a {name}. Paste only the key, from {where}.")
    return key


class GoveeKeyIn(BaseModel):
    api_key: str

    @field_validator("api_key", mode="before")
    @classmethod
    def _key(cls, v):
        return check_key(clean_key(v), "Govee API key", "the email Govee sent", min_len=20, max_len=128)


@app.post("/api/govee/account")
async def connect_govee(request: Request, body: GoveeKeyIn):
    return await hub_of(request).govee.connect_account(body.api_key)


@app.delete("/api/govee/account")
async def disconnect_govee(request: Request):
    await hub_of(request).govee.disconnect_account()
    return {"ok": True}


class ThinQIn(BaseModel):
    token: str = Field(min_length=20, max_length=512, pattern=r"^[A-Za-z0-9._~+/=-]+$")
    country: str = Field("US", pattern=r"^[A-Za-z]{2}$")


@app.post("/api/thinq/account")
async def connect_thinq(request: Request, body: ThinQIn):
    return await hub_of(request).thinq.connect(body.token, body.country)


@app.delete("/api/thinq/account")
async def disconnect_thinq(request: Request):
    await hub_of(request).thinq.disconnect()
    return {"ok": True}


class EmailIn(BaseModel):
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+$")
    country: str = Field("US", pattern=r"^[A-Za-z]{2}$")


class CodeIn(BaseModel):
    code: str = Field(min_length=4, max_length=10, pattern=r"^\d+$")
    password: str = Field(min_length=1, max_length=200)


@app.post("/api/dyson/code")
async def dyson_send_code(request: Request, body: EmailIn):
    return await hub_of(request).dyson.send_code(body.email, body.country)


@app.post("/api/dyson/account")
async def dyson_verify(request: Request, body: CodeIn):
    return await hub_of(request).dyson.verify_code(body.code, body.password)


class DysonStickerIn(BaseModel):
    ssid: str = Field(min_length=8, max_length=64)
    wifi_password: str = Field(min_length=6, max_length=100)
    name: str = Field("", max_length=32)


@app.post("/api/dyson/sticker")
async def dyson_sticker(request: Request, body: DysonStickerIn):
    return await hub_of(request).dyson.add_from_sticker(body.ssid, body.wifi_password, body.name)


@app.delete("/api/dyson/account")
async def dyson_disconnect(request: Request):
    await hub_of(request).dyson.disconnect()
    return {"ok": True}


class LoginIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=200)
    country: str = Field("US", pattern=r"^[A-Za-z]{2}$")


class UserPassIn(BaseModel):
    username: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=200)


@app.post("/api/smt/account")
async def smt_connect(request: Request, body: UserPassIn):
    return await hub_of(request).smt.connect(body.username, body.password)


@app.delete("/api/smt/account")
async def smt_disconnect(request: Request):
    await hub_of(request).smt.disconnect()
    return {"ok": True}


@app.post("/api/water/account")
async def water_connect(request: Request, body: UserPassIn):
    return await hub_of(request).water.connect(body.username, body.password)


class AtmosIn(BaseModel):
    username: str = Field(min_length=3, max_length=200)
    password: str = Field(min_length=1, max_length=200)
    account: str | None = Field(None, pattern=r"^\d{6,20}$")


@app.post("/api/atmos/account")
async def atmos_connect(request: Request, body: AtmosIn):
    hub = hub_of(request)
    out = await hub.atmos.connect(body.username, body.password, body.account)

    async def backfill():   # about two years of daily gas, a period every couple of seconds
        try:
            hub.gas.put(await hub.atmos.daily(back=30))
            hub.data_version += 1
        except HubError as exc:
            log.warning("Atmos Energy history: %s", exc.message)
    asyncio.create_task(backfill())
    return out


@app.delete("/api/atmos/account")
async def atmos_disconnect(request: Request):
    await hub_of(request).atmos.disconnect()
    return {"ok": True}


class LevitonIn(BaseModel):
    email: str = Field(min_length=3, max_length=200)
    password: str = Field(min_length=1, max_length=200)
    code: str | None = Field(None, max_length=12)


@app.post("/api/leviton/account")
async def leviton_connect(request: Request, body: LevitonIn):
    hub = hub_of(request)
    out = await hub.leviton.connect(body.email, body.password, body.code)

    async def backfill():   # about two months of daily kWh, a week a second
        try:
            hub.leviton_store.put(await hub.leviton.daily(weeks=9))
            hub.data_version += 1
        except HubError as exc:
            hub.leviton.error = exc.message
            log.warning("Leviton energy history: %s", exc.message)
    asyncio.create_task(backfill())
    return out


@app.delete("/api/leviton/account")
async def leviton_disconnect(request: Request):
    await hub_of(request).leviton.disconnect()
    return {"ok": True}


class LevitonTokenIn(BaseModel):
    token: str = Field(min_length=8, max_length=4000)


@app.post("/api/leviton/token")
async def leviton_token(request: Request, body: LevitonTokenIn):
    await hub_of(request).leviton.save_token(body.token)
    return {"ok": True}


@app.delete("/api/leviton/token")
async def leviton_token_remove(request: Request):
    hub_of(request).secrets.set("leviton_token", None)
    return {"ok": True}


async def leviton_view(hub, refresh: bool = True, per=None) -> dict | None:
    from datetime import date, datetime
    lev = hub.leviton
    if not lev.active:
        return None
    if refresh and lev.stale() and hub.sync.leader():
        try:
            hub.leviton_store.put(await lev.daily(weeks=hub.leviton_store.weeks_needed(date.today())))
        except HubError as exc:
            lev.error = exc.message
    devices = list(hub.last_devices.values())
    ids = leviton_match(lev.switches, devices)
    cents = average_cents(hub, datetime.now())
    past = per is not None and per.past
    out = leviton_summary(hub.leviton_store, lev.switches, {} if past else lev.today, ids, per.last if per else date.today(),
                          cents, per.days if per else 30, hub.energy.watts())
    return {**out, "error": lev.error}


@app.get("/api/leviton")
async def leviton_energy(request: Request):
    return await leviton_view(hub_of(request)) or {"connected": False}


@app.get("/api/leviton/raw")
async def leviton_raw(request: Request):
    """What Leviton's energy answers look like (keys, list lengths, first reading), to check the parsing."""
    from .adapters.leviton_adapter import shape
    _email(request)
    lev = hub_of(request).leviton
    return {"switches": lev.switches, "answers": {k: shape(v) for k, v in lev.last_raw.items()}}


@app.get("/api/home")
async def home_glance(request: Request):
    """The top of the Home tab: things that need attention and yesterday's numbers. Cheap reads only."""
    from datetime import date, datetime, timedelta
    hub = hub_of(request)
    today = date.today()
    alerts: list[dict] = []
    readings: list[dict] = []
    if ran := hub.winter(alert=True)["alert"]:
        alerts.append({"level": "serious", "title": ran["title"], "text": ran["text"], "go": "insights:water"})
    if hub.backups.health().get("overdue"):
        alerts.append({"level": "warning", "title": "Backup hasn't run", "text": "No good backup to S3 lately.", "go": "settings:backup"})
    # HVAC filter: thermostats recorded, and no filter change in 60 days
    if hub.hvac.samples(datetime.now() - timedelta(days=2)):
        last = max((m["at"][:10] for m in hub.hvac.maintenance() if m["action"] == "filter"), default=None)
        if last is None or (today - date.fromisoformat(last)).days > 60:
            alerts.append({"level": "warning", "title": "Air filter due",
                           "text": "No filter change logged yet." if last is None else f"Last changed {last}.", "go": "insights:hvac"})
    # gas: warnings from the Gas view
    if hub.gas.count():
        g = build_gas(hub.gas.rows(today - timedelta(days=400)), {}, {}, 28, today)
        for r in g["recommendations"]:
            if r["level"] == "warning":
                alerts.append({"level": "warning", "title": r["title"], "text": r["text"], "go": "insights:gas"})
                break
        if g["series"]:
            last = g["series"][-1]
            readings.append({"label": "Gas", "value": f"{last['ccf']:g} CCF", "sub": _day_label(last["day"], today), "go": "insights:gas"})
    # electricity: the last full day from the meter, with its cost
    row = hub.store.db.execute("SELECT substr(slot,1,10) d, SUM(kwh), COUNT(*) FROM energy_interval "
                               "GROUP BY d HAVING COUNT(*) >= 90 ORDER BY d DESC LIMIT 1").fetchone()
    if row:
        day, kwh = row[0], row[1]
        cost = 0.0
        for (slot, k) in hub.store.db.execute("SELECT slot, kwh FROM energy_interval WHERE slot LIKE ?", (day + "%",)):
            price = electricity_price(hub, datetime.fromisoformat(slot))
            if price is None:
                cost = None
                break
            cost += k * price[0] / 100 + price[1] / 4
        readings.append({"label": "Electricity", "value": f"{kwh:.0f} kWh",
                         "sub": _day_label(day, today) + (f" · ${cost:.2f}" if cost is not None else ""), "go": "insights:energy"})
    water = hub.history.water_daily(today - timedelta(days=3))
    if water:
        day = max(water)
        readings.append({"label": "Water", "value": f"{water[day]:.0f} gal", "sub": _day_label(day, today), "go": "insights:water"})
    else:   # only hourly so far: the last 24 hours we have
        hourly = hub.history.water_hourly(today - timedelta(days=2))
        if hourly:
            last = max(hourly)
            cut = (datetime.fromisoformat(last) - timedelta(hours=23)).strftime("%Y-%m-%dT%H")
            readings.append({"label": "Water", "value": f"{sum(g for h, g in hourly.items() if h >= cut):.0f} gal",
                             "sub": "24 h to " + datetime.fromisoformat(last).strftime("%-I %p").lower(), "go": "insights:water"})
    w = hub.history.weather(today).get(today.isoformat())
    if w and w.get("tmax_f") is not None:
        readings.insert(0, {"label": "Outside", "value": f"{w['tmax_f']:.0f}°", "sub": "high today" + (f" · {w['rain_in']:.2f} in rain" if w.get("rain_in") else "")})
    differ = hub.rooms_out.reminder()
    if differ:
        alerts.append({"level": "warning", "title": f"{differ} room change{'s' if differ > 1 else ''} to send",
                       "text": "Home Assistant or Hue has these devices in another room.", "do": "rooms-out"})
    return {"alerts": alerts, "readings": readings}


@app.get("/api/now")
async def now_view(request: Request, days: int = 1, end: str | None = None):
    """The Now tab's meters: the latest day of electricity (15-minute), the last 24 hours of water we have, two
    weeks of gas, and today's heating and cooling time. Devices themselves come from /api/devices."""
    from datetime import date, datetime, timedelta
    from .hvac import daily as hvac_daily, runs as hvac_runs
    hub = hub_of(request)
    per = Period(days, end)
    if per.past or per.days > 1:
        return _meters_between(hub, per)
    today = date.today()
    out: dict = {}
    last = hub.store.db.execute("SELECT MAX(slot) FROM energy_interval").fetchone()[0]
    if last:
        end = datetime.fromisoformat(last)
        start = end - timedelta(hours=24) + timedelta(minutes=15)
        rows = hub.store.db.execute("SELECT slot, kwh FROM energy_interval WHERE slot >= ? ORDER BY slot",
                                    (start.strftime("%Y-%m-%dT%H:%M"),)).fetchall()
        hours: dict[str, float] = {}
        for slot, kwh in rows:
            hours[slot[:13]] = hours.get(slot[:13], 0.0) + kwh
        peak = max(rows, key=lambda r: r[1]) if rows else None
        out["electricity"] = {"through": last, "hours": [{"t": h, "v": round(v, 3)} for h, v in hours.items()],
                              "total": round(sum(r[1] for r in rows), 1), "peak_kw": round(peak[1] * 4, 2) if peak else None,
                              "peak_at": peak[0] if peak else None, "label": _day_label(last[:10], today)}
    water = hub.history.water_hourly(today - timedelta(days=3))
    if water:
        lasth = max(water)
        cut = (datetime.fromisoformat(lasth) - timedelta(hours=23)).strftime("%Y-%m-%dT%H")
        hrs = sorted((h, g) for h, g in water.items() if h >= cut)
        out["water"] = {"through": lasth, "hours": [{"t": h, "v": round(g, 1)} for h, g in hrs], "total": round(sum(g for _, g in hrs)),
                        "label": _day_label(lasth[:10], today)}
    if hub.gas.count():
        rows = [r for r in hub.gas.rows(today - timedelta(days=14))]
        rows, _ = plausible(rows)
        out["gas"] = {"days": [{"t": r["day"], "v": r["ccf"], "temp": r["avg_temp_f"]} for r in rows],
                      "through": rows[-1]["day"] if rows else None}
    since = datetime.combine(today, datetime.min.time())
    samples = hub.hvac.samples(since)
    if samples:
        tariff = tariff_of(hub)
        run_list = hvac_runs(samples, (int(tariff.get("free_start", 20)), int(tariff.get("free_end", 4))))
        out["hvac_today"] = [{"device_id": dev, "heat_min": round(sum(r["heat_min"] for r in rows)),
                              "cool_min": round(sum(r["cool_min"] for r in rows))}
                             for dev, rows in hvac_daily(run_list, samples, {}).items()]
    out["leviton"] = await leviton_view(hub)
    return out


def _meters_between(hub, per) -> dict:
    """The Now tab's meters for chosen dates: by hour for one day, by day for more."""
    from datetime import datetime
    from .hvac import daily as hvac_daily, runs as hvac_runs
    first, last = per.first.isoformat(), per.last.isoformat()
    size = 13 if per.days == 1 else 10
    out: dict = {"range": {"first": first, "last": last, "days": per.days}}

    def points(rows, digits: int) -> list[dict]:
        total: dict[str, float] = {}
        for t, v in rows:
            if first <= t[:10] <= last:
                total[t[:size]] = total.get(t[:size], 0.0) + v
        return [{"t": t, "v": round(v, digits)} for t, v in sorted(total.items())]

    slots = hub.energy.intervals(per.first)
    inside = {t: v for t, v in slots.items() if t[:10] <= last}
    if inside:
        peak = max(inside, key=inside.get)
        pts = points(inside.items(), 3)
        out["electricity"] = {"hours": pts, "total": round(sum(p["v"] for p in pts), 1), "through": max(inside),
                              "peak_kw": round(inside[peak] * 4, 2), "peak_at": peak}
    water = points((hub.history.water_hourly(per.first) if size == 13 else hub.history.water_daily(per.first)).items(), 1)
    if water:
        out["water"] = {"hours": water, "total": round(sum(p["v"] for p in water)), "through": water[-1]["t"]}
    gas, _ = plausible(hub.gas.rows(per.first))
    gas = [r for r in gas if r["day"] <= last]
    if gas:
        out["gas"] = {"days": [{"t": r["day"], "v": r["ccf"]} for r in gas], "total": round(sum(r["ccf"] for r in gas), 1), "through": gas[-1]["day"]}
    samples = per.store(hub.hvac).samples(datetime.combine(per.first, datetime.min.time()))
    if samples:
        tariff = tariff_of(hub)
        run_list = hvac_runs(samples, (int(tariff.get("free_start", 20)), int(tariff.get("free_end", 4))))
        names = {s["device_id"]: s["name"] for s in samples}
        out["hvac"] = [{"device_id": dev, "name": names[dev], "heat_min": round(sum(r["heat_min"] for r in rows)),
                        "cool_min": round(sum(r["cool_min"] for r in rows))}
                       for dev, rows in hvac_daily(run_list, samples, {}).items()]
    lev = hub.leviton.switches
    switches = hub.leviton_store.home_days(per.first, per.last, leviton_scales(
        lev, leviton_match(lev, list(hub.last_devices.values())), hub.energy.watts()))
    if switches:
        out["switches"] = {"days": [{"t": d, "v": round(v, 2)} for d, v in sorted(switches.items())], "total": round(sum(switches.values()), 1)}
    return out


def _day_label(day: str, today) -> str:
    from datetime import date, timedelta
    d = date.fromisoformat(day)
    return "today" if d == today else "yesterday" if d == today - timedelta(days=1) else d.strftime("%a %-d %b")


@app.get("/api/gas")
async def gas_insights(request: Request, days: int = 28, end: str | None = None):
    from datetime import timedelta
    from .hvac import daily as hvac_daily, runs as hvac_runs
    hub = hub_of(request)
    per = Period(days, end)
    since, hvac_store = per.now - timedelta(days=per.days + 1), per.store(hub.hvac)
    tariff = tariff_of(hub)
    samples = hvac_store.samples(since)
    run_list = hvac_runs(samples, (int(tariff.get("free_start", 20)), int(tariff.get("free_end", 4))))
    heat: dict[str, float] = {}
    for rows in hvac_daily(run_list, samples, {}).values():
        for r in rows:
            heat[r["day"]] = heat.get(r["day"], 0.0) + r["heat_min"]
    data = build_gas(per.store(hub.gas).rows(), _tmean(hub, 800), heat, per.days, per.today)
    return {**data, "connected": hub.atmos.active, "error": hub.atmos.error}


@app.delete("/api/water/account")
async def water_disconnect(request: Request):
    await hub_of(request).water.disconnect()
    return {"ok": True}


class RainBirdIn(BaseModel):
    host: str = Field(pattern=r"^\d{1,3}(\.\d{1,3}){3}$")
    password: str = Field(min_length=1, max_length=100)


@app.post("/api/rainbird/account")
async def rainbird_connect(request: Request, body: RainBirdIn):
    return await hub_of(request).rainbird.connect(body.host, body.password)


class RainBirdTestIn(BaseModel):
    host: str | None = Field(None, pattern=r"^\d{1,3}(\.\d{1,3}){3}$")
    password: str | None = Field(None, max_length=100)


@app.post("/api/rainbird/test")
async def rainbird_test(request: Request, body: RainBirdTestIn = Body(RainBirdTestIn())):
    """Step-by-step connection test. Uses what's typed, or the saved settings. At most one controller request."""
    rb = hub_of(request).rainbird
    host = body.host or rb.config.get("host")
    if not host:
        raise HubError(400, "Enter the controller's IP address first.")
    password = body.password if body.password is not None else rb.config.get("password", "")
    return {"steps": await rb.diagnose(host, password or "")}


# Ring: email and password, then the code Ring sends
class RingLoginIn(BaseModel):
    email: str = Field("", max_length=254)
    password: str = Field("", max_length=200)
    code: str | None = Field(None, min_length=4, max_length=10, pattern=r"^\d+$")


@app.post("/api/ring/account")
async def ring_connect(request: Request, body: RingLoginIn):
    if not body.code and not (body.email and body.password):
        raise HubError(400, "Enter the Ring email and password.")
    return await hub_of(request).ring.connect(body.email, body.password, body.code)


@app.delete("/api/ring/account")
async def ring_disconnect(request: Request):
    await hub_of(request).ring.disconnect()
    return {"ok": True}


@app.get("/api/ring/{device_id}/events")
async def ring_events(request: Request, device_id: str):
    return {"events": await hub_of(request).ring.history(device_id, limit=30, fresh=True)}


@app.get("/api/ring/{device_id}/snapshot")
async def ring_snapshot(request: Request, device_id: str):
    image = await hub_of(request).ring.snapshot(device_id)
    return Response(image, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


# Nest: Device Access project + OAuth client, then link the Google account
class NestConfigIn(BaseModel):
    project_id: str = Field(min_length=8, max_length=80, pattern=r"^[A-Za-z0-9-]+$")
    client_id: str = Field(min_length=10, max_length=200, pattern=r"^[A-Za-z0-9._-]+$")
    client_secret: str = Field(min_length=8, max_length=200)
    subscription: str | None = Field(default=None, max_length=300,
                                     pattern=r"^(projects/[a-z][a-z0-9-]{4,29}/subscriptions/[A-Za-z][A-Za-z0-9._~%+-]{2,254})?$")


class NestCodeIn(BaseModel):
    code: str = Field(min_length=10, max_length=1000)
    state: str = Field(min_length=10, max_length=100, pattern=r"^nest\.[A-Za-z0-9_-]+$")


@app.put("/api/nest/config")
async def nest_config(request: Request, body: NestConfigIn):
    hub = hub_of(request)
    hub.nest.configure(body.project_id, body.client_id, body.client_secret, body.subscription)
    return {"url": hub.nest.link_url(_origin(request))}


@app.post("/api/nest/link")
async def nest_link(request: Request):
    return {"url": hub_of(request).nest.link_url(_origin(request))}


@app.post("/api/nest/code")
async def nest_code(request: Request, body: NestCodeIn):
    return await hub_of(request).nest.finish_link(_origin(request), body.code, body.state)


@app.get("/api/nest/events")
async def nest_events(request: Request, limit: int = 50):
    return {"events": hub_of(request).nest.recent_events(max(1, min(limit, 200)))}


@app.delete("/api/nest/account")
async def nest_disconnect(request: Request):
    await hub_of(request).nest.disconnect()
    return {"ok": True}


# Lennox iComfort: account email and password, or the thermostat's IP address for a local connection
class LennoxIn(BaseModel):
    email: str = Field("", max_length=254)
    password: str = Field("", max_length=200)
    ip: str | None = Field(None, pattern=r"^(\d{1,3}\.){3}\d{1,3}$")


@app.post("/api/lennox/account")
async def lennox_connect(request: Request, body: LennoxIn):
    return await hub_of(request).lennox.connect(body.email, body.password, body.ip)


@app.delete("/api/lennox/account")
async def lennox_disconnect(request: Request):
    await hub_of(request).lennox.disconnect()
    return {"ok": True}


# Chat: plain-language control, and plans for names, rooms and schedules that apply on a tap
class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    conversation_id: str | None = Field(None, max_length=40)
    mode: Literal["auto", "quick", "thorough"] = "auto"
    model: str | None = Field(None, max_length=120, pattern=r"^((gemini|claude|openai):[a-z0-9.\-]+|local:[A-Za-z0-9.\-_:/]+)$")   # this message only


class PlanApplyIn(BaseModel):
    only: list[int] | None = None     # indexes of the changes to apply; all when omitted
    rooms: dict[int, str] | None = None   # a different room for a "move" change, by index (the person edited it)


@app.post("/api/chat")
async def chat_send(request: Request, body: ChatIn):
    return await hub_of(request).chat.send(body.message, body.conversation_id, body.mode, body.model)


@app.post("/api/chat/plans/{plan_id}/apply")
async def chat_apply(request: Request, plan_id: str, body: PlanApplyIn = Body(PlanApplyIn())):
    return await hub_of(request).chat.apply_plan(plan_id, body.only, body.rooms)


# Local AI: the Macs running Ollama, and the job queue that spreads work across them
class MachineIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    url: str = Field(min_length=4, max_length=120)
    role: Literal["quick", "background", "both"] = "both"
    model: str | None = Field(None, max_length=100, pattern=r"^[A-Za-z0-9.\-_:/]+$")


class JobIn(BaseModel):
    prompt: str = Field(min_length=1, max_length=8000)
    priority: Literal[1, 2, 3] = 1
    model: str | None = Field(None, max_length=100, pattern=r"^[A-Za-z0-9.\-_:/]+$")
    image_b64: str | None = Field(None, max_length=12_000_000)
    label: str | None = Field(None, max_length=120)


@app.get("/api/ai/machines")
async def ai_machines(request: Request, fresh: bool = False):
    hub = hub_of(request)
    machines = await hub.machines.check_all() if fresh else [hub.machines.describe(m) for m in hub.machines.all()]
    return {"machines": machines, "roles": ["quick", "background", "both"]}


# The DeepLens motion camera (deeplens/hubcam.py on the device)
class CameraIn(BaseModel):
    address: str = Field(min_length=4, max_length=120)
    token: str = Field(min_length=24, max_length=128, pattern=r"^[A-Za-z0-9_\-]+$")


@app.get("/api/camera")
async def camera_status(request: Request, important: bool = False, limit: int = 50):
    cam = hub_of(request).camera
    return {"configured": cam.active, "url": cam.config.get("url"), **cam.status,
            "events": cam.events(max(1, min(limit, 200)), important)}


@app.put("/api/camera")
async def camera_connect(request: Request, body: CameraIn):
    _email(request)                      # the hub will call this address
    return await hub_of(request).camera.connect(body.address, body.token)


@app.delete("/api/camera")
async def camera_disconnect(request: Request):
    _email(request)
    hub_of(request).camera.disconnect()
    return {"ok": True}


@app.get("/api/camera/snapshot.jpg")
async def camera_snapshot(request: Request):
    return Response(await hub_of(request).camera.snapshot(), media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/camera/events/{event_id}.jpg")
async def camera_event_image(request: Request, event_id: int):
    path = hub_of(request).camera.image(event_id)
    return Response(path.read_bytes(), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


class PullIn(BaseModel):
    model: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9._\-/:]*$")


@app.get("/api/ai/setup")
async def ai_setup(request: Request):
    """Is Ollama on the hub's Mac, is it running, and how installs and model downloads are going."""
    return await hub_of(request).ollama.local_status()


@app.post("/api/ai/setup/install")
async def ai_setup_install(request: Request):
    """Download the official Ollama app, check Apple's signature and notarisation, install and start it."""
    _email(request)
    return hub_of(request).ollama.start_install()


@app.post("/api/ai/machines/{machine_id}/pull")
async def ai_machine_pull(request: Request, machine_id: str, body: PullIn):
    """Download a model onto that Mac with Ollama's own pull."""
    _email(request)
    hub = hub_of(request)
    m = hub.machines.get(machine_id)
    return hub.ollama.start_pull(m["url"], body.model, m["name"])


@app.post("/api/ai/machines/discover")
async def ai_machines_discover(request: Request, lan: bool = False):
    """Look for Ollama on this Mac, the tailnet and (with lan=1) the home network."""
    _email(request)
    return await hub_of(request).machines.discover(lan=lan)


@app.post("/api/ai/machines")
async def ai_machine_add(request: Request, body: MachineIn):
    _email(request)                      # the hub will make requests to this address: a signed-in person only
    hub = hub_of(request)
    m = await hub.machines.save(body.name, body.url, body.role, body.model)
    hub.jobs.poke()
    return m


@app.put("/api/ai/machines/{machine_id}")
async def ai_machine_update(request: Request, machine_id: str, body: MachineIn):
    _email(request)
    hub = hub_of(request)
    m = await hub.machines.save(body.name, body.url, body.role, body.model, machine_id=machine_id)
    hub.jobs.poke()
    return m


@app.delete("/api/ai/machines/{machine_id}")
async def ai_machine_remove(request: Request, machine_id: str):
    _email(request)
    hub_of(request).machines.remove(machine_id)
    return {"ok": True}


@app.get("/api/ai/jobs")
async def ai_jobs(request: Request, status: str | None = None, limit: int = 100):
    return hub_of(request).jobs.recent(max(1, min(limit, 500)), status)


@app.post("/api/ai/jobs")
async def ai_job_add(request: Request, body: JobIn):
    """Queue a prompt (optionally with a photo). Used by the Test button; cameras and photo checks add their own."""
    hub = hub_of(request)
    payload = {"prompt": body.prompt, **({"image_b64": body.image_b64} if body.image_b64 else {})}
    job_id = hub.jobs.add("image" if body.image_b64 else "prompt", payload, body.priority, body.label or body.prompt[:60], body.model)
    return hub.jobs.get(job_id)


@app.get("/api/ai/jobs/{job_id}")
async def ai_job(request: Request, job_id: int):
    return hub_of(request).jobs.get(job_id)


@app.post("/api/ai/jobs/{job_id}/cancel")
async def ai_job_cancel(request: Request, job_id: int):
    hub_of(request).jobs.cancel(job_id)
    return {"ok": True}


@app.post("/api/ai/jobs/{job_id}/retry")
async def ai_job_retry(request: Request, job_id: int):
    hub_of(request).jobs.retry(job_id)
    return {"ok": True}


# Home Assistant: the device layer, and the move of each brand to it (docs/PLAN-HOME-ASSISTANT.md)
class HaIn(BaseModel):
    url: str = Field(min_length=8, max_length=200, pattern=r"^https?://[^\s/]+(:\d+)?/?$")
    token: str = Field(min_length=20, max_length=600, pattern=r"^[A-Za-z0-9._\-]+$")


@app.put("/api/ha/account")
async def ha_connect(request: Request, body: HaIn):
    return await hub_of(request).ha.connect(body.url, body.token)


@app.delete("/api/ha/account")
async def ha_disconnect(request: Request):
    hub = hub_of(request)
    await hub.ha.disconnect()
    hub.secrets.set("ha_migration", None)
    hub.apply_migration()
    return {"ok": True}


@app.get("/api/migration")
async def migration_report(request: Request):
    hub = hub_of(request)
    if not hub.last_devices:
        await hub.devices()
    rep = migration.report(hub)
    if hub.ha.connected:
        try:
            setup = await hub.ha_setup.overview()
        except HubError as exc:
            setup, rep["setup_error"] = {}, exc.message
        for row in rep["rows"]:
            row["setup"] = setup.get(row["brand"])
    return rep


# Adding integrations to Home Assistant from the hub (hub/ha_setup.py). A signed-in person only: it adds
# connections to HA, and what's typed (sign-ins for HA) goes straight through to HA without being stored.
@app.post("/api/ha/setup/{brand}")
async def ha_setup_start(request: Request, brand: str):
    who = _email(request)
    log.info("%s is setting up %s in Home Assistant", who, brand)
    return await hub_of(request).ha_setup.start(brand)


class FlowIn(BaseModel):
    values: dict[str, Any] = {}


@app.post("/api/ha/flow/{flow_id}")
async def ha_flow_submit(request: Request, flow_id: str, body: FlowIn):
    _email(request)
    return await hub_of(request).ha_setup.submit(flow_id, body.values)


@app.get("/api/ha/flow/{flow_id}")
async def ha_flow_poll(request: Request, flow_id: str):
    _email(request)
    return await hub_of(request).ha_setup.poll(flow_id)


# Home Assistant's Energy dashboard: electricity and water from the hub (hub/ha_energy.py).
@app.get("/api/ha/energy")
async def ha_energy_status(request: Request):
    return hub_of(request).ha_energy.last or {}


@app.post("/api/ha/energy/sync")
async def ha_energy_sync(request: Request):
    _email(request)
    return await hub_of(request).ha_energy.sync()


# Speaker groups made in the Google Home and Alexa apps, as Home Assistant brings them.
@app.get("/api/speaker-groups")
async def speaker_groups(request: Request):
    ha = hub_of(request).ha
    return {"apps": ha.speaker_groups() if ha.active else []}


@app.post("/api/speaker-groups/sync")
async def speaker_groups_sync(request: Request):
    _email(request)
    hub = hub_of(request)
    if not hub.ha.active:
        raise HubError(409, "Connect Home Assistant first: it brings the Google and Alexa speakers.")
    apps = await hub.ha.sync_speaker_groups()
    hub.device_cache.invalidate("ha")
    return {"apps": apps}


# Admin → Home Assistant: start, stop, restart (hub/ha_control.py). A signed-in person only.
@app.get("/api/admin/ha")
async def admin_ha_status(request: Request):
    _email(request)
    return await hub_of(request).ha_control.status()


class HaVmIn(BaseModel):
    name: str | None = Field(None, max_length=100)


@app.put("/api/admin/ha/vm")
async def admin_ha_vm(request: Request, body: HaVmIn):
    _email(request)
    hub_of(request).ha_control.choose(body.name)
    return {"ok": True}


@app.post("/api/admin/ha/{action}")
async def admin_ha_action(request: Request, action: Literal["start", "stop", "restart"]):
    who = _email(request)
    log.warning("%s asked to %s Home Assistant", who, action)
    return await hub_of(request).ha_control.run(action)


@app.delete("/api/ha/flow/{flow_id}")
async def ha_flow_cancel(request: Request, flow_id: str):
    _email(request)
    await hub_of(request).ha_setup.cancel(flow_id)
    return {"ok": True}


class SourceIn(BaseModel):
    source: Literal["hub", "ha"]


@app.put("/api/migration/{brand}")
async def migration_source(request: Request, brand: str, body: SourceIn):
    hub = hub_of(request)
    if brand not in migration.GUIDE or brand in migration.STAYS:
        raise HubError(400, "That brand stays in the hub.")
    if body.source == "ha" and not hub.ha.connected:
        raise HubError(409, "Connect Home Assistant first.")
    if brand in HA_ONLY_BRANDS:
        raise HubError(409, "The hub no longer has its own connection for that brand; it comes from Home Assistant.")
    migration.set_source(hub, brand, body.source)
    return {"ok": True}


@app.post("/api/migration/{brand}/remove")
async def migration_remove(request: Request, brand: str):
    who = _email(request)          # deleting a stored login needs a person, not a script
    hub = hub_of(request)
    if brand not in migration.GUIDE or brand in migration.STAYS:
        raise HubError(400, "That brand stays in the hub.")
    if brand not in hub.ha.moved or not hub.ha.entities_for(brand):
        raise HubError(409, "Switch this brand to Home Assistant, and check its devices there, before removing it from the hub.")
    await migration.remove_from_hub(hub, brand)
    log.warning("%s removed %s from the hub (now in Home Assistant)", who, brand)
    return {"ok": True}


@app.delete("/api/rainbird/account")
async def rainbird_disconnect(request: Request):
    await hub_of(request).rainbird.disconnect()
    return {"ok": True}


class ZoneNameIn(BaseModel):
    name: str | None = Field(None, max_length=24)
    area_sqft: float | None = Field(None, ge=0, le=100000)


@app.put("/api/rainbird/zones/{zone}")
async def rainbird_zone_name(request: Request, zone: int, body: ZoneNameIn):
    rb = hub_of(request).rainbird
    if "name" in body.model_fields_set:
        rb.name_zone(zone, body.name or "")
    if "area_sqft" in body.model_fields_set:
        rb.set_zone_area(zone, body.area_sqft)
    return {"ok": True}


HHMM = r"^([01]\d|2[0-3]):[0-5]\d$"


class ZoneScheduleIn(BaseModel):
    minutes: int = Field(ge=0, le=199)
    starts: list[str] = Field(max_length=6)
    days: list[str] = []


@app.put("/api/rainbird/zones/{zone}/schedule")
async def rainbird_zone_schedule(request: Request, zone: int, body: ZoneScheduleIn):
    import re
    if any(not re.match(HHMM, s) for s in body.starts) or any(d not in DAYS for d in body.days):
        raise HubError(400, "Use HH:MM start times and day names like mon, tue.")
    return await hub_of(request).rainbird.set_zone_schedule(zone, body.minutes, body.starts, body.days)


# Smart watering programs (run by the hub)
class ZoneMinutes(BaseModel):
    zone: int = Field(ge=1, le=64)
    minutes: int = Field(ge=0, le=120)


class ProgramIn(BaseModel):
    name: str = Field("Smart program", min_length=1, max_length=32)
    starts: list[str] = Field(min_length=1, max_length=4)
    days: list[str] = Field(min_length=1)
    zones: list[ZoneMinutes] = Field(min_length=1)
    enabled: bool = True
    smart: bool = True


def _program_dict(body: ProgramIn) -> dict:
    import re
    if any(not re.match(HHMM, s) for s in body.starts) or any(d not in DAYS for d in body.days):
        raise HubError(400, "Use HH:MM start times and day names like mon, tue.")
    return body.model_dump()


@app.get("/api/irrigation/programs")
async def list_programs(request: Request):
    hub = hub_of(request)
    return {"programs": hub.irrigation.programs(), "decisions": hub.irrigation.decisions(), "winter": hub.winter()}


class WinterIn(BaseModel):
    mode: str


@app.put("/api/irrigation/winter")
async def set_winter(request: Request, body: WinterIn):
    if body.mode not in WINTER_MODES:
        raise HubError(400, "Choose auto, on or off.")
    hub = hub_of(request)
    hub.secrets.set("winter_mode", body.mode)
    return hub.winter(alert=True)


@app.post("/api/irrigation/programs")
async def add_program(request: Request, body: ProgramIn):
    return hub_of(request).irrigation.save(_program_dict(body))


@app.put("/api/irrigation/programs/{program_id}")
async def edit_program(request: Request, program_id: int, body: ProgramIn):
    return hub_of(request).irrigation.save(_program_dict(body), program_id)


@app.delete("/api/irrigation/programs/{program_id}")
async def delete_program(request: Request, program_id: int):
    hub_of(request).irrigation.delete(program_id)
    return {"ok": True}


@app.post("/api/irrigation/programs/{program_id}/run")
async def run_program(request: Request, program_id: int, smart: bool = Body(True, embed=True)):
    from datetime import datetime
    hub = hub_of(request)
    program = next((p for p in hub.irrigation.programs() if p["id"] == program_id), None)
    if program is None:
        raise HubError(404, "Unknown program")
    return hub.irrigation.start_program(program, datetime.now(), smart=smart)


# Insights: water, sprinklers and weather together
class LocationIn(BaseModel):
    query: str = Field(min_length=2, max_length=80)


@app.put("/api/location")
async def set_location(request: Request, body: LocationIn):
    hub = hub_of(request)
    location = await weather_api.geocode(body.query)
    hub.secrets.set("location", location)
    report = await hub.collect_once()
    return {**location, "problems": report["problems"]}


@app.post("/api/insights/refresh")
async def refresh_insights(request: Request):
    return await hub_of(request).collect_once()


@app.post("/api/backfill")
async def backfill(request: Request):
    """Fetch water, electricity, weather and sprinkler history now: the last 4 weeks, or further back to where the
    stored data stops."""
    hub = hub_of(request)
    days = max(FIRST_BACKFILL_DAYS, hub.catch_up_days())
    report = await hub.collect_once(days=days)
    hub.data_version += 1
    return {**report, "days": days}


class WattsIn(BaseModel):
    watts: float | None = Field(None, ge=1, le=20000)   # power when on; empty clears it


class FixedLoadIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    type: Literal["freezer", "fridge", "beverage", "wine", "other"]
    kwh_year: float | None = Field(None, ge=10, le=5000)   # from the EnergyGuide label; empty uses a typical figure


@app.post("/api/energy/appliances")
async def add_fixed_load(request: Request, body: FixedLoadIn):
    return {"id": hub_of(request).energy.add_fixed_load(body.name.strip(), body.type, body.kwh_year)}


@app.put("/api/energy/appliances/{load_id}")
async def update_fixed_load(request: Request, load_id: int, body: FixedLoadIn):
    hub_of(request).energy.update_fixed_load(load_id, body.name.strip(), body.type, body.kwh_year)
    return {"ok": True}


@app.delete("/api/energy/appliances/{load_id}")
async def delete_fixed_load(request: Request, load_id: int):
    hub_of(request).energy.delete_fixed_load(load_id)
    return {"ok": True}


@app.get("/api/energy/watts")
async def energy_watts(request: Request):
    return {"watts": hub_of(request).energy.watts()}


@app.put("/api/energy/watts/{device_id}")
async def set_energy_watts(request: Request, device_id: str, body: WattsIn):
    hub = hub_of(request)
    if hub.last_devices and device_id not in hub.last_devices and device_id not in hub.energy.watts():
        raise HubError(404, "Unknown device")
    hub.energy.set_watts(device_id, body.watts)
    return {"ok": True}


@app.get("/api/energy")
async def energy(request: Request, days: int = 28, end: str | None = None):
    from datetime import timedelta
    hub = hub_of(request)
    per = Period(days, end)
    weather = hub.history.weather(per.today - timedelta(days=per.days + 1))
    tmean = {d: w.get("tmean_f") if w.get("tmean_f") is not None else
             ((w["tmax_f"] - 10) if w.get("tmax_f") is not None else None) for d, w in weather.items()}
    return {**build_energy(per.store(hub.energy), tmean, per.days, per.today), "leviton": await leviton_view(hub, refresh=False, per=per)}


DEFAULT_TARIFF = {"free_start": 20, "free_end": 4, "energy_cents": None, "delivery_cents": None, "monthly_fee": None}


def electricity_price(hub, t) -> tuple[float, float] | None:
    """(¢ per kWh, $ fixed per hour) at local time t, for the Energy dashboard's cost: the TXU bill covering that
    day, else the latest bill, with prices set in Settings on top. None without prices."""
    from .bills import tariff_from
    from .pool import in_free
    day = t.date().isoformat()
    bills = getattr(hub, "_bills_cache", None)
    if bills is None or bills[0] < time.monotonic() - 300:
        hub._bills_cache = bills = (time.monotonic(), hub.bills.all())
    bill = next((b for b in bills[1] if (b.get("period_start") or "") <= day <= (b.get("period_end") or "")), None)
    if bill is None:
        tariff = tariff_of(hub)
    else:
        manual = {k: v for k, v in (hub.secrets.get("tariff") or {}).items() if v is not None}
        tariff = {**DEFAULT_TARIFF, **tariff_from(bill), **manual}
    energy, delivery = tariff.get("energy_cents"), tariff.get("delivery_cents")
    if energy is None or delivery is None:
        return None
    night = tariff.get("night_delivery_cents", delivery)
    fees = 1 + (tariff.get("fees_pct") or 0) / 100
    free = in_free(t, (int(tariff.get("free_start", 20)), int(tariff.get("free_end", 4))))
    cents = (night if free else energy + delivery) * fees
    return cents, (tariff.get("monthly_fee") or 0) * 12 / 8766


def average_cents(hub, t) -> float | None:
    """¢ per kWh averaged over the hours of t's day, free ones included: for use known by the day, not the hour."""
    prices = [electricity_price(hub, t.replace(hour=h)) for h in range(24)]
    return sum(p[0] for p in prices) / 24 if all(prices) else None


def tariff_of(hub) -> dict:
    """Free hours and prices: the latest imported bill, overridden by anything set by hand."""
    latest = hub.bills.latest()
    from_bill = tariff_from(latest) if latest else {}
    manual = {k: v for k, v in (hub.secrets.get("tariff") or {}).items() if v is not None}
    return {**DEFAULT_TARIFF, **from_bill, **manual}


class TariffIn(BaseModel):
    free_start: int = Field(20, ge=0, le=23)
    free_end: int = Field(4, ge=0, le=23)
    energy_cents: float | None = Field(None, ge=0, le=100)
    delivery_cents: float | None = Field(None, ge=0, le=100)
    monthly_fee: float | None = Field(None, ge=0, le=200)
    savings_target: float | None = Field(None, ge=0, le=1000)


@app.get("/api/bills")
async def bills(request: Request):
    hub = hub_of(request)
    return {**bills_report(hub.bills.all()), "tariff": tariff_of(hub)}


class BillImportIn(BaseModel):
    folder: str = Field("~/Downloads/TXU Invoices", max_length=300)


@app.post("/api/bills/import")
async def bills_import(request: Request, body: BillImportIn):
    """Read TXU bill PDFs from a folder in your home folder on the Mac."""
    _email(request)
    from pathlib import Path
    folder = Path(body.folder).expanduser().resolve()
    if not folder.is_dir() or Path.home().resolve() not in folder.parents:
        raise HubError(400, "Give a folder inside your home folder on the Mac, e.g. ~/Downloads/TXU Invoices.")
    return await asyncio.to_thread(import_folder, hub_of(request).bills, folder)


@app.get("/api/tariff")
async def get_tariff(request: Request):
    return tariff_of(hub_of(request))


@app.put("/api/tariff")
async def put_tariff(request: Request, body: TariffIn):
    hub_of(request).secrets.set("tariff", body.model_dump())
    return tariff_of(hub_of(request))


@app.get("/api/tou")
async def tou(request: Request, days: int = 28, end: str | None = None):
    from datetime import timedelta
    hub = hub_of(request)
    per = Period(days, end)
    intervals = {s: v for s, v in hub.energy.intervals(per.today - timedelta(days=per.days)).items() if s[:10] < per.today.isoformat()}
    return tou_report(intervals, tariff_of(hub)) or {"empty": True}


@app.get("/api/reconcile")
async def reconcile(request: Request):
    from datetime import date
    from .reconcile import reconcile_report
    hub = hub_of(request)
    bills = hub.bills.all()
    if not bills:
        return {"bills": [], "target": 50.0, "parts": [], "savings": {}, "missing_days": 0}
    intervals = hub.energy.intervals(date.fromisoformat(min(b["period_start"] for b in bills)))
    return reconcile_report(bills, intervals, tariff_of(hub).get("savings_target") or 50.0)


@app.get("/api/pool")
async def pool(request: Request, days: int = 14, end: str | None = None):
    hub = hub_of(request)
    per = Period(days, end)
    pumps = hub.pentair.readings()
    pump = pumps[0] if pumps else None
    now_too = pump and not per.past             # the pump's programs and live reading say nothing about past dates
    data = build_pool(per.store(hub.pool), pump["programs"] if now_too else [], pump["reading"] if now_too else None,
                      tariff_of(hub), per.now, per.days, *_pool_setup(hub))
    return {**data, "connected": hub.pentair.active, "pump": pump["name"] if pump else None,
            "undo": bool((hub.secrets.get("pool_setup") or {}).get("undo"))}


def _pool_setup(hub) -> tuple[float | None, tuple[float, float]]:
    """(gallons, (skimming GPM, skimming hours)) as set by the person."""
    s = hub.secrets.get("pool_setup") or {}
    return s.get("gallons"), (s.get("skim_gpm") or SKIM_GPM, s.get("skim_hours") or SKIM_HOURS)


class PoolSetupIn(BaseModel):
    gallons: int | None = Field(None, ge=1000, le=200000)
    skim_gpm: int | None = Field(None, ge=30, le=120)
    skim_hours: float | None = Field(None, ge=1, le=8)


@app.post("/api/pool/setup")
async def pool_setup(request: Request, body: PoolSetupIn):
    hub = hub_of(request)
    hub.secrets.set("pool_setup", {**(hub.secrets.get("pool_setup") or {}), **body.model_dump(exclude_unset=True)})
    return {"ok": True}


async def _pump_programs(hub, fresh: bool = True):
    if fresh:
        await hub.pentair.devices()
    pumps = hub.pentair.readings()
    if not pumps:
        raise HubError(404, "No Pentair pump found")
    return pumps[0]


@app.post("/api/pool/plan/apply")
async def pool_plan_apply(request: Request):
    """Set the suggested schedule on the pump's programs, then read them back to check."""
    from datetime import datetime
    from .pool import program_fields, undo_fields
    _email(request)
    hub = hub_of(request)
    pump = await _pump_programs(hub, fresh=False)
    now = datetime.now()
    plan = build_pool(hub.pool, pump["programs"], pump["reading"], tariff_of(hub), now, 14, *_pool_setup(hub))["plan"]
    if not plan:
        raise HubError(409, "There's no change to suggest right now")
    payload, undo = {}, {}
    for c in plan["changes"]:
        payload.update(program_fields(c))
        undo.update(undo_fields(c))
    setup = hub.secrets.get("pool_setup") or {}
    if (setup.get("undo") or {}).get("device") == pump["id"]:
        undo.update(setup["undo"]["fields"])      # a second change: Undo still goes back to the original programs
    # saved before writing: if the pump takes the change but its answer is lost, Undo is still there
    hub.secrets.set("pool_setup", {**setup, "undo": {"device": pump["id"], "fields": undo}})
    try:
        await hub.pentair.write_fields(pump["id"], payload)
    except HubError as exc:
        if exc.status < 500:                      # refused outright: nothing changed on the pump
            hub.secrets.set("pool_setup", setup)
        raise
    hub.trials.close_pool("replaced", now)
    hub.trials.add("pool", {"runs": plan["runs"], "skim_gpm": plan["runs"][0]["gpm"]}, now)
    await asyncio.sleep(3)
    after = {p["number"]: p for p in (await _pump_programs(hub))["programs"]}
    ok = all(after.get(c["number"], {}).get("enabled") == c["enabled"]
             and (c.get("target") is None or (abs(after[c["number"]]["target"] - c["target"]) < 0.6
                                             and after[c["number"]]["start_min"] == c["start_min"]))
             for c in plan["changes"])
    log.info("Pool plan applied (%s): %s", "verified" if ok else "not confirmed yet", payload)
    return {"verified": ok, "changes": len(plan["changes"])}


@app.post("/api/pool/plan/undo")
async def pool_plan_undo(request: Request):
    from datetime import datetime
    _email(request)
    hub = hub_of(request)
    setup = hub.secrets.get("pool_setup") or {}
    undo = setup.get("undo")
    if not undo:
        raise HubError(409, "Nothing to undo")
    await hub.pentair.write_fields(undo["device"], undo["fields"])
    hub.secrets.set("pool_setup", {**setup, "undo": None})
    hub.trials.close_pool("undone", datetime.now())
    return {"ok": True}


class PoolLogIn(BaseModel):
    action: str
    note: str | None = Field(None, max_length=200)
    at: str | None = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$")


@app.post("/api/pool/maintenance")
async def pool_log(request: Request, body: PoolLogIn):
    from datetime import datetime
    if body.action not in POOL_ACTIONS:
        raise HubError(400, "Unknown maintenance action.")
    at = datetime.fromisoformat(body.at) if body.at else datetime.now()
    return hub_of(request).pool.log(body.action, at, body.note)


@app.delete("/api/pool/maintenance/{log_id}")
async def pool_log_delete(request: Request, log_id: int):
    hub_of(request).pool.delete_log(log_id)
    return {"ok": True}


def _tmean(hub, days: int, today=None) -> dict:
    from datetime import date, timedelta
    weather = hub.history.weather((today or date.today()) - timedelta(days=days + 1))
    return {d: w.get("tmean_f") if w.get("tmean_f") is not None else
            ((w["tmax_f"] - 10) if w.get("tmax_f") is not None else None) for d, w in weather.items()}


@app.get("/api/hvac")
async def hvac(request: Request, days: int = 14, end: str | None = None):
    from datetime import timedelta
    hub = hub_of(request)
    per = Period(days, end)
    back = max(per.days, 60)
    devices, _ = await hub.devices(interactive=False)
    stats = [{"id": d.id, "name": d.name, "brand": d.brand, "online": d.online, **(d.thermostat or {})}
             for d in devices if d.kind == "thermostat"]
    since, meter = per.today - timedelta(days=60), per.store(hub.energy)
    activity = meter.activity(since)
    ids = {t["id"] for t in stats} | {a["device_id"] for a in activity if a["kind"] == "thermostat"}
    # kW per thermostat from the meter: solved with every tracked device, so the pool or dryer isn't blamed on the AC.
    kw = {d: v["kw"] for d, v in device_power(meter.intervals(since), activity, known_watts=hub.energy.known_watts()).items() if d in ids}
    data = build_hvac(per.store(hub.hvac), stats, tariff_of(hub), _tmean(hub, back, per.today), kw, per.now, per.days)
    return {**data, "connected": {"nest": hub.nest.active, "lennox": hub.lennox.active}}


class HvacLogIn(BaseModel):
    action: str
    device_id: str | None = Field(None, max_length=120)
    note: str | None = Field(None, max_length=200)
    at: str | None = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$")


# Try a schedule: start it, compare before and after, keep it or undo it (hub/trials.py)
class TrialIn(BaseModel):
    kind: Literal["sprinkler", "hvac"]
    minutes: int = Field(10, ge=5, le=20)                 # sprinklers: how long each zone runs
    device_id: str | None = Field(None, max_length=120)   # heating and cooling: which thermostat
    side: Literal["heat", "cool"] | None = None
    offset: float = Field(2, ge=1, le=4)


@app.get("/api/trials")
async def list_trials(request: Request):
    from datetime import date, datetime, timedelta
    from .pool import energy_by_day, priming
    hub = hub_of(request)
    tariff, now = tariff_of(hub), datetime.now()
    window = (int(tariff.get("free_start", 20)), int(tariff.get("free_end", 4)))
    out, hvac_days = [], None
    for t in hub.trials.all():
        started, d = datetime.fromisoformat(t["started"]), t["data"]
        report = None
        if t["status"] == "undone" and started < now - timedelta(days=7):
            continue
        if t["kind"] == "sprinkler":
            tests = hub.trials._tests(t)
            report = zone_report(tests, {int(z): m for z, m in d["weekly_min"].items()}, hub.rainbird.zone_label)
        elif t["kind"] == "pool":
            samples = hub.pool.samples(started - timedelta(days=15))
            fees = 1 + (tariff.get("fees_pct") or 0) / 100
            rates = ((tariff.get("night_delivery_cents", tariff.get("delivery_cents")) or 0) * fees,
                     ((tariff.get("energy_cents") or 0) + (tariff.get("delivery_cents") or 0)) * fees) if tariff.get("delivery_cents") else None
            report = pool_report(energy_by_day(samples, window), [s for s in samples if s["running"] and not priming(s) and s["target_kind"] == "gpm"], started, rates, d["skim_gpm"])
        elif t["kind"] == "hvac":
            if hvac_days is None:
                hvac_days = {s["id"]: s["days"] for s in build_hvac(hub.hvac, [], tariff, _tmean(hub, 60), {}, now, 60)["systems"]}
            report = hvac_report(hvac_days.get(d["device"], []), _tmean(hub, 60), d["side"], started)
        out.append({"id": t["id"], "kind": t["kind"], "status": t["status"], "started": t["started"], "ended": t["ended"],
                    **{k: d.get(k) for k in ("name", "device", "side", "offset", "start_h", "end_h", "ends", "nights", "minutes", "runs") if d.get(k) is not None},
                    "held": bool(d.get("held")), "report": report})
    return {"trials": out}


@app.post("/api/trials")
async def start_trial(request: Request, body: TrialIn):
    from datetime import datetime
    _email(request)
    hub, now = hub_of(request), datetime.now()
    if body.kind == "sprinkler":
        t = await hub.trials.start_sprinkler(body.minutes, now)
        return {"id": t["id"], "nights": t["data"]["nights"]}
    if not body.device_id or not body.side:
        raise HubError(400, "Pick a thermostat")
    tariff = tariff_of(hub)
    start, end = int(tariff.get("free_start", 20)), int(tariff.get("free_end", 4))
    hours = (end, end + 4) if body.side == "heat" else (start - 4, start)
    if not 0 <= hours[0] < hours[1] <= 24:
        raise HubError(409, "Your plan's free hours don't leave room for this change")
    t = await hub.trials.start_hvac(body.device_id, body.side, body.offset, hours, now)
    return {"id": t["id"]}


@app.post("/api/trials/{trial_id}/undo")
async def undo_trial(request: Request, trial_id: int):
    from datetime import datetime
    _email(request)
    await hub_of(request).trials.undo(trial_id, datetime.now())
    return {"ok": True}


@app.post("/api/trials/{trial_id}/keep")
async def keep_trial(request: Request, trial_id: int):
    _email(request)
    hub_of(request).trials.keep(trial_id)
    return {"ok": True}


@app.post("/api/hvac/maintenance")
async def hvac_log(request: Request, body: HvacLogIn):
    from datetime import datetime
    if body.action not in HVAC_ACTIONS:
        raise HubError(400, "Unknown maintenance action.")
    at = datetime.fromisoformat(body.at) if body.at else datetime.now()
    return hub_of(request).hvac.log(body.action, at, body.device_id, body.note)


@app.delete("/api/hvac/maintenance/{log_id}")
async def hvac_log_delete(request: Request, log_id: int):
    hub_of(request).hvac.delete_log(log_id)
    return {"ok": True}


@app.get("/api/insights")
async def insights(request: Request, days: int = 28, end: str | None = None):
    hub = hub_of(request)
    per = Period(days, end)
    winter = hub.winter(alert=True)
    data = build_insights(per.store(hub.history), hub.rainbird.zone_label, hub.rainbird.zone_areas(), per.days, today=per.last,
                          measured=hub.flowtests.measured_gpm(), photo_advice=hub.photo_advice,
                          water_diag=hub.water.diagnostics, watch_error=hub.rainbird.watch_error,
                          tz_name=(hub.secrets.get("location") or {}).get("timezone", "America/Chicago"),
                          dormant=winter["active"] and not per.past)
    return {**data, "location": hub.secrets.get("location"), "winter": winter}


# Zone photos
@app.post("/api/rainbird/zones/{zone}/photos")
async def add_zone_photo(request: Request, zone: int):
    """Body: the photo itself (image/jpeg, image/png or image/heic)."""
    from datetime import datetime
    hub = hub_of(request)
    if not (request.headers.get("content-type") or "").startswith("image/"):
        raise HubError(415, "Send the photo as an image.")
    body = await request.body()
    photo = await hub.photos.add(zone, body, datetime.now())
    key = hub.secrets.get("anthropic_api_key")
    if key:
        try:
            ai = await asyncio.to_thread(assess_with_claude, key, hub.secrets.get("photo_model") or PHOTO_MODELS[-1], body, hub.claude_context(zone))
            hub.photos.set_ai(photo["id"], ai)
            photo = hub.photos.get(photo["id"])
        except HubError as exc:
            photo["ai_error"] = exc.message
    return {"photo": photo, "advice": hub.photo_advice(zone, None, None, None)}


@app.get("/api/rainbird/zones/{zone}/photos")
async def zone_photos(request: Request, zone: int):
    return hub_of(request).photos.for_zone(zone)


@app.get("/api/photos/{photo_id}")
async def photo_file(request: Request, photo_id: int):
    from fastapi.responses import FileResponse
    return FileResponse(hub_of(request).photos.path(photo_id), media_type="image/jpeg")


@app.delete("/api/photos/{photo_id}")
async def delete_photo(request: Request, photo_id: int):
    hub_of(request).photos.delete(photo_id)
    return {"ok": True}


@app.post("/api/photos/{photo_id}/assess")
async def reassess_photo(request: Request, photo_id: int):
    hub = hub_of(request)
    key = hub.secrets.get("anthropic_api_key")
    if not key:
        raise HubError(409, "Add an Anthropic API key in Settings → Photo analysis first.")
    photo = hub.photos.get(photo_id)
    ai = await asyncio.to_thread(assess_with_claude, key, hub.secrets.get("photo_model") or PHOTO_MODELS[-1], hub.photos.path(photo_id).read_bytes(),
                                 hub.claude_context(photo["zone"]))
    hub.photos.set_ai(photo_id, ai)
    return hub.photos.get(photo_id)


class ApiKeyIn(BaseModel):
    api_key: str

    @field_validator("api_key", mode="before")
    @classmethod
    def _key(cls, v):
        return check_key(clean_key(v), "Anthropic API key", "console.anthropic.com → API keys", prefix="sk-ant-")


@app.put("/api/settings/claude")
async def set_claude_key(request: Request, body: ApiKeyIn):
    hub_of(request).secrets.set("anthropic_api_key", body.api_key)
    return {"ok": True}


class ChatSettingsIn(BaseModel):
    provider: Literal["gemini", "claude"] | None = None
    gemini_key: str | None = None
    model: str | None = Field(None, min_length=3, max_length=60, pattern=r"^[a-z0-9.\-]+$")
    openai_key: str | None = None
    quick: str | None = Field(None, max_length=120)      # "provider:model" for everyday commands
    thorough: str | None = Field(None, max_length=120)   # "provider:model" for reviews and questions
    photo_model: str | None = Field(None, max_length=40)

    @field_validator("gemini_key", mode="before")
    @classmethod
    def _gemini(cls, v):
        if v is None:
            return None
        return check_key(clean_key(v), "Gemini key", "aistudio.google.com → Get API key", max_len=200)

    @field_validator("openai_key", mode="before")
    @classmethod
    def _openai(cls, v):
        if v is None:
            return None
        return check_key(clean_key(v), "OpenAI key", "platform.openai.com → API keys", prefix="sk-")


@app.put("/api/settings/chat")
async def set_chat_settings(request: Request, body: ChatSettingsIn):
    """Which model answers Ask Home, and the Gemini key and model."""
    hub = hub_of(request)
    gemini = dict(hub.secrets.get("gemini") or {})
    if body.gemini_key:
        await hub.chat.connect_gemini(body.gemini_key)
        gemini = dict(hub.secrets.get("gemini") or {})
    if body.model:
        gemini["model"] = body.model
    if gemini:
        hub.secrets.set("gemini", gemini)
    if body.openai_key:
        await hub.chat.connect_openai(body.openai_key)
    chat = dict(hub.secrets.get("chat") or {})
    if body.provider:
        chat["provider"] = body.provider
    for mode in ("quick", "thorough"):
        value = getattr(body, mode)
        if value:
            if value not in hub.chat.catalog():
                raise HubError(400, f"Unknown model {value}")
            chat["models"] = {**chat.get("models", {}), mode: value}
    if chat:
        hub.secrets.set("chat", chat)
    if body.photo_model:
        if body.photo_model not in PHOTO_MODELS:
            raise HubError(400, f"Unknown model {body.photo_model}")
        hub.secrets.set("photo_model", body.photo_model)
    return {"ok": True, "provider": hub.chat.provider(), **hub.chat.choices()}


@app.delete("/api/settings/openai")
async def clear_openai_key(request: Request):
    hub_of(request).secrets.set("openai", None)
    return {"ok": True}


@app.delete("/api/settings/gemini")
async def clear_gemini_key(request: Request):
    hub_of(request).secrets.set("gemini", None)
    return {"ok": True}


@app.delete("/api/settings/claude")
async def clear_claude_key(request: Request):
    hub_of(request).secrets.set("anthropic_api_key", None)
    return {"ok": True}


# Flow tests
class FlowTestIn(BaseModel):
    zones: list[int] = Field(min_length=1, max_length=24)
    minutes: int = Field(10, ge=3, le=30)


@app.get("/api/rainbird/flow-tests")
async def list_flow_tests(request: Request):
    hub = hub_of(request)
    return {"tests": hub.flowtests.tests(), "measured": hub.flowtests.measured_gpm()}


@app.post("/api/rainbird/flow-tests")
async def plan_flow_tests(request: Request, body: FlowTestIn):
    from datetime import datetime
    return hub_of(request).flowtests.schedule(body.zones, body.minutes, datetime.now())


@app.delete("/api/rainbird/flow-tests")
async def cancel_flow_tests(request: Request):
    hub_of(request).flowtests.cancel()
    return {"ok": True}


# "From 11:45 to 1:45 it was baths": what the meter says about a stretch of time (hub/waterevents.py)
class WaterEventIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    start: datetime
    end: datetime
    people: int | None = Field(None, ge=1, le=50)


@app.get("/api/water/events")
async def water_events(request: Request):
    hub = hub_of(request)
    tz_name = (hub.secrets.get("location") or {}).get("timezone", "America/Chicago")
    return {"events": hub.water_events.results(lambda since: hub.history.aligned_hourly(since, None, tz_name)[0],
                                               lambda since: set(minutes_by_hour(hub.history.runs(since))), datetime.now())}


@app.post("/api/water/events")
async def add_water_event(request: Request, body: WaterEventIn):
    return {"id": hub_of(request).water_events.save(body.name, body.start.replace(tzinfo=None), body.end.replace(tzinfo=None), body.people)}


@app.put("/api/water/events/{event_id}")
async def edit_water_event(request: Request, event_id: int, body: WaterEventIn):
    hub_of(request).water_events.save(body.name, body.start.replace(tzinfo=None), body.end.replace(tzinfo=None), body.people, event_id)
    return {"ok": True}


@app.delete("/api/water/events/{event_id}")
async def delete_water_event(request: Request, event_id: int):
    hub_of(request).water_events.delete(event_id)
    return {"ok": True}


# What is stored, and where (names and counts only, never values)
STORED_SETTINGS = {
    "access_token": ("Hub API token (for scripts)", "token"),
    "auth": ("Google sign-in settings (client ID, allowed emails, addresses)", "config"),
    "location": ("Weather location (city only)", "config"),
    "hue": ("Hue Bridge key", "key"),
    "lgtv": ("LG TV pairing key", "key"),
    "govee_api_key": ("Govee API key", "key"),
    "thinq": ("LG ThinQ token", "key"),
    "dyson": ("Dyson local device keys", "key"),
    "ecovacs": ("Ecovacs login (password hash)", "hash"),
    "pentair": ("Pentair login tokens", "key"),
    "schlage": ("Schlage email and password", "password"),
    "smt": ("Smart Meter Texas username and password", "password"),
    "water": ("My Water Advisor email and password", "password"),
    "atmos": ("Atmos Energy email and password", "password"),
    "leviton": ("My Leviton email, password and session", "password"),
    "winter_mode": ("Sprinkler winter mode (automatic, on or off)", "config"),
    "leviton_token": ("Leviton Personal API token", "key"),
    "rainbird": ("Rain Bird controller address and password, zone names and sizes", "password"),
    "ring": ("Ring sign-in token (not the password)", "key"),
    "gemini": ("Google Gemini API key (Ask Home)", "key"),
    "openai": ("OpenAI API key and its chat models (Ask Home)", "key"),
    "ai_machines": ("Local AI machines (Ollama addresses, roles, models)", "config"),
    "deeplens": ("DeepLens camera address and token", "key"),
    "chat": ("Ask Home: which models answer", "config"),
    "photo_model": ("Photo analysis: which Claude model", "config"),
    "lennox": ("Lennox iComfort email and password (or thermostat address)", "password"),
    "tuya": ("Smart Life (Tuya project) Access ID and Secret", "key"),
    "home_assistant": ("Home Assistant address and long-lived access token", "key"),
    "rooms_out_kept": ("Rooms you chose to keep different in other apps", "config"),
    "ha_migration": ("Which brands come from Home Assistant", "config"),
    "nest": ("Nest (Google Device Access) client secret and refresh token", "key"),
    "anthropic_api_key": ("Anthropic API key (photo analysis)", "key"),
    "s3_backup": ("S3 backup bucket and AWS access key", "password"),
    "sync": ("Replica hubs: sync key and the other hubs' addresses", "password"),
    "tariff": ("Electricity plan: free hours and prices from your bill", "config"),
}
DATA_GROUPS = {
    "Rooms and names": ["rooms", "device_rooms", "device_names", "favorites"],
    "Sign-in": ["sessions", "passkeys", "app_tokens"],
    "Schedules and programs": ["hub_schedules", "irrigation_programs", "irrigation_decisions", "flow_tests", "trials"],
    "Water, sprinklers and weather history": ["watering", "water_hourly", "water_daily", "water_events", "weather"],
    "Electricity history": ["energy_interval", "device_activity"],
    "Gas history": ["gas_daily"],
    "Pool pump history": ["pool_samples", "pool_maintenance"],
    "Heating and cooling history": ["hvac_samples", "hvac_maintenance"],
    "Electricity bills": ["bills"],
    "Zone photos": ["zone_photos"],
    "Backup log": ["backups"],
    "Local AI jobs": ["ai_jobs"],
    "Camera events": ["camera_events"],
}


def _size(path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


# Admin → Data: every table the hub keeps (what each backup contains), queried like a grid, and a backup check
def _data_query(request: Request, table: str, export: bool = False) -> dict:
    import json as _json
    from . import databrowser
    _email(request)
    qp = request.query_params
    try:
        filters = _json.loads(qp.get("filters") or "{}")
        aggs = _json.loads(qp.get("aggs") or "{}")
    except ValueError as exc:
        raise HubError(400, "filters and aggs must be JSON objects") from exc
    if not isinstance(filters, dict) or not isinstance(aggs, dict):
        raise HubError(400, "filters and aggs must be JSON objects")
    db = _read_only_db()
    try:
        return databrowser.query(db, table, offset=max(0, int(qp.get("offset", 0) or 0)),
                                 limit=int(qp.get("limit", 100) or 100), q=qp.get("q") or None, sort=qp.get("sort") or None,
                                 direction=qp.get("dir", "desc"), filters=filters, group=qp.get("group") or None,
                                 aggs=aggs, export=export)
    finally:
        db.close()


def _read_only_db() -> sqlite3.Connection:
    """A separate read-only connection: browsing can't block or change the hub's own writes."""
    return sqlite3.connect(f"file:{data_dir() / 'hub.db'}?mode=ro", uri=True, timeout=15)


@app.get("/api/admin/data")
async def admin_data_tables(request: Request):
    from . import databrowser
    _email(request)
    hub = hub_of(request)
    def list_tables():
        db = _read_only_db()
        try:
            return databrowser.tables(db, DATA_GROUPS)
        finally:
            db.close()
    return {"tables": await asyncio.to_thread(list_tables),
            "backups": hub.backups.history(5) if hub.backups.active else [], "backup_configured": hub.backups.active}


@app.get("/api/admin/data/{table}.csv")
async def admin_data_csv(request: Request, table: str):
    from . import databrowser
    result = await asyncio.to_thread(_data_query, request, table, True)
    return Response(databrowser.to_csv(result), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{table}.csv"', "Cache-Control": "no-store"})


@app.get("/api/admin/data/{table}")
async def admin_data_rows(request: Request, table: str):
    return await asyncio.to_thread(_data_query, request, table)


@app.post("/api/admin/data/verify")
async def admin_data_verify(request: Request):
    """Build tonight's backup, encrypt it, decrypt it with this Mac's key and compare it with the live database."""
    from . import databrowser
    _email(request)
    hub = hub_of(request)
    return await asyncio.to_thread(databrowser.verify_backup, data_dir(), hub.store.db,
                                   (hub.backups.config or {}).get("include_photos", True))


@app.get("/api/storage")
async def storage(request: Request):
    hub = hub_of(request)
    folder = data_dir()
    tables = {r[0] for r in hub.store.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    counts = {t: hub.store.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
    photos = list((folder / "photos").glob("*.jpg")) if (folder / "photos").exists() else []
    return {
        "folder": str(folder),
        "settings_file": {"name": "secrets.json", "bytes": _size(folder / "secrets.json"),
                          "backup": (folder / "secrets.json.bak").exists()},
        "database": {"name": "hub.db", "bytes": _size(folder / "hub.db") + _size(folder / "hub.db-wal"), "wal": True},
        "photos": {"count": len(photos), "bytes": sum(_size(f) for f in photos)},
        "saved": [{"key": k, "label": STORED_SETTINGS.get(k, (k, "config"))[0], "kind": STORED_SETTINGS.get(k, (k, "config"))[1]}
                  for k in hub.secrets.keys()],
        "data": [{"group": g, "rows": sum(counts.get(t, 0) for t in ts)} for g, ts in DATA_GROUPS.items()],
    }


# Encrypted backups to the user's S3 bucket
class BackupIn(BaseModel):
    bucket: str = Field(pattern=r"^[a-z0-9][a-z0-9.-]{2,62}$")
    region: str = Field("us-east-1", pattern=r"^[a-z]{2}(-[a-z]+)+-\d$")
    prefix: str = Field("smarthome", pattern=r"^[A-Za-z0-9/_-]{0,100}$")
    access_key_id: str = Field("", max_length=128, pattern=r"^[A-Z0-9]*$")
    secret_access_key: str = Field("", max_length=128, pattern=r"^[A-Za-z0-9/+=]*$")
    include_photos: bool = True


@app.get("/api/backup")
async def backup_status(request: Request):
    b = hub_of(request).backups
    cfg = b.config
    history = b.history()
    return {
        "configured": b.active, "bucket": cfg.get("bucket"), "region": cfg.get("region"), "prefix": cfg.get("prefix"),
        "include_photos": cfg.get("include_photos", True), "own_keys": bool(cfg.get("access_key_id")),
        "last_ok": next((h for h in history if h["ok"]), None), "last": history[0] if history else None,
        "history": history, "runs_at": "3:30 AM", **b.health(),
    }


@app.put("/api/backup")
async def backup_connect(request: Request, body: BackupIn):
    if bool(body.access_key_id) != bool(body.secret_access_key):
        raise HubError(400, "Enter both the access key ID and the secret, or neither to use the Mac's AWS login.")
    cfg = {**body.model_dump(), "prefix": body.prefix.strip("/")}
    return await hub_of(request).backups.connect(cfg)


@app.post("/api/backup/run")
async def backup_now(request: Request):
    b = hub_of(request).backups
    if not b.active:
        raise HubError(409, "Set up the S3 bucket first.")
    return await b.run()


@app.delete("/api/backup")
async def backup_off(request: Request):
    hub_of(request).backups.disconnect()
    return {"ok": True}


@app.get("/api/backup/key")
async def backup_key(request: Request):
    """The recovery key. Only a person signed in with Google or Face ID, never the script token."""
    _email(request)
    return {"key": hub_of(request).backups.recovery_key()}


# Replica hubs (hub/sync.py). Setup needs a person signed in with Google or Face ID, never the script token.
class SyncStartIn(BaseModel):
    name: str = Field("", max_length=40)
    address: str = Field("", max_length=200)
    force: bool = False


class SyncJoinIn(BaseModel):
    peer: str = Field(max_length=200)
    key: str = Field(max_length=100)
    name: str = Field("", max_length=40)
    address: str = Field("", max_length=200)


class SyncPeerIn(BaseModel):
    hub: str = Field(max_length=40)
    name: str = Field("", max_length=40)
    address: str = Field("", max_length=200)


@app.get("/api/sync")
async def sync_status(request: Request):
    from .sync import device_address
    hub = hub_of(request)
    out = hub.sync.status()
    if not out["enabled"]:
        out["address"] = await device_address()
    return out


@app.post("/api/sync/start")
async def sync_start(request: Request, body: SyncStartIn):
    _email(request)
    return await hub_of(request).sync.start_new(body.name or None, body.address or None, body.force)


@app.post("/api/sync/join")
async def sync_join(request: Request, body: SyncJoinIn):
    _email(request)
    return await hub_of(request).sync.join(body.peer, body.key, body.name or None, body.address or None)


@app.post("/api/sync/now")
async def sync_now(request: Request):
    hub = hub_of(request)
    if not hub.sync.enabled:
        raise HubError(409, "Sync isn't on.")
    return await hub.sync.cycle()


@app.post("/api/sync/leader")
async def sync_take_lead(request: Request):
    _email(request)
    hub = hub_of(request)
    if not hub.sync.enabled:
        raise HubError(409, "Sync isn't on.")
    await hub.sync.take_over()
    return hub.sync.status()


@app.get("/api/sync/key")
async def sync_key(request: Request):
    _email(request)
    return {"key": hub_of(request).sync.sync_key()}


@app.delete("/api/sync")
async def sync_leave(request: Request):
    _email(request)
    await hub_of(request).sync.leave()
    return {"ok": True}


@app.get("/api/sync/peer/log")
async def sync_peer_log(request: Request, after: int = 0, hub: str = "", name: str = "", address: str = ""):
    try:
        return hub_of(request).sync.serve_log(after, hub[:40], name[:40], address[:200])
    except Gone as exc:
        raise HubError(410, str(exc)) from None


@app.get("/api/sync/peer/snapshot")
async def sync_peer_snapshot(request: Request):
    import zlib
    from fastapi.responses import Response as RawResponse
    snap = hub_of(request).sync.build_snapshot()
    data = await asyncio.to_thread(lambda: zlib.compress(json.dumps(snap, separators=(",", ":")).encode(), 6))
    return RawResponse(data, media_type="application/x-sync-snapshot")


@app.post("/api/sync/peer/poke")
async def sync_peer_poke(request: Request, body: SyncPeerIn):
    return await hub_of(request).sync.on_poke(body.hub)


@app.post("/api/sync/peer/hello")
async def sync_peer_hello(request: Request, body: SyncPeerIn):
    return hub_of(request).sync.on_hello(body.model_dump())


@app.post("/api/sync/peer/bye")
async def sync_peer_bye(request: Request, body: SyncPeerIn):
    hub_of(request).sync.on_bye(body.hub)
    return {"ok": True}


@app.get("/api/sync/peer/photo/{name}")
async def sync_peer_photo(request: Request, name: str):
    from fastapi.responses import FileResponse
    path = hub_of(request).sync.photo_path(name)
    if path is None:
        raise HubError(404, "No such photo")
    return FileResponse(path, media_type="image/jpeg")


@app.get("/api/pentair/fields")
async def pentair_fields(request: Request):
    return hub_of(request).pentair.raw_fields()


@app.post("/api/pentair/account")
async def pentair_connect(request: Request, body: LoginIn):
    return await hub_of(request).pentair.connect(body.email, body.password)


@app.delete("/api/pentair/account")
async def pentair_disconnect(request: Request):
    await hub_of(request).pentair.disconnect()
    return {"ok": True}


# Admin: telemetry and manual refresh
# Updating the hub: branch, pull, restart. A signed-in person only (not the scripts' API token).
class UpdateIn(BaseModel):
    branch: str | None = Field(None, min_length=1, max_length=120)
    tag: str | None = Field(None, pattern=r"^v\d+\.\d+\.\d+$")     # a release; takes precedence over branch
    restart: bool = True


@app.get("/api/admin/update")
async def admin_update_status(request: Request, fetch: bool = True):
    _email(request)
    return {**await hub_of(request).updater.status(fetch=fetch), "live": await version(request)}


@app.get("/api/admin/update/branch")
async def admin_update_branch(request: Request, name: str):
    _email(request)
    return await hub_of(request).updater.branch_details(name)


@app.post("/api/admin/update")
async def admin_update(request: Request, body: UpdateIn):
    who = _email(request)
    log.warning("%s started an update to %s", who, body.tag or body.branch)
    return hub_of(request).updater.start(body.branch, body.restart, tag=body.tag)


LOG_SECRETS = re.compile(r"(?i)((?:password|passwd|token|api[_-]?key|secret|authorization)[\"']?\s*[=:]\s*[\"']?(?:bearer\s+)?|bearer\s+)[^\s\"',&]+")
LOG_TAIL_BYTES = 4 * 1024 * 1024


@app.get("/api/admin/logfile")
async def admin_logfile(request: Request, lines: int = 1000, after: int | None = None):
    """The hub's log file. Without `after`: its last `lines` lines. With `after` (the `end` of the previous answer):
    only what was written since, for following it live. Anything that looks like a password or token is masked."""
    _email(request)
    path = data_dir() / "logs" / "hub.log"
    if not path.exists():
        return {"text": "", "end": 0, "path": str(path), "missing": True}
    lines = max(10, min(lines, 5000))

    def read() -> tuple[str, int, bool]:
        size = path.stat().st_size
        with path.open("rb") as f:
            if after is not None and 0 <= after <= size and size - after <= LOG_TAIL_BYTES:
                f.seek(after)
                return f.read().decode(errors="replace"), size, False
            f.seek(max(0, size - LOG_TAIL_BYTES))
            text = f.read().decode(errors="replace")
            return "\n".join(text.splitlines()[-lines:]) + ("\n" if text.endswith("\n") else ""), size, True
    text, end, whole = await asyncio.to_thread(read)
    return {"text": LOG_SECRETS.sub(lambda m: m.group(1) + "•••", text), "end": end, "reset": whole, "path": str(path)}


_profiling = asyncio.Lock()


@app.post("/api/admin/profile")
async def admin_profile(request: Request, seconds: float = 15):
    """Sample every thread for a few seconds and say which code is busy (Admin → What's using CPU?)."""
    _email(request)
    from . import profiler
    if _profiling.locked():
        raise HubError(409, "A measurement is already running.")
    async with _profiling:
        return await asyncio.to_thread(profiler.sample, max(3.0, min(seconds, 30.0)))


@app.post("/api/admin/restart")
async def admin_restart(request: Request):
    who = _email(request)
    hub = hub_of(request)
    log.warning("%s restarted the hub", who)
    asyncio.get_running_loop().call_later(1.0, hub.updater.restart_now)
    return {"ok": True, "service": hub.updater.under_launchd()}


@app.get("/api/admin/telemetry")
async def admin_telemetry(request: Request):
    hub = hub_of(request)
    t = hub.telemetry
    brands = []
    statuses = await asyncio.gather(*(a.status() for a in hub.adapters), return_exceptions=True)
    ops = t.ops_report()
    for a, st in zip(hub.adapters, statuses):
        entry = hub.device_cache.entry(a.brand)
        brands.append({
            "brand": a.brand, "label": a.label, "active": a.active,
            "status": st if isinstance(st, dict) else {"error": str(st)},
            "cache": None if entry is None else {"age_s": round(hub.device_cache.age(a.brand), 1),
                                                 "stale": entry.stale, "error": entry.error, "devices": len(entry.value)},
            "ops": ops.get(a.brand, {}),
        })
    jobs = dict(t.jobs)
    try:
        if hub.backups.active:
            last = (hub.backups.history(1) or [None])[0]
            if last:
                jobs["nightly backup"] = {"runs": None, "ok": bool(last.get("ok")), "last_at": last.get("at"),
                                          "detail": last.get("error") or last.get("key") or None}
    except Exception:  # noqa: BLE001
        pass
    return {
        "now": time.time(), "process": t.process(), "host": t.host(), "loop": t.loop(),
        "backup": hub.backups.health(),
        "in_use": hub.in_use(), "idle_for_s": None if hub.in_use() or hub.last_use == float("-inf") else round(time.monotonic() - hub.last_use),
        "requests": {"per_min": t.requests_per_minute(), "routes": t.routes_report(), "slow": list(t.slow)[::-1]},
        "brands": brands, "caches": [c.snapshot() for c in hub.caches.values()],
        "jobs": jobs, "series": list(t.series), "activity": list(t.activity),
        "logs": t.log_report("WARNING", 50),
        "mcp": await hub.mcp_clients.report(),
    }


@app.get("/api/admin/logs")
async def admin_logs(request: Request, level: str = "WARNING", limit: int = 200):
    return hub_of(request).telemetry.log_report(level, max(1, min(limit, 200)))


class RawRefreshIn(BaseModel):
    brands: list[str] | None = None
    collect: bool = False
    backfill_days: int | None = Field(None, ge=1, le=28)


@app.post("/api/admin/refresh/raw")
async def admin_refresh_raw(request: Request, body: RawRefreshIn = Body(RawRefreshIn())):
    who = _email(request)
    hub = hub_of(request)
    t0 = time.monotonic()
    result = await hub.raw_refresh(body.brands, body.collect, body.backfill_days)
    ms = (time.monotonic() - t0) * 1000
    bad = [b for b, r in result["brands"].items() if not r["ok"]]
    what = "Raw refresh: " + (", ".join(body.brands) if body.brands else "everything") + \
        (f" + {body.backfill_days}-day history" if body.backfill_days else " + history" if body.collect else "")
    summary = f"{len(result['brands']) - len(bad)} ok" + (f", failed: {', '.join(bad)}" if bad else "")
    if "history" in result:
        summary += "; history " + ("ok" if result["history"]["ok"] else "had problems")
    hub.telemetry.add_activity(who, what, ms, summary, ok=not bad and result.get("history", {}).get("ok", True))
    return {**result, "ms": round(ms)}


class CacheRefreshIn(BaseModel):
    cache: str | None = None
    key: str | None = None
    reload: bool = True


@app.post("/api/admin/cache/refresh")
async def admin_cache_refresh(request: Request, body: CacheRefreshIn = Body(CacheRefreshIn())):
    who = _email(request)
    hub = hub_of(request)
    if body.cache and body.cache not in hub.caches:
        raise HubError(404, f"Unknown cache {body.cache}")
    targets = [hub.caches[body.cache]] if body.cache else list(hub.caches.values())
    t0 = time.monotonic()
    out = {}
    for c in targets:
        before = {"size": len(c), "hit_rate": c.snapshot()["hit_rate"]}
        if body.key is not None:
            c.invalidate(body.key)
        else:
            c.invalidate_all()
        errors = []
        if body.reload:
            keys = ([body.key] if body.key is not None else [a.brand for a in hub.active_adapters()]) \
                if c is hub.device_cache else [None]
            results = await asyncio.gather(*(c.refresh(k, timeout=RAW_TIMEOUT) for k in keys), return_exceptions=True)
            errors = [f"{k}: {'no answer in time' if isinstance(r, asyncio.TimeoutError) else r}"
                      for k, r in zip(keys, results) if isinstance(r, BaseException)]
        out[c.name] = {"before": before, "after": {"size": len(c)}, "errors": errors}
    ms = (time.monotonic() - t0) * 1000
    what = ("Reload" if body.reload else "Clear") + " cache: " + (body.cache or "all") + (f" [{body.key}]" if body.key else "")
    errs = [e for v in out.values() for e in v["errors"]]
    hub.telemetry.add_activity(who, what, ms, "ok" if not errs else "; ".join(errs)[:200], ok=not errs)
    return {"caches": out, "ms": round(ms)}


app.router.routes.insert(0, Route("/mcp", endpoint=McpApp(), methods=["GET", "POST", "DELETE"], name="mcp"))
app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
