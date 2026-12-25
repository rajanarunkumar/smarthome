"""Local AI: the Macs that run models with Ollama, and a priority job queue that spreads work across them.

A thin layer on purpose: each machine is an Ollama server reached over the home network or Tailscale, and the queue
is a SQLite table. Nothing else to install or keep running.

Roles: "quick" machines (the Apple-silicon Mac) answer Ask Home; "background" machines (the Intel Mac with lots of
memory) take queued work; "both" do either. Ollama loads a model when work arrives and frees the memory a few minutes
after the last request (OLLAMA_KEEP_ALIVE on each Mac), so memory is used only while there is work.

Priorities (lower runs first):
  1 now     : asked for by a person; any online machine that has the model.
  2 soon    : event checks ("is that a person?"); background machines, or a quick one when no Ask Home answer
              is running there.
  3 when idle: reviews and summaries; only when nothing above is waiting, the machine has nothing running, the hub
              isn't collecting history, and on a quick machine only when nobody is using the app.
One job per machine at a time. A job whose machine drops off goes back in the queue (3 tries).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import secrets as pysecrets
import time
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

from .models import HubError

log = logging.getLogger(__name__)

ROLES = ("quick", "background", "both")
PRIORITIES = {1: "now", 2: "soon", 3: "when idle"}
STATUS_TTL = 120              # seconds a machine's last check is trusted
CHECK_EVERY = 300             # background re-check of every machine (cheap HTTP, no model work)
MAX_ATTEMPTS = 3
KEEP_JOBS = 500
JOB_TIMEOUT = 600             # a 26B model on CPU describing a photo can take minutes
MAX_IMAGE_BYTES = 8 * 1024 * 1024
URL_RE = re.compile(r"^https?://[A-Za-z0-9.\-\[\]:]+(:\d{2,5})?/?$")


def clean_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if "://" not in url:
        url = "http://" + url
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password or p.path not in ("", "/") \
            or p.query or p.fragment or not URL_RE.match(url):
        raise HubError(400, "Enter the Mac's address and port, like http://127.0.0.1:11434 or http://100.101.102.103:11434.")
    if p.port is None:
        url += ":11434"
    return url


def _gb(n: int | None) -> float | None:
    return round(n / 1e9, 1) if n else None


class Machines:
    """The Ollama servers in Settings → Local AI, with a cached health check."""

    def __init__(self, secrets, fetch: Callable[[str, float], Awaitable[dict]] | None = None) -> None:
        self.secrets = secrets
        self._fetch = fetch or self._http_get
        self.status: dict[str, dict] = {}
        self.inflight: dict[str, int] = {}
        self._session = None

    # ---- settings ----
    def all(self) -> list[dict]:
        return list(self.secrets.get("ai_machines") or [])

    def get(self, machine_id: str) -> dict:
        m = next((m for m in self.all() if m["id"] == machine_id), None)
        if m is None:
            raise HubError(404, "No such machine")
        return m

    async def save(self, name: str, url: str, role: str, model: str | None = None, machine_id: str | None = None) -> dict:
        if role not in ROLES:
            raise HubError(400, f"Role must be one of {', '.join(ROLES)}")
        url = clean_url(url)
        machines = self.all()
        if any(m["url"] == url and m["id"] != machine_id for m in machines):
            raise HubError(409, "That machine is already added.")
        entry = {"id": machine_id or "m_" + pysecrets.token_hex(4), "name": name.strip()[:40] or url, "url": url,
                 "role": role, "model": model or None}
        status = await self.check(entry)          # prove it answers before saving
        if not status["online"]:
            raise HubError(502, f"Couldn't reach Ollama at {url}: {status['error']}")
        if entry["model"] and entry["model"] not in status["models"]:
            raise HubError(400, f"{entry['model']} isn't downloaded on {entry['name']}. Run: ollama pull {entry['model']}")
        if not entry["model"] and status["models"]:
            entry["model"] = status["models"][0]
        if machine_id:
            self.get(machine_id)
            machines = [entry if m["id"] == machine_id else m for m in machines]
        else:
            machines.append(entry)
        self.secrets.set("ai_machines", machines)
        return self.describe(entry)

    def remove(self, machine_id: str) -> None:
        self.get(machine_id)
        self.secrets.set("ai_machines", [m for m in self.all() if m["id"] != machine_id])
        self.status.pop(machine_id, None)

    # ---- health ----
    async def _http_get(self, url: str, timeout: float) -> dict:
        import aiohttp
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        async with self._session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            if r.status != 200:
                raise HubError(502, f"HTTP {r.status}")
            return await r.json(content_type=None)

    async def check(self, m: dict) -> dict:
        t0 = time.monotonic()
        try:
            tags = await self._fetch(m["url"] + "/api/tags", 5)
            try:
                ps = await self._fetch(m["url"] + "/api/ps", 5)
            except Exception:  # noqa: BLE001 - older Ollama: no /api/ps
                ps = {"models": []}
            models = sorted(x.get("name") or x.get("model") for x in tags.get("models") or [] if x.get("name") or x.get("model"))
            sizes = {x.get("name"): _gb(x.get("size")) for x in tags.get("models") or []}
            loaded = [{"model": x.get("name") or x.get("model"), "memory_gb": _gb(x.get("size_vram") or x.get("size")),
                       "until": x.get("expires_at")} for x in ps.get("models") or []]
            st = {"online": True, "models": models, "sizes": sizes, "loaded": loaded, "error": None,
                  "ms": round((time.monotonic() - t0) * 1000)}
        except Exception as exc:  # noqa: BLE001 - offline, wrong port, not Ollama
            msg = getattr(exc, "message", None) or str(exc) or type(exc).__name__
            if "Cannot connect" in msg or "Connect call failed" in msg or "ConnectionRefused" in type(exc).__name__:
                msg = "nothing answered on that address and port (is Ollama running and listening there?)"
            elif isinstance(exc, asyncio.TimeoutError):
                msg = "no answer within 5 seconds"
            st = {"online": False, "models": [], "sizes": {}, "loaded": [], "error": msg}
        st["checked"] = time.time()
        if m.get("id"):
            self.status[m["id"]] = st
        return st

    async def status_of(self, m: dict, fresh: bool = False) -> dict:
        st = self.status.get(m["id"])
        if fresh or not st or time.time() - st["checked"] > STATUS_TTL:
            st = await self.check(m)
        return st

    def mark_offline(self, machine_id: str, error: str) -> None:
        st = self.status.setdefault(machine_id, {"models": [], "sizes": {}, "loaded": []})
        st.update(online=False, error=error, checked=time.time())

    def describe(self, m: dict) -> dict:
        st = self.status.get(m["id"]) or {}
        return {**m, "online": st.get("online"), "models": st.get("models", []), "sizes": st.get("sizes", {}),
                "loaded": st.get("loaded", []), "error": st.get("error"), "busy": self.inflight.get(m["id"], 0),
                "checked": st.get("checked"), "ms": st.get("ms")}

    async def check_all(self) -> list[dict]:
        machines = self.all()
        await asyncio.gather(*(self.check(m) for m in machines))
        return [self.describe(m) for m in machines]

    # ---- choosing ----
    def models(self, roles: tuple[str, ...] = ROLES) -> dict[str, list[str]]:
        """Downloaded model -> names of the machines (with these roles) that have it, from the last checks."""
        out: dict[str, list[str]] = {}
        for m in self.all():
            if m["role"] in roles:
                for model in (self.status.get(m["id"]) or {}).get("models", []):
                    out.setdefault(model, []).append(m["name"])
        return out

    def default_model(self, role: str) -> str | None:
        """The model set on the first online machine for this kind of work."""
        prefer = ("quick", "both") if role == "quick" else ("background", "both", "quick")
        for r in prefer:
            for m in self.all():
                if m["role"] == r and m.get("model") and (self.status.get(m["id"]) or {}).get("online", True):
                    return m["model"]
        return None

    def candidates(self, model: str | None, prefer: tuple[str, ...]) -> list[dict]:
        """Online machines that have the model (or, with no model, their own default), best first: by role
        preference, then fewest running, then fastest last check."""
        out = []
        for m in self.all():
            st = self.status.get(m["id"]) or {}
            if st.get("online") is False:
                continue
            if model and st.get("models") and model not in st["models"]:
                continue
            if not model and not m.get("model"):
                continue
            rank = prefer.index(m["role"]) if m["role"] in prefer else len(prefer)
            out.append((rank, self.inflight.get(m["id"], 0), st.get("ms") or 999, m))
        return [m for *_, m in sorted(out, key=lambda x: x[:3])]

    # ---- finding Ollama on the tailnet and the home network ----
    async def discover(self, lan: bool = False, runner: Callable[[], Awaitable[dict | None]] | None = None) -> dict:
        """Look for Ollama (port 11434) on this Mac, every online machine in the tailnet, and optionally every address
        on this Mac's home network (/24). Read-only: one GET /api/tags per address."""
        targets: dict[str, dict] = {"127.0.0.1": {"name": "This Mac (the hub)", "source": "this Mac", "os": None}}
        notes = []
        status = await (runner or tailscale_status)()
        if status is None:
            notes.append("Tailscale isn't installed or isn't running on the hub's Mac, so only this Mac"
                         + (" and the home network were" if lan else " was") + " searched.")
        else:
            for peer in [*(status.get("Peer") or {}).values()]:
                ip = next((i for i in peer.get("TailscaleIPs") or [] if "." in i), None)
                if ip and peer.get("Online", True):
                    targets[ip] = {"name": peer.get("HostName") or (peer.get("DNSName") or ip).split(".")[0],
                                   "source": "Tailscale", "os": peer.get("OS")}
            me = status.get("Self") or {}
            for ip in me.get("TailscaleIPs") or []:
                if "." in ip:
                    targets.pop(ip, None)            # this Mac is already 127.0.0.1
        if lan:
            net = home_network()
            if net:
                for i in range(1, 255):
                    targets.setdefault(f"{net}.{i}", {"name": f"{net}.{i}", "source": "home network", "os": None})
            else:
                notes.append("Couldn't tell which home network the hub's Mac is on.")
        added = {m["url"] for m in self.all()}
        sem = asyncio.Semaphore(64)

        async def probe(ip: str, info: dict) -> dict | None:
            url = f"http://{ip}:11434"
            async with sem:
                try:
                    tags = await self._fetch(url + "/api/tags", 2 if info["source"] == "home network" else 4)
                except Exception:  # noqa: BLE001 - nothing there, or not Ollama
                    return None
            if not isinstance(tags, dict) or "models" not in tags:
                return None
            models = sorted(x.get("name") or x.get("model") for x in tags.get("models") or [] if x.get("name") or x.get("model"))
            return {**info, "address": url, "models": models, "added": url in added,
                    "suggested_role": "quick" if ip == "127.0.0.1" else "background"}

        t0 = time.monotonic()
        found = [r for r in await asyncio.gather(*(probe(ip, info) for ip, info in targets.items())) if r]
        tailnet_names = {r["name"] for r in found if r["source"] == "Tailscale"}
        searched_tailnet = sum(1 for t in targets.values() if t["source"] == "Tailscale")
        if status is not None and searched_tailnet and not tailnet_names:
            notes.append("No Mac in the tailnet answered on port 11434. On the other Mac, set OLLAMA_HOST to its "
                         "Tailscale address (see below) and restart Ollama.")
        return {"found": found, "searched": len(targets), "tailnet_machines": searched_tailnet,
                "seconds": round(time.monotonic() - t0, 1), "notes": notes}

    def client(self, m: dict) -> Any:
        """An OpenAI-compatible client for this machine's Ollama (Ollama serves the same chat API at /v1)."""
        import openai
        return openai.AsyncOpenAI(base_url=m["url"] + "/v1", api_key="ollama", timeout=JOB_TIMEOUT, max_retries=0)

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()


TAILSCALE_PATHS = ("tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale", "/usr/local/bin/tailscale",
                   "/opt/homebrew/bin/tailscale")


async def tailscale_status() -> dict | None:
    """`tailscale status --json` on the hub's Mac: the tailnet's machines and their addresses. None if unavailable."""
    import shutil
    for exe in TAILSCALE_PATHS:
        path = shutil.which(exe) or (exe if exe.startswith("/") and Path(exe).exists() else None)
        if not path:
            continue
        try:
            proc = await asyncio.create_subprocess_exec(path, "status", "--json", stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(proc.communicate(), 10)
            if proc.returncode == 0:
                return json.loads(out)
        except (OSError, ValueError, asyncio.TimeoutError):
            continue
    return None


def home_network() -> str | None:
    """The first three parts of this Mac's private IPv4 address (e.g. "10.0.0"), from the route it would use to reach
    the internet. Nothing is sent."""
    import ipaddress
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 9))         # TEST-NET address; UDP connect sends nothing
            ip = sock.getsockname()[0]
    except OSError:
        return None
    addr = ipaddress.ip_address(ip)
    home = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
    return ip.rsplit(".", 1)[0] if any(addr in n for n in home) else None


# ---------------------------------------------------------------------------------------------- the job queue
Handler = Callable[[dict, Any, str], Awaitable[Any]]      # (payload, client, model) -> JSON-able result


# What the job running in this task is doing, for the AI jobs screen: set by JobQueue._run, updated by the handler.
PROGRESS: ContextVar[dict | None] = ContextVar("ai_job_progress", default=None)


def progress(**kw) -> None:
    """Handlers call this to say what they're doing (phase="reading the photo", ...)."""
    live = PROGRESS.get()
    if live is not None:
        live.update(kw)


async def run_prompt(payload: dict, client: Any, model: str) -> dict:
    """Kind "prompt": text in, text out. Kind "image": a photo (path or base64) and a question.
    Streams the answer, so the AI jobs screen can show it being written."""
    content: Any = payload["prompt"]
    if payload.get("image_b64") or payload.get("image_path"):
        raw = base64.b64decode(payload["image_b64"]) if payload.get("image_b64") else Path(payload["image_path"]).read_bytes()
        if len(raw) > MAX_IMAGE_BYTES:
            raise HubError(413, "The image is too large")
        mime = "image/png" if raw[:4] == b"\x89PNG" else "image/jpeg"
        content = [{"type": "text", "text": payload["prompt"]},
                   {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(raw).decode()}"}}]
    messages = ([{"role": "system", "content": payload["system"]}] if payload.get("system") else []) + \
        [{"role": "user", "content": content}]
    t0 = time.monotonic()
    live = PROGRESS.get()
    progress(phase="loading the model and reading the photo" if isinstance(content, list) else "loading the model and reading the prompt")
    r = await client.chat.completions.create(model=model, messages=messages, max_tokens=payload.get("max_tokens", 1500), stream=True)
    if hasattr(r, "choices"):          # a client that doesn't stream
        text = (r.choices[0].message.content or "").strip()
        usage = getattr(r, "usage", None)
        return {"text": text, "seconds": round(time.monotonic() - t0, 1),
                "tokens": getattr(usage, "completion_tokens", None) if usage else None}
    parts: list[str] = []
    chunks, usage, first = 0, None, None
    async for chunk in r:
        usage = getattr(chunk, "usage", None) or usage
        delta = chunk.choices[0].delta.content if getattr(chunk, "choices", None) else None
        if not delta:
            continue
        if first is None:
            first = time.monotonic() - t0
            progress(phase="writing", first_token_s=round(first, 1))
        parts.append(delta)
        chunks += 1
        if live is not None:
            writing = time.monotonic() - t0 - first
            live.update(tokens=chunks, tok_s=round(chunks / writing, 1) if writing > 0.5 else None,
                        tail="".join(parts)[-600:])
    text = "".join(parts).strip()
    return {"text": text, "seconds": round(time.monotonic() - t0, 1), "first_token_s": round(first, 1) if first is not None else None,
            "tokens": getattr(usage, "completion_tokens", None) or chunks}


class JobQueue:
    def __init__(self, db, machines: Machines, gates: Callable[[], dict] | None = None) -> None:
        self.db, self.machines = db, machines
        self.gates = gates or (lambda: {"chat_running": False, "collecting": False, "in_use": False})
        self.handlers: dict[str, Handler] = {"prompt": run_prompt, "image": run_prompt}
        self.done_hooks: dict[str, Callable[[dict], Awaitable[None]]] = {}
        db.executescript("""
            CREATE TABLE IF NOT EXISTS ai_jobs (
                id INTEGER PRIMARY KEY, kind TEXT NOT NULL, priority INTEGER NOT NULL, label TEXT,
                payload TEXT NOT NULL, model TEXT, used_model TEXT, status TEXT NOT NULL DEFAULT 'queued',
                machine TEXT, created TEXT NOT NULL, started TEXT, finished TEXT, attempts INTEGER NOT NULL DEFAULT 0,
                result TEXT, error TEXT);
            CREATE INDEX IF NOT EXISTS ai_jobs_queue ON ai_jobs(status, priority, id);
        """)
        cols = {r[1] for r in db.execute("PRAGMA table_info(ai_jobs)")}
        if "used_model" not in cols:
            db.execute("ALTER TABLE ai_jobs ADD COLUMN used_model TEXT")
        if "events" not in cols:
            db.execute("ALTER TABLE ai_jobs ADD COLUMN events TEXT")   # JSON [[iso time, text], ...]: the job's timeline
        # A restart mid-job: put it back in the queue.
        db.execute("UPDATE ai_jobs SET status = 'queued', machine = NULL, started = NULL WHERE status = 'running'")
        db.commit()
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._checker: asyncio.Task | None = None
        self._running: dict[int, asyncio.Task] = {}
        self.live: dict[int, dict] = {}       # running job id -> what it's doing now (phase, tokens, text so far)

    # ---- producers ----
    def add(self, kind: str, payload: dict, priority: int = 3, label: str | None = None, model: str | None = None) -> int:
        if kind not in self.handlers:
            raise HubError(400, f"Unknown job kind {kind}")
        if priority not in PRIORITIES:
            raise HubError(400, "Priority must be 1, 2 or 3")
        now = datetime.now().isoformat(timespec="seconds")
        cur = self.db.execute("INSERT INTO ai_jobs (kind, priority, label, payload, model, created, events) VALUES (?, ?, ?, ?, ?, ?, ?)",
                              (kind, priority, (label or kind)[:120], json.dumps(payload), model, now,
                               json.dumps([[now, f"Queued ({PRIORITIES[priority]})" + (f" for {model}" if model else "")]])))
        self.db.commit()
        self._wake.set()
        return cur.lastrowid

    def event(self, job_id: int, text: str) -> None:
        row = self.db.execute("SELECT events FROM ai_jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            return
        ev = json.loads(row[0] or "[]")[-40:]
        ev.append([datetime.now().isoformat(timespec="seconds"), text])
        self.db.execute("UPDATE ai_jobs SET events = ? WHERE id = ?", (json.dumps(ev), job_id))

    def get(self, job_id: int) -> dict:
        """One job in full: its timeline, the prompt (never the image) and the whole answer."""
        row = self.db.execute("SELECT * FROM ai_jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise HubError(404, "No such job")
        d = self._row(row, full=True)
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            payload = {}
        d["prompt"] = str(payload.get("prompt", ""))[:4000]
        d["system"] = str(payload.get("system", ""))[:2000] or None
        d["has_image"] = bool(payload.get("image_b64") or payload.get("image_path"))
        if d["status"] == "queued":
            d.update(self._queue_info().get(job_id, {}))
        return d

    def _row(self, row, full: bool = False) -> dict:
        d = dict(row)
        d.pop("payload", None)               # may hold an image; never sent to the app
        d["result"] = json.loads(d["result"]) if d.get("result") else None
        if d["result"] and not full and isinstance(d["result"].get("text"), str):
            d["result"] = {**d["result"], "text": d["result"]["text"][:300]}
        d["events"] = json.loads(d["events"]) if d.get("events") else []
        if not full:
            d["events"] = d["events"][-1:]
        d["priority_label"] = PRIORITIES.get(d["priority"])
        live = self.live.get(d["id"])
        if d["status"] == "running" and live is not None:
            d["live"] = {**live, "elapsed_s": round(time.monotonic() - live["t0"], 1)}
            d["live"].pop("t0", None)
        return d

    def _queue_info(self) -> dict[int, dict]:
        """Each queued job's place in line and why it isn't running yet."""
        rows = self.db.execute("SELECT id, priority, model FROM ai_jobs WHERE status = 'queued' ORDER BY priority, id").fetchall()
        out: dict[int, dict] = {}
        for pos, r in enumerate(rows, 1):
            out[r["id"]] = {"position": pos, "ahead": pos - 1, "why": self._why(r["priority"], r["model"], pos > 1)}
        return out

    def recent(self, limit: int = 100, status: str | None = None) -> dict:
        where, params = ("WHERE status = ?", [status]) if status else ("", [])
        rows = self.db.execute(f"SELECT * FROM ai_jobs {where} ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END, "
                               f"CASE WHEN status IN ('running','queued') THEN priority ELSE 0 END, id DESC LIMIT ?",
                               [*params, limit]).fetchall()
        counts = {r[0]: r[1] for r in self.db.execute("SELECT status, COUNT(*) FROM ai_jobs GROUP BY status")}
        info = self._queue_info()
        jobs = [{**self._row(r), **info.get(r["id"], {})} for r in rows]
        done = self.db.execute("SELECT started, finished, result FROM ai_jobs WHERE status = 'done' AND started IS NOT NULL "
                               "ORDER BY id DESC LIMIT 20").fetchall()
        secs = [(datetime.fromisoformat(f) - datetime.fromisoformat(s)).total_seconds() for s, f, _ in done if f]
        return {"jobs": jobs, "counts": counts, "waiting_because": self.waiting_because(),
                "typical_s": round(sorted(secs)[len(secs) // 2]) if secs else None}

    def cancel(self, job_id: int) -> None:
        job = self.get(job_id)
        if job["status"] == "running" and job_id in self._running:
            self._running[job_id].cancel()
        if job["status"] in ("queued", "running"):
            self.db.execute("UPDATE ai_jobs SET status = 'cancelled', finished = ? WHERE id = ?",
                            (datetime.now().isoformat(timespec="seconds"), job_id))
            if job["status"] == "queued":
                self.event(job_id, "Cancelled before it started")
            self.db.commit()

    def retry(self, job_id: int) -> None:
        if self.get(job_id)["status"] not in ("failed", "cancelled"):
            raise HubError(409, "Only failed or cancelled jobs can be retried")
        self.db.execute("UPDATE ai_jobs SET status = 'queued', attempts = 0, error = NULL, machine = NULL WHERE id = ?", (job_id,))
        self.event(job_id, "Queued again (Retry)")
        self.db.commit()
        self._wake.set()

    # ---- scheduling ----
    def _allowed(self, priority: int, m: dict, gates: dict, higher_waiting: bool) -> bool:
        busy = self.machines.inflight.get(m["id"], 0) > 0
        if busy:
            return False                      # one job (or Ask Home answer) per machine at a time
        if priority == 1:
            return True
        quick = m["role"] == "quick"
        if priority == 2:
            return not (quick and gates.get("chat_running"))
        # priority 3: only in quiet times
        if higher_waiting or gates.get("collecting") or gates.get("chat_running"):
            return False
        return not (quick and gates.get("in_use"))

    def waiting_because(self) -> str | None:
        """Why queued work isn't running, for Admin."""
        queued = self.db.execute("SELECT priority, model FROM ai_jobs WHERE status = 'queued' ORDER BY priority, id LIMIT 1").fetchone()
        if not queued:
            return None
        return self._why(queued[0], queued[1], False)

    def _why(self, prio: int, model: str | None, behind: bool) -> str | None:
        if not self.machines.all():
            return "No local AI machine is set up (More → Local AI)."
        cands = self.machines.candidates(model or self.machines.default_model("background"), ("background", "both", "quick"))
        if not cands:
            return f"No online machine has {model or 'a model'} downloaded."
        g = self.gates()
        if prio == 3 and g.get("collecting"):
            return "Waiting for the history collection to finish."
        if prio == 3 and g.get("chat_running"):
            return "Waiting for an Ask Home answer to finish."
        if prio == 3 and all(m["role"] == "quick" for m in cands) and g.get("in_use"):
            return "Waiting until nobody is using the app (only the quick Mac has this model)."
        if all(self.machines.inflight.get(m["id"], 0) for m in cands):
            return "Every machine that can do it is busy." + (" Jobs ahead of it go first." if behind else "")
        if behind:
            return "Jobs ahead of it go first."
        return "Starting…"

    def _next(self) -> tuple[dict, dict, str] | None:
        gates = self.gates()
        rows = self.db.execute("SELECT * FROM ai_jobs WHERE status = 'queued' ORDER BY priority, id LIMIT 50").fetchall()
        best_waiting = min((r["priority"] for r in rows), default=None)
        for r in rows:
            model = r["model"]
            prefer = ("background", "both", "quick") if r["priority"] > 1 else ("quick", "both", "background")
            for m in self.machines.candidates(model, prefer):
                if self._allowed(r["priority"], m, gates, higher_waiting=best_waiting is not None and best_waiting < r["priority"]):
                    return dict(r), m, model or m["model"]
            if r["priority"] < 3:
                continue                      # a blocked urgent job doesn't stop others on other machines
        return None

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())
        self._checker = asyncio.create_task(self._check_loop())

    def poke(self) -> None:
        self._wake.set()

    async def _check_loop(self) -> None:
        while True:
            try:
                if self.machines.all():
                    await self.machines.check_all()
                    self._wake.set()
            except Exception as exc:  # noqa: BLE001
                log.debug("Local AI check: %s", exc)
            await asyncio.sleep(CHECK_EVERY)

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=30)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
            try:
                while (picked := self._next()) is not None:
                    job, m, model = picked
                    self._launch(job, m, model)
            except Exception as exc:  # noqa: BLE001 - keep the queue alive
                log.warning("Local AI queue: %s", exc)

    def _launch(self, job: dict, m: dict, model: str) -> None:
        self.db.execute("UPDATE ai_jobs SET status = 'running', machine = ?, used_model = ?, started = ?, attempts = attempts + 1 WHERE id = ?",
                        (m["name"], model, datetime.now().isoformat(timespec="seconds"), job["id"]))
        self.db.commit()
        self.event(job["id"], f"Started on {m['name']} with {model}" + (f" (try {job['attempts'] + 1})" if job["attempts"] else ""))
        self.db.commit()
        self.machines.inflight[m["id"]] = self.machines.inflight.get(m["id"], 0) + 1
        self.live[job["id"]] = {"t0": time.monotonic(), "phase": "sending to the machine", "tokens": 0, "tok_s": None, "tail": ""}
        self._running[job["id"]] = asyncio.create_task(self._run(job, m, model))

    async def _run(self, job: dict, m: dict, model: str) -> None:
        import openai
        status, result, error = "done", None, None
        PROGRESS.set(self.live.get(job["id"]))
        try:
            payload = json.loads(job["payload"])
            result = await asyncio.wait_for(self.handlers[job["kind"]](payload, self.machines.client(m), model), JOB_TIMEOUT)
        except asyncio.CancelledError:
            status, error = "cancelled", "Cancelled"
        except (openai.APIConnectionError, asyncio.TimeoutError, ConnectionError) as exc:
            self.machines.mark_offline(m["id"], "dropped off during a job")
            attempts = job["attempts"] + 1
            status = "queued" if attempts < MAX_ATTEMPTS else "failed"
            error = f"{m['name']} didn't answer ({type(exc).__name__})"
        except openai.NotFoundError:
            status, error = "failed", f"{model} isn't downloaded on {m['name']}"
        except Exception as exc:  # noqa: BLE001
            status, error = "failed", getattr(exc, "message", None) or f"{type(exc).__name__}: {exc}"
        finally:
            self.machines.inflight[m["id"]] = max(0, self.machines.inflight.get(m["id"], 1) - 1)
            self._running.pop(job["id"], None)
            live = self.live.pop(job["id"], None)
        current = self.db.execute("SELECT status FROM ai_jobs WHERE id = ?", (job["id"],)).fetchone()
        if current and current[0] == "cancelled":
            status = "cancelled"
        took = f" after {time.monotonic() - live['t0']:.0f} s" if live else ""
        self.event(job["id"], {"done": f"Finished{took}" + (f", {result.get('tokens')} tokens" if isinstance(result, dict) and result.get("tokens") else ""),
                               "queued": f"{error}{took}: back in the queue", "cancelled": f"Cancelled{took}"}.get(status, f"Failed{took}: {error}"))
        self.db.execute("UPDATE ai_jobs SET status = ?, finished = ?, result = ?, error = ?, machine = CASE WHEN ? = 'queued' THEN NULL ELSE machine END WHERE id = ?",
                        (status, None if status == "queued" else datetime.now().isoformat(timespec="seconds"),
                         json.dumps(result) if result is not None else None, error, status, job["id"]))
        self.db.execute("DELETE FROM ai_jobs WHERE status IN ('done','failed','cancelled') AND id NOT IN "
                        "(SELECT id FROM ai_jobs WHERE status IN ('done','failed','cancelled') ORDER BY id DESC LIMIT ?)", (KEEP_JOBS,))
        self.db.commit()
        if status == "done" and job["kind"] in self.done_hooks:
            try:
                await self.done_hooks[job["kind"]]({**job, "result": result})
            except Exception as exc:  # noqa: BLE001
                log.warning("Local AI job %s follow-up: %s", job["id"], exc)
        self._wake.set()

    async def drain(self) -> None:
        """Tests: wait for the jobs running now."""
        while self._running:
            await asyncio.gather(*list(self._running.values()), return_exceptions=True)

    def close(self) -> None:
        for t in (self._task, self._checker, *self._running.values()):
            if t is not None:
                t.cancel()
