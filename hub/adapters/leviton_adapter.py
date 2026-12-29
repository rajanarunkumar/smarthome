"""Energy use of Leviton Decora Smart switches and dimmers, from the My Leviton cloud (the app's kWh figures).

Home Assistant already controls the switches (its Decora Wi-Fi integration), but that has no energy. The My Leviton
app shows kWh per switch; it reads them from the residence-wide energy endpoints
(/Residences/getAllEnergyConsumptionForDay and ...ForWeek). The hub reads the same, only reads, and never switches
anything through Leviton.

The sign-in, residence lookup and energy endpoints follow aioleviton (https://github.com/gtxaspec/aioleviton),
MIT License, and decora_wifi (https://github.com/tlyakhov/python-decora_wifi), MIT License. Leviton doesn't publish
this API and can change it. The answer is grouped by each switch's serial number; `_energy()` swaps that for the
switch's id, and `series()` then looks for any list of readings under an id rather than relying on fixed key names.

Leviton doesn't measure these switches' power. It multiplies the watts set for each switch (50 unless changed) by the
time on and the brightness, so the kWh are only as good as that setting.

The password is kept in ~/.smarthome/secrets.json so the hub can sign in again when the session ends. With two-step
verification on, a new code is needed then: the hub says so in Settings.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from ..config import Secrets
from ..models import Device, HubError
from .base import Adapter

log = logging.getLogger(__name__)
API = "https://my.leviton.com/api"
TOKEN_API = "https://lev-api-svc.cloud.leviton.com/api"   # the documented API, for a Personal API token
HEADERS = {"content-type": "application/json", "accept": "application/json",
           "user-agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36"}
GAP = 1.0                   # seconds between requests
REFRESH_SECONDS = 30 * 60   # today's figures
VALUE_KEYS = ("energyConsumption", "energy", "kwh", "kWh", "consumption", "total")
ID_KEYS = ("iotSwitchId", "switchId", "deviceId", "iotDeviceId")
TOTAL = "total"             # the home's total, as the app's Energy Trends shows it


def _ts(value: Any, tz: ZoneInfo) -> datetime | None:
    """A reading's time: epoch seconds or milliseconds, or an ISO string."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        v = float(value) / (1000 if value > 1e11 else 1)
        return datetime.fromtimestamp(v, timezone.utc).astimezone(tz)
    if isinstance(value, str):
        s = value.strip()
        if re.fullmatch(r"\d{10,13}", s):
            return _ts(int(s), tz)
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
        return d.astimezone(tz) if d.tzinfo else d.replace(tzinfo=tz)
    return None


def _value(point: dict) -> float | None:
    for k in VALUE_KEYS:
        v = point.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    return None


def series(data: Any, switch_ids: set[str]) -> dict[str, list[dict]]:
    """Readings per switch id, wherever the answer puts them: a list of readings under a key that is a switch id
    (at any depth), or readings that carry the switch id themselves."""
    out: dict[str, list[dict]] = {}

    def is_points(v: Any) -> bool:
        return isinstance(v, list) and bool(v) and all(isinstance(p, dict) for p in v) and any(_value(p) is not None for p in v)

    def walk(node: Any, owner: str | None) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                ks = str(k)
                here = ks if ks in switch_ids else (TOTAL if ks == "totals" and owner is None else owner)
                if is_points(v):
                    for p in v:
                        sid = next((str(p[k2]) for k2 in ID_KEYS if str(p.get(k2)) in switch_ids), here)
                        if sid:
                            out.setdefault(sid, []).append(p)
                else:
                    walk(v, here)
        elif isinstance(node, list):
            for v in node:
                if isinstance(v, dict):
                    sid = next((str(v[k2]) for k2 in (*ID_KEYS, "id") if str(v.get(k2)) in switch_ids), owner)
                    walk(v, sid)
    walk(data, None)
    return out


def daily_rows(data: Any, switch_ids: set[str], tz: ZoneInfo, fallback_day: date | None = None) -> list[dict]:
    """Per switch per day, raw values summed (hourly readings add up to the day). A reading without a time counts
    for fallback_day."""
    days: dict[tuple[str, str], float] = {}
    for sid, points in series(data, switch_ids).items():
        for p in points:
            v = _value(p)
            t = p.get("timestamp") if p.get("timestamp") is not None else p.get("x")
            when = _ts(t, tz) if not isinstance(t, (int, float)) or t > 1e9 else None   # a small x is an index
            if v is None or (when is None and fallback_day is None):
                continue
            day = (when.date() if when else fallback_day).isoformat()
            days[(sid, day)] = days.get((sid, day), 0.0) + v
    return [{"switch_id": s, "day": d, "value": v} for (s, d), v in sorted(days.items())]


def hourly(data: Any, switch_ids: set[str], tz: ZoneInfo) -> dict[str, list[tuple[int, float]]]:
    out: dict[str, list[tuple[int, float]]] = {}
    for sid, points in series(data, switch_ids).items():
        for i, p in enumerate(points):
            v = _value(p)
            when = _ts(p.get("timestamp"), tz)
            hour = when.hour if when else (p["x"] if isinstance(p.get("x"), int) and 0 <= p["x"] < 24 else i)
            if when and isinstance(p.get("timestamp"), str):   # the switches' answer names each hour by its end
                hour -= 1
            if v is not None and hour >= 0:
                out.setdefault(sid, []).append((hour, v))
    return out


def unit_scale(values: list[float], setting: str | None) -> float:
    """Readings are kWh (the app's Energy Trends shows the same numbers in kWh). A setting can say Wh, in case a
    device type reports differently."""
    return 0.001 if setting == "wh" else 1.0


def shape(data: Any, depth: int = 0) -> Any:
    """The layout of an answer, for diagnostics: keys, list lengths and the first reading."""
    if depth > 5:
        return "…"
    if isinstance(data, dict):
        return {str(k): shape(v, depth + 1) for k, v in list(data.items())[:12]}
    if isinstance(data, list):
        return [f"{len(data)} item(s)", shape(data[0], depth + 1)] if data else []
    return data


class LevitonAdapter(Adapter):
    brand = "leviton"
    label = "Leviton"
    renames_on_device = False

    def __init__(self, secrets: Secrets) -> None:
        self.secrets = secrets
        self._http: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()
        self._last_request = 0.0
        self._at = float("-inf")
        self.switches: list[dict] = []
        self._serials: dict[str, str] = {}    # serial number -> switch id; stays in memory
        self.today: dict[str, dict] = {}      # switch id -> {"kwh", "hours": [(hour, kwh)]}
        self.error: str | None = None
        self.last_raw: dict[str, Any] = {}

    @property
    def config(self) -> dict:
        return self.secrets.get("leviton") or {}

    @property
    def active(self) -> bool:
        return bool(self.config.get("token") or self.config.get("password"))

    @property
    def tz(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.config.get("timezone") or "America/Chicago")
        except Exception:  # noqa: BLE001
            return ZoneInfo("America/Chicago")

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=45, follow_redirects=True, headers=HEADERS)
        return self._http

    async def _call(self, method: str, path: str, token: str | None = None, **kw) -> Any:
        wait = GAP - (time.monotonic() - self._last_request)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_request = time.monotonic()
        headers = {"authorization": token} if token else {}
        try:
            r = await self._client().request(method, API + path, headers=headers, **kw)
        except httpx.HTTPError as exc:
            raise HubError(504, f"Couldn't reach Leviton: {exc}") from exc
        if r.status_code == 406:
            raise HubError(428, "Leviton sent a verification code to your email or phone. Enter it to finish connecting.")
        if r.status_code == 408:
            raise HubError(400, "That verification code didn't work. Check it and try again.")
        if r.status_code == 401:
            raise HubError(401, "Leviton didn't accept the email or password." if not token else "Leviton session ended")
        if r.status_code >= 400:
            raise HubError(502, f"Leviton said {r.status_code}")
        return r.json() if r.content else None

    async def _login(self, email: str, password: str, code: str | None = None) -> dict:
        body = {"email": email, "password": password, **({"code": code} if code else {})}
        data = await self._call("POST", "/Person/login", json=body, params={"include": "user"})
        return {"token": data["id"], "user_id": str(data["userId"])}

    async def _get(self, path: str, **params) -> Any:
        """A signed-in GET; signs in again once if the session ended."""
        cfg = self.config
        if not cfg.get("token"):
            await self._relogin()
            cfg = self.config
        try:
            return await self._call("GET", path, token=cfg["token"], params=params or None)
        except HubError as exc:
            if exc.status != 401:
                raise
            await self._relogin()
            return await self._call("GET", path, token=self.config["token"], params=params or None)

    async def _relogin(self) -> None:
        cfg = self.config
        if not cfg.get("password"):
            raise HubError(401, "Leviton session ended: connect again in Settings")
        try:
            fresh = await self._login(cfg["email"], cfg["password"])
        except HubError as exc:
            if exc.status == 428:
                raise HubError(428, "Leviton wants a new verification code: connect again in Settings") from exc
            raise
        self.secrets.set("leviton", {**cfg, **fresh})

    async def _residence(self, user_id: str) -> dict:
        perms = await self._get(f"/Person/{user_id}/residentialPermissions") or []
        for p in perms:
            if p.get("residentialAccountId"):
                homes = await self._get(f"/ResidentialAccounts/{p['residentialAccountId']}/residences") or []
                if homes:
                    return homes[0]
        for p in perms:
            if p.get("residenceId"):
                return await self._get(f"/ResidentialPermissions/{p['id']}/residence") or {"id": p["residenceId"]}
        raise HubError(404, "No home found on this Leviton account")

    async def connect(self, email: str, password: str, code: str | None = None) -> dict:
        async with self._lock:
            auth = await self._login(email.strip(), password, (code or "").strip() or None)
            self.secrets.set("leviton", {"email": email.strip(), "password": password, **auth})
            home = await self._residence(auth["user_id"])
            tzv = home.get("timezone")
            tzname = tzv.get("id") if isinstance(tzv, dict) else tzv
            self.secrets.set("leviton", {**self.config, "residence_id": home["id"],
                                         "timezone": tzname if isinstance(tzname, str) and "/" in tzname else None})
            await self._load_switches()
        self.error = None
        return {"connected": True, "switches": len(self.switches)}

    async def disconnect(self) -> None:
        self.secrets.set("leviton", None)
        self.switches, self.today, self.error, self._at = [], {}, None, float("-inf")

    # ---- the Personal API token (My Leviton → Settings): kept beside the login, which still fetches the usage ----
    async def token_get(self, path: str, token: str | None = None) -> Any:
        """A read from Leviton's documented API with the Personal API token."""
        token = token or self.secrets.get("leviton_token")
        if not token:
            raise HubError(409, "Add the Leviton API token in Settings first.")
        try:
            r = await self._client().get(TOKEN_API + path, headers={"authorization": f"Personal {token}"})
        except httpx.HTTPError as exc:
            raise HubError(504, f"Couldn't reach Leviton: {type(exc).__name__}") from exc
        if r.status_code in (401, 403):
            raise HubError(400, "Leviton didn't accept that token. Copy it again from My Leviton, where it has to be turned on.")
        if r.status_code >= 400:
            raise HubError(502, f"Leviton said {r.status_code}")
        return r.json() if r.content else None

    async def save_token(self, token: str) -> None:
        token = token.strip().removeprefix("Personal ").strip()
        if not re.fullmatch(r"[\x21-\x7e]{8,4000}", token):
            raise HubError(400, "That doesn't look like a Leviton API token.")
        await self.token_get("/user", token)      # raises when Leviton refuses it, and then nothing is saved
        self.secrets.set("leviton_token", token)

    async def _load_switches(self) -> list[dict]:
        rid = self.config.get("residence_id")
        rows = await self._get(f"/Residences/{rid}/iotSwitches") or []
        self.switches = [{"id": str(s["id"]), "name": s.get("name") or f"Switch {s['id']}", "model": s.get("model"),
                          "on": s.get("power") == "ON", "brightness": s.get("brightness"),
                          "watts": s.get("estimatedWattage"), "max_watts": s.get("maxPower") or s.get("ratedPower")} for s in rows if s.get("id") is not None]
        self._serials = {str(s["serial"]): str(s["id"]) for s in rows if s.get("serial") and s.get("id") is not None}
        return self.switches

    async def _energy(self, which: str, day: date) -> Any:
        data = await self._get(f"/Residences/getAllEnergyConsumptionFor{which}", id=str(self.config.get("residence_id")),
                               startDay=day.isoformat(), timezone=str(self.tz.key))
        if isinstance(data, dict):
            data = {self._serials.get(str(k), k): v for k, v in data.items()}
        self.last_raw[which] = data
        return data

    def _scale(self, rows: list[dict]) -> float:
        return unit_scale([r["value"] for r in rows], self.config.get("unit"))

    async def daily(self, weeks: int = 1, today: date | None = None) -> list[dict]:
        """Daily kWh per switch for the last `weeks` weeks, oldest first, plus today so far. A week's answer covers
        the 7 days before the day asked for."""
        if not self.active:
            return []
        async with self._lock:
            if not self.switches:
                await self._load_switches()
            ids = {s["id"] for s in self.switches} | {TOTAL}
            today = today or datetime.now(self.tz).date()
            raw: list[dict] = []
            for w in range(weeks - 1, -1, -1):
                start = today - timedelta(days=7 * w)
                raw += daily_rows(await self._energy("Week", start), ids, self.tz)
            day_data = await self._energy("Day", today)
            today_rows = daily_rows(day_data, ids, self.tz, fallback_day=today)
            raw = [r for r in raw if r["day"] != today.isoformat()] + [r for r in today_rows if r["day"] == today.isoformat()]
            k = self._scale(raw)
            so_far = {r["switch_id"]: r["value"] for r in today_rows if r["day"] == today.isoformat()}
            self.today = {sid: {"kwh": round(so_far.get(sid, 0) * k, 3), "hours": [(h, round(v * k, 4)) for h, v in hrs]}
                          for sid, hrs in hourly(day_data, ids, self.tz).items()}
            self._at, self.error = time.monotonic(), None
        return [{"switch_id": r["switch_id"], "day": r["day"], "kwh": round(r["value"] * k, 4)} for r in raw]

    async def devices(self) -> list[Device]:
        return []     # the switches themselves come through Home Assistant

    def stale(self) -> bool:
        return time.monotonic() - self._at > REFRESH_SECONDS

    async def status(self) -> dict:
        return {"connected": self.active, "switches": len(self.switches), "error": self.error,
                "token": bool(self.secrets.get("leviton_token")),
                "unit": self.config.get("unit") or "auto"}

    async def close(self) -> None:
        if self._http is not None:
            await self._http.aclose()
