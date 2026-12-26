"""Add integrations to Home Assistant from the hub (Settings → Move to Home Assistant → Set up in Home Assistant).

Home Assistant adds an integration through a "config flow": a short series of steps (a form, a "press the bridge
button", a QR code to scan, a sign-in page). The hub drives the same flows through HA's API and shows HA's own
questions, so nothing about a brand's setup is reimplemented here:

- If HA already discovered the brand on the network (Hue, Sonos, Kasa, LG TV, Govee LAN), the hub continues that
  discovered flow; otherwise it starts one.
- Each step is turned into a plain form (labels and help text from HA's own translations).
- What the person types goes straight to HA. The hub never stores or logs it, and HA's answers never echo it.

Community integrations (Lennox S30, Dyson Local) can only be set up once Home Assistant's Marketplace (HACS before 2026.11) has installed them; HA then says
"invalid handler" and the hub says so.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from .adapters.ha_adapter import HA_ONLY_BRANDS
from .models import HubError

log = logging.getLogger(__name__)

# The HA integration the hub sets up for each brand (the first of BRAND_PLATFORMS, except where noted).
HANDLER: dict[str, str] = {
    "hue": "hue", "kasa": "tplink", "sonos": "sonos", "lg": "webostv", "govee": "govee_light_local",
    "ring": "ring", "schlage": "schlage", "ecovacs": "ecovacs", "thinq": "lg_thinq", "tuya": "tuya",
    "rainbird": "rainbird", "nest": "nest", "lennox": "lennoxs30", "dyson": "dyson_local",
}
HACS = {"lennoxs30": "Lennox S30", "dyson_local": "Dyson Local"}
SECRET_NAME = re.compile(r"(?i)pass|token|secret|key|pin|code")
DATA_URI = re.compile(r"data:image/(?:png|svg\+xml|jpeg);base64,[A-Za-z0-9+/=]+")
COMMON_ABORT = {
    "already_configured": "Already set up in Home Assistant.",
    "already_in_progress": "Home Assistant is already setting this up: finish it in Home Assistant, or try again in a minute.",
    "no_devices_found": "Home Assistant found no devices on the network.",
    "cannot_connect": "Home Assistant couldn't connect.",
    "missing_credentials": "This needs application credentials in Home Assistant first (Settings → Devices & services → ⋮ → Application credentials).",
    "reauth_successful": "Signed in again.",
}
COMMON_ERROR = {"cannot_connect": "Couldn't connect. Check the address and that the device is on.",
                "invalid_auth": "Wrong email, password or token.", "unknown": "Something unexpected went wrong."}
FLOW_TTL = 3600


class HaSetup:
    def __init__(self, ha: Any) -> None:
        self.ha = ha
        self._translations: dict[str, dict[str, str]] = {}
        self._started: dict[str, float] = {}       # flow ids this hub started (only those may be cancelled)

    # ---- HA's REST API (config flows) and WebSocket (lists, translations) ----
    async def _rest(self, method: str, path: str, body: dict | None = None) -> Any:
        import aiohttp
        cfg = self.ha.config
        if not cfg.get("token"):
            raise HubError(409, "Connect Home Assistant first.")
        try:
            async with self.ha._session() as session:
                async with session.request(method, cfg["url"] + path, json=body,
                                           headers={"Authorization": f"Bearer {cfg['token']}"},
                                           timeout=aiohttp.ClientTimeout(total=60)) as resp:
                    text = await resp.text()
                    if resp.status == 401:
                        raise HubError(400, "Home Assistant rejected the token. Setting up integrations needs a token from an administrator account.")
                    if resp.status >= 400:
                        msg = text
                        try:
                            msg = (await resp.json(content_type=None)).get("message") or text
                        except Exception:  # noqa: BLE001
                            pass
                        raise HubError(404 if "Invalid handler" in msg else 502, f"Home Assistant: {msg[:300]}")
                    return await resp.json(content_type=None) if text else None
        except HubError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise HubError(504, f"Can't reach Home Assistant at {cfg['url']}.") from exc

    async def entries(self) -> list[dict]:
        """Integrations already set up in HA: [{domain, title, state}]."""
        try:
            found = await self.ha._call({"type": "config_entries/get"})
        except HubError:
            found = await self._rest("GET", "/api/config/config_entries/entry")
        return [{"domain": e.get("domain"), "title": e.get("title"), "state": e.get("state"),
                 "entry_id": e.get("entry_id")} for e in found or []]

    async def discovered(self) -> list[dict]:
        """Flows HA started by itself on finding something on the network (Settings → Devices → Discovered)."""
        flows = await self.ha._call({"type": "config_entries/flow/progress"})
        return [f for f in flows or [] if (f.get("context") or {}).get("source") not in ("user", "reauth", "reconfigure")]

    async def _texts(self, handler: str) -> dict[str, str]:
        if handler not in self._translations:
            try:
                r = await self.ha._call({"type": "frontend/get_translations", "language": "en", "category": "config",
                                         "integration": [handler]})
                self._translations[handler] = (r or {}).get("resources") or {}
            except Exception as exc:  # noqa: BLE001 - labels fall back to field names
                log.debug("translations for %s: %s", handler, exc)
                self._translations[handler] = {}
        return self._translations[handler]

    async def signed_out(self, handler: str | None = None) -> list[dict]:
        """Integrations waiting for a person to sign in again."""
        flows = await self.ha._call({"type": "config_entries/flow/progress"})
        return [f for f in flows or [] if (f.get("context") or {}).get("source") == "reauth" and handler in (None, f.get("handler"))]

    # ---- summary for the checklist ----
    async def overview(self) -> dict[str, dict]:
        """Per brand: the HA integration, what's set up there and what HA has discovered for it."""
        entries = await self.entries()
        try:
            disc, again = await self.discovered(), await self.signed_out()
        except HubError:
            disc, again = [], []
        out = {}
        for brand, handler in HANDLER.items():
            mine = [e for e in entries if e["domain"] == handler]
            out[brand] = {
                "handler": handler, "hacs": HACS.get(handler),
                "entries": [{"title": e["title"], "state": e["state"]} for e in mine],
                "discovered": sum(1 for f in disc if f.get("handler") == handler),
                "sign_in": any(f.get("handler") == handler for f in again),
            }
        return out

    # ---- running a flow ----
    async def start(self, brand: str) -> dict:
        handler = HANDLER.get(brand)
        if not handler:
            raise HubError(400, "Home Assistant has no integration for that brand.")
        self._expire()
        try:
            disc = await self.signed_out(handler) or [f for f in await self.discovered() if f.get("handler") == handler]
        except HubError:
            disc = []
        if disc:
            step = await self._rest("GET", f"/api/config/config_entries/flow/{disc[0]['flow_id']}")
            return await self.describe(step, discovered=len(disc))
        try:
            step = await self._rest("POST", "/api/config/config_entries/flow", {"handler": handler, "show_advanced_options": False})
        except HubError as exc:
            if exc.status == 404 and handler in HACS:
                raise HubError(409, f"{HACS[handler]} isn't installed in Home Assistant. In Home Assistant, Settings → Marketplace, install {HACS[handler]}, "
                                    "restart Home Assistant, then try again.") from exc
            raise
        if step.get("flow_id"):
            self._started[step["flow_id"]] = time.time()
        return await self.describe(step)

    def _check(self, flow_id: str) -> None:
        if not re.fullmatch(r"[0-9A-Za-z]{8,64}", flow_id):
            raise HubError(400, "That isn't a setup step.")

    async def submit(self, flow_id: str, values: dict[str, Any]) -> dict:
        self._check(flow_id)
        step = await self._rest("POST", f"/api/config/config_entries/flow/{flow_id}", values)
        return await self.describe(step)

    async def poll(self, flow_id: str) -> dict:
        self._check(flow_id)
        return await self.describe(await self._rest("GET", f"/api/config/config_entries/flow/{flow_id}"))

    async def cancel(self, flow_id: str) -> None:
        """Only flows the hub started: cancelling a discovered one would make HA forget the discovery."""
        self._check(flow_id)
        if flow_id in self._started:
            self._started.pop(flow_id, None)
            await self._rest("DELETE", f"/api/config/config_entries/flow/{flow_id}")

    def _expire(self) -> None:
        now = time.time()
        for fid, t in list(self._started.items()):
            if now - t > FLOW_TTL:
                self._started.pop(fid, None)

    # ---- turning HA's step into a plain form ----
    async def describe(self, step: dict, discovered: int = 0) -> dict:
        handler = step.get("handler") or ""
        texts = await self._texts(handler)
        base = f"component.{handler}.config"
        sid = step.get("step_id") or ""
        ph = {k: str(v) for k, v in (step.get("description_placeholders") or {}).items()}

        def tr(key: str, default: str = "") -> str:
            text = texts.get(f"{base}.{key}", default) or default
            for k, v in ph.items():
                text = text.replace("{" + k + "}", v)
            return text

        kind = step.get("type")
        out: dict[str, Any] = {"flow_id": step.get("flow_id"), "handler": handler, "type": kind, "step_id": sid,
                               "discovered": discovered, "ha_url": self.ha.config.get("url"),
                               "ha_only": any(HANDLER.get(b) == handler for b in HA_ONLY_BRANDS)}
        if kind == "form":
            desc = tr(f"step.{sid}.description")
            out["images"] = sorted(set(DATA_URI.findall(desc + " " + " ".join(ph.values())))) + qr_images(step.get("data_schema") or [])
            out["title"] = tr(f"step.{sid}.title") or ph.get("name") or handler
            out["description"] = clean_text(desc)
            out["fields"] = fields(step.get("data_schema") or [], lambda n, sec=None: tr(
                f"step.{sid}.sections.{sec}.data.{n}" if sec else f"step.{sid}.data.{n}", n.replace("_", " ").capitalize()),
                lambda n, sec=None: tr(f"step.{sid}.sections.{sec}.data_description.{n}" if sec else f"step.{sid}.data_description.{n}"))
            out["errors"] = {k: tr(f"error.{v}", COMMON_ERROR.get(v, v.replace("_", " "))) for k, v in (step.get("errors") or {}).items()}
            out["last_step"] = step.get("last_step")
        elif kind == "menu":
            opts = step.get("menu_options") or []
            labels = opts if isinstance(opts, dict) else {o: tr(f"step.{sid}.menu_options.{o}", o.replace("_", " ").capitalize()) for o in opts}
            out["title"] = tr(f"step.{sid}.title") or handler
            out["description"] = clean_text(tr(f"step.{sid}.description"))
            out["menu"] = [{"id": k, "label": v} for k, v in labels.items()]
        elif kind in ("external", "external_step"):
            out["type"] = "external"
            out["url"] = step.get("url")
            out["description"] = clean_text(tr(f"step.{sid}.description", "Finish signing in on the page that opens, then come back here."))
        elif kind in ("progress", "show_progress"):
            out["type"] = "progress"
            out["description"] = clean_text(tr(f"progress.{step.get('progress_action')}", "Home Assistant is working on it…"))
        elif kind == "create_entry":
            self._started.pop(step.get("flow_id") or "", None)
            out["title"] = step.get("title") or handler
            out["description"] = f"Added to Home Assistant: {step.get('title') or handler}."
        elif kind == "abort":
            self._started.pop(step.get("flow_id") or "", None)
            reason = step.get("reason") or ""
            out["description"] = clean_text(tr(f"abort.{reason}", COMMON_ABORT.get(reason, reason.replace("_", " ").capitalize())))
            out["reason"] = reason
        return out


def qr_images(schema: list[dict]) -> list[str]:
    """HA leaves drawing a QR code to its own web page; here the hub draws it."""
    import segno
    codes = [(f.get("selector") or {}).get("qr_code") for f in schema]
    level = {"low": "l", "medium": "m", "quartile": "q", "high": "h"}
    return [segno.make_qr(c["data"], error=level.get(c.get("error_correction_level"), "m")).png_data_uri(scale=8, border=4) for c in codes if c and c.get("data")]


def clean_text(text: str) -> str:
    """HA's descriptions are Markdown with the odd image or link; keep the words."""
    text = DATA_URI.sub("", text or "")
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def fields(schema: list[dict], label, helptext, section: str | None = None) -> list[dict]:
    """HA's serialized form schema (voluptuous or selectors) → [{name, label, type, required, default, options, secret}]."""
    out = []
    for f in schema:
        name = f.get("name")
        if not name:
            continue
        if f.get("type") == "expandable":         # a collapsible section: its values go in a nested object
            out += fields(f.get("schema") or [], label, helptext, section=name)
            continue
        sel = f.get("selector") or {}
        kind, options = "text", []
        if f.get("type") in ("integer", "float") or "number" in sel:
            kind = "number"
        elif f.get("type") == "boolean" or "boolean" in sel:
            kind = "boolean"
        elif f.get("type") in ("select", "multi_select") or "select" in sel or "country" in sel or "language" in sel:
            kind = "select"
            raw = f.get("options") or (sel.get("select") or {}).get("options") or (sel.get("country") or {}).get("countries") or []
            if isinstance(raw, dict):
                options = [{"value": str(k), "label": str(v)} for k, v in raw.items()]
            else:
                for o in raw:
                    if isinstance(o, (list, tuple)):
                        options.append({"value": str(o[0]), "label": str(o[1] if len(o) > 1 else o[0])})
                    elif isinstance(o, dict):
                        options.append({"value": str(o.get("value")), "label": str(o.get("label", o.get("value")))})
                    else:
                        options.append({"value": str(o), "label": str(o)})
        elif f.get("type") == "constant" or "qr_code" in sel:         # nothing to fill in (see qr_images)
            continue
        text_type = (sel.get("text") or {}).get("type")
        secret = text_type == "password" or (kind == "text" and bool(SECRET_NAME.search(name)) and "user" not in name.lower())
        default = f.get("default", (f.get("description") or {}).get("suggested_value"))
        out.append({"name": name, "section": section, "label": label(name, section), "help": clean_text(helptext(name, section)),
                    "type": kind, "required": bool(f.get("required")), "options": options, "secret": secret,
                    "default": None if secret else default,
                    "multiple": f.get("type") == "multi_select" or bool((sel.get("select") or {}).get("multiple"))})
    return out
