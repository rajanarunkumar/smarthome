"""Gas from Atmos Energy (atmosenergy.com Account Center), read by the hub itself.

Atmos has no API. The hub signs in to the Account Center the way its website does and downloads the "daily usage"
spreadsheet, one per billing period (about two years back): the day's gas in CCF and the average temperature.
Daily figures need a wireless meter; otherwise each period has one reading.

The sign-in and download steps follow the Home Assistant community integration ha-atmos-energy-sensor
(https://github.com/Valdorama/ha-atmos-energy-sensor), MIT License, Copyright (c) 2024 Valdorama.
Written again here without pandas or BeautifulSoup. It only reads. If Atmos changes its site, this can break until
it's updated. The password is kept in ~/.smarthome/secrets.json, because the portal's session expires and the hub
signs in again with it.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from typing import Any

import httpx

from ..config import Secrets
from ..models import Device, HubError
from .base import Adapter

log = logging.getLogger(__name__)
BASE = "https://www.atmosenergy.com"
LOGIN, AUTH = f"{BASE}/accountcenter/logon/login.html", f"{BASE}/accountcenter/logon/authenticate.html"
LANDING = f"{BASE}/accountcenter/usagehistory/UsageHistoryLanding.html"
DAILY_PAGE = f"{BASE}/accountcenter/usagehistory/dailyUsage.html"
DAILY_XLS = f"{BASE}/accountcenter/usagehistory/dailyUsageDownload.html"
HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15",
           "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
GAP = 2.0                 # seconds between requests, as the community integration does, to stay polite
REFRESH_SECONDS = 4 * 3600
LOGIN_SIGNS = ('type="password"', 'name="password"', "sign in to your account", "sign in to the account center")
ERROR_SIGNS = ("invalid username", "invalid password", "login failed", "authentication failed", "session expired",
               "session ended", "not authorized", "access denied")

try:
    import xlrd
    AVAILABLE = True
except ImportError:  # pragma: no cover
    AVAILABLE = False


class _Form(HTMLParser):
    """Hidden inputs, account links and the billing-period choices of an Account Center page."""

    def __init__(self) -> None:
        super().__init__()
        self.inputs: dict[str, str] = {}
        self.accounts: list[str] = []
        self.periods: list[str] = []
        self._in_period_select = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        if tag == "input" and a.get("name") and "value" in a:
            self.inputs[a["name"]] = a["value"]
        elif tag == "a":
            m = re.search(r"singleAccount\.html\?accountNumber=(\d+)", a.get("href", ""))
            if m and m.group(1) not in self.accounts:
                self.accounts.append(m.group(1))
        elif tag == "select" and a.get("name") == "billingPeriod":
            self._in_period_select = True
        elif tag == "option" and self._in_period_select:
            v = a.get("value", "").strip()
            if v and v.lower() != "current" and v not in self.periods:
                self.periods.append(v)

    def handle_endtag(self, tag: str) -> None:
        if tag == "select":
            self._in_period_select = False


def parse_form(html: str) -> _Form:
    f = _Form()
    f.feed(html)
    return f


def check_page(url: str, body: bytes, signing_in: bool = False) -> None:
    """Raise if Atmos answered with its sign-in or error page instead of what was asked for."""
    low_url = url.lower()
    if "successerrormessage.html" in low_url:
        raise HubError(502, "Atmos Energy's site returned an error page. Try again later.")
    head = body.lstrip()[:60000]
    if head[:9].lower() in (b"<!doctype", b"<html>") or head[:5].lower() == b"<html":
        text = head.decode("utf-8", "replace").lower()
        if any(s in text for s in ERROR_SIGNS):
            raise HubError(401, "Atmos Energy didn't accept the sign-in. Check the email and password.")
        if not signing_in and (any(s in text for s in LOGIN_SIGNS) or "login.html" in low_url):
            raise HubError(401, "Atmos Energy asked to sign in again.")
        if "temporarily unavailable" in text:
            raise HubError(503, "Atmos Energy's account site is temporarily unavailable.")


def _day(value: Any, datemode: int) -> str | None:
    if isinstance(value, float) and value > 20000:
        return xlrd.xldate_as_datetime(value, datemode).date().isoformat()
    text = str(value).strip()
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def _num(value: Any) -> float | None:
    try:
        return float(str(value).replace(",", "").strip())
    except ValueError:
        return None


def parse_daily_xls(content: bytes) -> list[dict]:
    """[{day, ccf, avg_temp_f, billing_month}] from the daily usage spreadsheet (an .xls workbook)."""
    try:
        book = xlrd.open_workbook(file_contents=content.strip())
    except Exception as exc:  # noqa: BLE001 - xlrd raises several kinds
        raise HubError(502, f"Atmos Energy's usage file couldn't be read: {exc}") from exc
    sheet = book.sheet_by_index(0)
    header, cols = None, {}
    for r in range(min(sheet.nrows, 15)):
        names = [str(v).strip().lower() for v in sheet.row_values(r)]
        if "consumption" in names:
            header = r
            cols = {"use": names.index("consumption"),
                    "day": next((i for i, n in enumerate(names) if "date" in n and "charge" not in n), None),
                    "temp": next((i for i, n in enumerate(names) if "avg" in n and "temp" in n), None),
                    "month": next((i for i, n in enumerate(names) if n == "billing month"), None)}
            break
    if header is None or cols["day"] is None:
        raise HubError(502, "Atmos Energy's usage file has no date and consumption columns.")
    rows = []
    for r in range(header + 1, sheet.nrows):
        v = sheet.row_values(r)
        day, use = _day(v[cols["day"]], book.datemode), _num(v[cols["use"]])
        if day is None or use is None:
            continue
        rows.append({"day": day, "ccf": use,
                     "avg_temp_f": _num(v[cols["temp"]]) if cols["temp"] is not None else None,
                     "billing_month": str(v[cols["month"]]).strip() if cols["month"] is not None else None})
    return rows


class AtmosAdapter(Adapter):
    brand = "atmos"
    label = "Atmos Energy"
    renames_on_device = False

    def __init__(self, secrets: Secrets) -> None:
        self.secrets = secrets
        self._http: httpx.AsyncClient | None = None
        self._signed_in = False
        self._last_request = 0.0
        self._lock = asyncio.Lock()
        self._recent: list[dict] = []
        self._at = float("-inf")
        self.accounts: list[str] = []
        self.error: str | None = None

    @property
    def config(self) -> dict:
        return self.secrets.get("atmos") or {}

    @property
    def active(self) -> bool:
        return AVAILABLE and bool(self.config.get("password"))

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=60, follow_redirects=True, headers=HEADERS)
        return self._http

    async def _req(self, method: str, url: str, signing_in: bool = False, **kw) -> httpx.Response:
        wait = GAP - (time.monotonic() - self._last_request)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_request = time.monotonic()
        try:
            r = await self._client().request(method, url, **kw)
        except httpx.HTTPError as exc:
            raise HubError(504, f"Couldn't reach Atmos Energy: {exc}") from exc
        if r.status_code >= 400:
            raise HubError(502, f"Atmos Energy said {r.status_code}")
        check_page(str(r.url), r.content, signing_in)
        return r

    async def _login(self, cfg: dict) -> None:
        if self._http is not None:
            self._http.cookies.clear()
        page = await self._req("GET", LOGIN, signing_in=True)
        form = parse_form(page.text).inputs
        form.update({"username": cfg["email"], "password": cfg["password"], "button.Login": "Login"})
        r = await self._req("POST", AUTH, signing_in=True, data=form, headers={"Referer": LOGIN})
        if "login.html" in str(r.url).lower() or any(x in r.text.lower() for x in LOGIN_SIGNS):
            raise HubError(401, "Atmos Energy didn't accept the sign-in. Check the email and password.")
        self.accounts = parse_form(r.text).accounts
        account = cfg.get("account")
        if len(self.accounts) > 1 and not account:
            raise HubError(409, f"This Atmos login has {len(self.accounts)} accounts. Enter the account number to use.")
        if account:
            if self.accounts and account not in self.accounts:
                raise HubError(400, "That account number isn't on this Atmos login.")
            await self._req("GET", f"{BASE}/accountcenter/landing/singleAccount.html", params={"accountNumber": account})
        await self._req("GET", LANDING)
        self._signed_in = True

    async def _signed(self) -> None:
        if not self._signed_in:
            await self._login(self.config)

    async def _download(self, period: str) -> list[dict]:
        for attempt in range(2):
            await self._signed()
            try:
                r = await self._req("GET", DAILY_XLS, params={"billingPeriod": period}, headers={"Referer": DAILY_PAGE})
                if r.content.lstrip()[:9].lower().startswith((b"<!doctype", b"<html")):
                    # An old session gets a web page here, with no sign that it's about signing in.
                    if attempt == 0:
                        self._signed_in = False
                        continue
                    raise HubError(502, "Atmos Energy sent a web page instead of the usage file.")
                return parse_daily_xls(r.content)
            except HubError as exc:
                if exc.status == 401 and attempt == 0:
                    self._signed_in = False           # session expired: sign in again once
                    continue
                raise
        return []

    async def periods(self) -> list[str]:
        """Past billing periods the site offers, newest first, e.g. "October,2026"."""
        await self._signed()
        r = await self._req("GET", DAILY_PAGE)
        return parse_form(r.text).periods

    async def daily(self, back: int = 1) -> list[dict]:
        """Daily gas for the current billing period and the `back` periods before it, oldest first."""
        async with self._lock:
            periods = ["Current"] + (await self.periods())[:back] if back else ["Current"]
            rows: dict[str, dict] = {}
            for p in reversed(periods):
                try:
                    for row in await self._download(p):
                        rows[row["day"]] = row
                except HubError as exc:
                    if exc.status == 401:
                        raise
                    log.warning("Atmos Energy period %s: %s", p, exc.message)
            out = [rows[d] for d in sorted(rows)]
            if out:
                self._recent, self._at, self.error = out, time.monotonic(), None
            return out

    async def connect(self, email: str, password: str, account: str | None = None) -> dict:
        if not AVAILABLE:
            raise HubError(501, "The hub needs xlrd for Atmos Energy: .venv/bin/pip install -r requirements.txt")
        cfg = {"email": email.strip(), "password": password, "account": (account or "").strip() or None}
        async with self._lock:
            self._signed_in = False
            await self._login(cfg)
        self.secrets.set("atmos", cfg)
        rows = await self.daily(back=0)
        return {"connected": True, "days": len(rows), "accounts": len(self.accounts) or 1}

    async def disconnect(self) -> None:
        self.secrets.set("atmos", None)
        self._signed_in, self._recent = False, []
        if self._http is not None:
            self._http.cookies.clear()

    async def devices(self) -> list[Device]:
        if not self.active:
            return []
        if time.monotonic() - self._at > REFRESH_SECONDS:
            try:
                got = await self.daily(back=0)
            except HubError as exc:
                self.error, got = exc.message, []
            if not got:
                self._at = time.monotonic() - REFRESH_SECONDS + 600   # try again in 10 minutes
        rows = self._recent
        latest = rows[-1] if rows else None
        month = rows[-1].get("billing_month") if rows else None
        period = [r for r in rows if r.get("billing_month") == month] if month else rows
        week = sum(r["ccf"] for r in rows[-7:]) if rows else None
        details = [{"label": label, "value": value} for label, value in (
            ("Latest day", f"{latest['ccf']:g} CCF on {latest['day'][5:]}" if latest else None),
            ("Last 7 days", f"{week:g} CCF" if week is not None else None),
            ("This billing period", f"{sum(r['ccf'] for r in period):g} CCF over {len(period)} days" if period else None),
            ("Average temperature", f"{latest['avg_temp_f']:.0f}°F" if latest and latest.get("avg_temp_f") is not None else None),
        ) if value]
        return [Device(id="atmos:gas", brand=self.brand, kind="meter", name="Gas", model="Atmos Energy", online=bool(rows),
                       details=details, capabilities=[],
                       media=(f"Latest day {latest['ccf']:g} CCF" if latest else self.error or "No usage data yet"))]

    def names(self) -> dict[str, str]:
        return {"atmos:gas": "Gas"} if self.active else {}

    async def status(self) -> dict:
        return {"connected": self.active, "days": len(self._recent), "error": self.error, "available": AVAILABLE}

    async def close(self) -> None:
        if self._http is not None:
            await self._http.aclose()
