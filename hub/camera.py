"""The DeepLens as a motion camera: the hub long-polls hubcam (deeplens/hubcam.py) for motion events, keeps each
snapshot, and asks the local AI (a "soon" job) what's in it.

The hub connects to the camera; the camera never connects to the hub. A waiting long-poll costs nothing, so an idle
camera means an idle hub. Snapshots go to ~/.smarthome/camera/, keeping the last 7 days (at most 2,000).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .localai import clean_url
from .models import HubError

log = logging.getLogger(__name__)

KEEP_DAYS = 7
KEEP_MAX = 2000
POLL_WAIT = 25
PROMPT = """This is a snapshot from a home security camera, taken because it saw motion.
Reply with JSON only, no other text:
{"people": <number of people>, "vehicles": <number of cars, trucks or bikes>, "animals": <number of animals>,
 "package": <true if a parcel or delivery box is visible>, "summary": "<one short sentence of what is happening>",
 "important": <true only if a person, a vehicle arriving, or a package is visible>}
If nothing is there (light change, leaves, shadows), use zeros, false, and a summary like "No one; light changed"."""


def parse_reply(text: str) -> dict:
    """The model's JSON, tolerating code fences or a sentence around it."""
    m = re.search(r"\{.*\}", text or "", re.S)
    try:
        d = json.loads(m.group(0)) if m else {}
    except ValueError:
        d = {}
    out = {k: int(d.get(k) or 0) if str(d.get(k) or 0).isdigit() else 0 for k in ("people", "vehicles", "animals")}
    out["package"] = bool(d.get("package"))
    out["important"] = bool(d.get("important")) or bool(out["people"] or out["package"])
    out["summary"] = str(d.get("summary") or (text or "").strip())[:300]
    return out


class Camera:
    def __init__(self, secrets, db, folder: Path, jobs=None, http=None) -> None:
        self.secrets, self.db, self.folder, self.jobs = secrets, db, folder, jobs
        self._http = http                     # tests: an object with async get_json(url, token, timeout) / get_bytes
        self.status: dict = {"connected": None, "error": None}
        self._task: asyncio.Task | None = None
        self._session = None
        db.executescript("""
            CREATE TABLE IF NOT EXISTS camera_events (
                id INTEGER PRIMARY KEY, camera_event INTEGER NOT NULL, t TEXT NOT NULL, changed REAL,
                image TEXT, job_id INTEGER, people INTEGER, vehicles INTEGER, animals INTEGER, package INTEGER,
                important INTEGER, summary TEXT, UNIQUE (camera_event));
            CREATE INDEX IF NOT EXISTS camera_events_t ON camera_events(t);
        """)
        db.commit()
        if jobs is not None:
            jobs.handlers.setdefault("camera", jobs.handlers["image"])
            jobs.done_hooks["camera"] = self._on_done

    # ---- settings ----
    @property
    def config(self) -> dict:
        return self.secrets.get("deeplens") or {}

    @property
    def active(self) -> bool:
        return bool(self.config.get("url") and self.config.get("token"))

    async def connect(self, address: str, token: str) -> dict:
        url = clean_url(address if ":" in address.split("//")[-1] else address.rstrip("/") + ":8085")
        health = await self._get_json(url + "/health", token, 6)
        if not health.get("ok"):
            raise HubError(502, "The camera answered but isn't hubcam.")
        self.secrets.set("deeplens", {"url": url, "token": token})
        self.status = {"connected": True, "error": None, "health": health}
        self.start()
        return {"url": url, **health}

    def disconnect(self) -> None:
        self.secrets.set("deeplens", None)
        self.close()
        self.status = {"connected": None, "error": None}

    # ---- HTTP to the camera ----
    async def _session_get(self, url: str, token: str, timeout: float):
        import aiohttp
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=aiohttp.ClientTimeout(total=timeout))

    async def _get_json(self, url: str, token: str, timeout: float) -> dict:
        if self._http:
            return await self._http.get_json(url, token, timeout)
        try:
            async with await self._session_get(url, token, timeout) as r:
                if r.status == 401:
                    raise HubError(400, "The camera rejected the token.")
                if r.status != 200:
                    raise HubError(502, f"The camera said {r.status}.")
                return await r.json(content_type=None)
        except HubError:
            raise
        except asyncio.TimeoutError as exc:
            raise HubError(504, "The camera didn't answer in time.") from exc
        except Exception as exc:  # noqa: BLE001
            raise HubError(504, f"Couldn't reach the camera: {exc}") from exc

    async def _get_bytes(self, url: str, timeout: float = 15) -> bytes:
        cfg = self.config
        if self._http:
            return await self._http.get_bytes(url, cfg["token"], timeout)
        try:
            async with await self._session_get(url, cfg["token"], timeout) as r:
                if r.status != 200:
                    raise HubError(502 if r.status != 404 else 404, f"The camera said {r.status}.")
                return await r.read()
        except HubError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise HubError(504, f"Couldn't reach the camera: {exc}") from exc

    async def snapshot(self) -> bytes:
        if not self.active:
            raise HubError(409, "Connect the camera first (Settings → Camera).")
        return await self._get_bytes(self.config["url"] + "/snapshot.jpg")

    # ---- events ----
    def last_camera_event(self) -> int:
        row = self.db.execute("SELECT max(camera_event) FROM camera_events").fetchone()
        return row[0] or 0

    async def poll_once(self, wait: float = POLL_WAIT) -> int:
        cfg = self.config
        data = await self._get_json(f"{cfg['url']}/events?after={self.last_camera_event()}&wait={wait}", cfg["token"], wait + 10)
        n = 0
        for e in data.get("events") or []:
            try:
                jpeg = await self._get_bytes(f"{cfg['url']}/events/{int(e['id'])}.jpg")
            except HubError as exc:
                if exc.status != 404:
                    raise
                jpeg = None                     # dropped from the camera's memory before we fetched it
            await asyncio.to_thread(self._store, e, jpeg)
            n += 1
        self.status.update(connected=True, error=None, last_poll=time.time())
        return n

    def _store(self, e: dict, jpeg: bytes | None) -> None:
        t = datetime.fromtimestamp(float(e["t"])).isoformat(timespec="seconds")
        path = None
        if jpeg:
            self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            path = self.folder / f"{int(e['id'])}.jpg"
            path.write_bytes(jpeg)
        cur = self.db.execute("INSERT OR IGNORE INTO camera_events (camera_event, t, changed, image) VALUES (?, ?, ?, ?)",
                              (int(e["id"]), t, e.get("changed"), str(path) if path else None))
        self.db.commit()
        if cur.rowcount and path and self.jobs is not None and self.jobs.machines.all():
            job = self.jobs.add("camera", {"prompt": PROMPT, "image_path": str(path), "max_tokens": 300, "event": cur.lastrowid},
                                priority=2, label=f"Camera motion {t[11:16]}")
            self.db.execute("UPDATE camera_events SET job_id = ? WHERE id = ?", (job, cur.lastrowid))
            self.db.commit()
        self._prune()

    async def _on_done(self, job: dict) -> None:
        payload = json.loads(job["payload"])
        r = parse_reply((job.get("result") or {}).get("text", ""))
        self.db.execute("UPDATE camera_events SET people = ?, vehicles = ?, animals = ?, package = ?, important = ?, summary = ? WHERE id = ?",
                        (r["people"], r["vehicles"], r["animals"], int(r["package"]), int(r["important"]), r["summary"], payload["event"]))
        self.db.commit()

    def _prune(self) -> None:
        cutoff = datetime.fromtimestamp(time.time() - KEEP_DAYS * 86400).isoformat(timespec="seconds")
        old = self.db.execute("SELECT id, image FROM camera_events WHERE t < ? OR id NOT IN "
                              "(SELECT id FROM camera_events ORDER BY id DESC LIMIT ?)", (cutoff, KEEP_MAX)).fetchall()
        for row in old:
            if row[1]:
                Path(row[1]).unlink(missing_ok=True)
        if old:
            self.db.executemany("DELETE FROM camera_events WHERE id = ?", [(r[0],) for r in old])
            self.db.commit()

    def events(self, limit: int = 50, important_only: bool = False) -> list[dict]:
        where = "WHERE important = 1" if important_only else ""
        rows = self.db.execute(f"SELECT * FROM camera_events {where} ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["has_image"] = bool(d.pop("image"))
            d["analysed"] = d["summary"] is not None
            out.append(d)
        return out

    def image(self, event_id: int) -> Path:
        row = self.db.execute("SELECT image FROM camera_events WHERE id = ?", (event_id,)).fetchone()
        if not row or not row[0] or not Path(row[0]).exists():
            raise HubError(404, "No snapshot for that event")
        return Path(row[0])

    # ---- loop ----
    def start(self) -> None:
        if self.active and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        backoff = 5
        while self.active:
            try:
                await self.poll_once()
                backoff = 5
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - camera off or unreachable: try again, more slowly
                self.status.update(connected=False, error=getattr(exc, "message", None) or str(exc))
                await asyncio.sleep(backoff)
                backoff = min(300, backoff * 2)

    def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def aclose(self) -> None:
        self.close()
        if self._session is not None:
            await self._session.close()
