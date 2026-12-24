"""Admin → Local AI setup: install Ollama on the hub's own Mac, and download models onto any Mac running Ollama.

Installing: the official macOS app (Ollama-darwin.zip from ollama.com) is downloaded over HTTPS, unzipped with ditto,
and installed only if Apple's code signature check (codesign) and Gatekeeper's notarisation check (spctl) both pass.
It goes to /Applications (or ~/Applications if that isn't writable), with OLLAMA_KEEP_ALIVE set so models leave
memory a few minutes after their last use, and is then opened. Another Mac can't be installed from here: that would
need remote login on it.

Models: Ollama's own POST /api/pull, streamed, so progress shows in the app. Works on any Mac Ollama listens on.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from .models import HubError

log = logging.getLogger(__name__)

DOWNLOAD_URL = "https://ollama.com/download/Ollama-darwin.zip"
LOCAL_URL = "http://127.0.0.1:11434"
KEEP_ALIVE = "5m"
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-/:]{0,99}$")
SUGGESTED = [
    {"model": "gemma4:12b", "for": "Apple-silicon Mac with 32 GB: Ask Home, photos (about 8 GB)"},
    {"model": "gemma4:26b", "for": "64 GB Mac, on the processor: background reviews (about 17 GB)"},
    {"model": "gemma4:e4b", "for": "16 GB Mac, or a fast small model (about 4 GB)"},
]


def app_paths() -> list[Path]:
    return [Path("/Applications/Ollama.app"), Path.home() / "Applications" / "Ollama.app"]


Runner = Callable[..., Any]


async def _run(*args: str, timeout: float = 120) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    return proc.returncode, out.decode(errors="replace").strip()


class OllamaSetup:
    def __init__(self, fetch_json: Callable | None = None, run: Runner | None = None, http: Any = None) -> None:
        self._fetch_json = fetch_json          # (url, timeout) -> dict; shared with Machines
        self._run = run or _run
        self._http = http                      # tests: a fake aiohttp-like session factory
        self.install_state: dict = {"step": None}
        self.pulls: dict[str, dict] = {}       # "url|model" -> progress
        self._tasks: set[asyncio.Task] = set()

    # ---- status ----
    def installed_app(self) -> Path | None:
        return next((p for p in app_paths() if p.exists()), None)

    async def local_status(self) -> dict:
        version = None
        try:
            version = (await self._fetch_json(LOCAL_URL + "/api/version", 3)).get("version")
        except Exception:  # noqa: BLE001 - not running
            pass
        app = self.installed_app()
        return {"mac": platform.system() == "Darwin", "installed": bool(app) or bool(version), "app": str(app) if app else None,
                "running": version is not None, "version": version, "install": self.install_state,
                "suggested": SUGGESTED, "pulls": list(self.pulls.values())}

    # ---- install on this Mac ----
    def start_install(self) -> dict:
        if platform.system() != "Darwin":
            raise HubError(409, "Installing Ollama from the hub works on a Mac only.")
        if self.install_state.get("step") not in (None, "done", "failed"):
            raise HubError(409, "Already installing.")
        self.install_state = {"step": "downloading", "started": time.time(), "bytes": 0, "total": None, "error": None}
        self._spawn(self._install())
        return self.install_state

    def _spawn(self, coro) -> None:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _download(self, url: str, dest: Path) -> None:
        import aiohttp
        session = self._http() if self._http else aiohttp.ClientSession()
        async with session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=1800)) as r:
                if r.status != 200:
                    raise HubError(502, f"ollama.com said {r.status} for the download. Get it from ollama.com/download instead.")
                self.install_state["total"] = int(r.headers.get("Content-Length") or 0) or None
                with open(dest, "wb") as f:
                    async for chunk in r.content.iter_chunked(1 << 20):
                        f.write(chunk)
                        self.install_state["bytes"] += len(chunk)

    async def _install(self) -> None:
        st = self.install_state
        try:
            with tempfile.TemporaryDirectory() as tmp:
                zip_path = Path(tmp) / "Ollama-darwin.zip"
                await self._download(DOWNLOAD_URL, zip_path)
                st["step"] = "checking"
                code, out = await self._run("ditto", "-x", "-k", str(zip_path), str(Path(tmp) / "x"))
                if code:
                    raise HubError(502, f"Couldn't unzip the download: {out[:200]}")
                app = Path(tmp) / "x" / "Ollama.app"
                if not app.exists():
                    raise HubError(502, "The download didn't contain Ollama.app.")
                code, out = await self._run("codesign", "--verify", "--deep", "--strict", str(app))
                if code:
                    raise HubError(502, f"Apple's signature check failed, so nothing was installed: {out[:200]}")
                code, out = await self._run("spctl", "--assess", "--type", "execute", "-v", str(app))
                if code:
                    raise HubError(502, f"Gatekeeper rejected the app, so nothing was installed: {out[:200]}")
                st["signed_by"] = next((l.split("=", 1)[1] for l in out.splitlines() if l.startswith("origin=")), None)
                st["step"] = "installing"
                target = Path("/Applications/Ollama.app")
                if not os.access(target.parent, os.W_OK):
                    target = Path.home() / "Applications" / "Ollama.app"
                    target.parent.mkdir(exist_ok=True)
                if target.exists():
                    shutil.rmtree(target)
                code, out = await self._run("ditto", str(app), str(target))
                if code:
                    raise HubError(502, f"Couldn't copy Ollama to {target.parent}: {out[:200]}")
            st["app"] = str(target)
            st["step"] = "starting"
            await self._run("launchctl", "setenv", "OLLAMA_KEEP_ALIVE", KEEP_ALIVE)
            await self._run("open", "-g", "-a", str(target))
            for _ in range(30):
                await asyncio.sleep(1)
                try:
                    st["version"] = (await self._fetch_json(LOCAL_URL + "/api/version", 2)).get("version")
                    break
                except Exception:  # noqa: BLE001 - still starting
                    continue
            else:
                raise HubError(504, "Ollama was installed but didn't start. Open it from Applications once.")
            st["step"] = "done"
            log.warning("Local AI: installed Ollama %s at %s", st.get("version"), target)
        except Exception as exc:  # noqa: BLE001
            st.update(step="failed", error=getattr(exc, "message", None) or f"{type(exc).__name__}: {exc}")
            log.warning("Local AI: Ollama install failed: %s", st["error"])

    # ---- models on any Mac ----
    def start_pull(self, url: str, model: str, machine_name: str) -> dict:
        if not MODEL_RE.match(model or ""):
            raise HubError(400, "That doesn't look like an Ollama model name (e.g. gemma4:12b).")
        key = f"{url}|{model}"
        current = self.pulls.get(key)
        if current and current["step"] not in ("done", "failed"):
            return current
        self.pulls[key] = {"key": key, "url": url, "machine": machine_name, "model": model, "step": "starting",
                           "completed": 0, "total": None, "error": None, "started": time.time()}
        self._spawn(self._pull(key))
        return self.pulls[key]

    async def _pull(self, key: str) -> None:
        import aiohttp
        p = self.pulls[key]
        try:
            session = self._http() if self._http else aiohttp.ClientSession()
            async with session:
                async with session.post(p["url"] + "/api/pull", json={"model": p["model"], "stream": True},
                                        timeout=aiohttp.ClientTimeout(total=None, sock_read=300)) as r:
                    if r.status != 200:
                        raise HubError(502, f"{p['machine']} said {r.status}")
                    async for line in r.content:
                        if not line.strip():
                            continue
                        msg = json.loads(line)
                        if msg.get("error"):
                            raise HubError(400, msg["error"])
                        p["step"] = msg.get("status") or p["step"]
                        if msg.get("total"):
                            p["total"], p["completed"] = msg["total"], msg.get("completed") or 0
            if p["step"] != "success":
                raise HubError(502, f"The download stopped at “{p['step']}”.")
            p["step"] = "done"
        except Exception as exc:  # noqa: BLE001
            msg = getattr(exc, "message", None) or f"{type(exc).__name__}: {exc}"
            if "file does not exist" in msg or "not found" in msg:
                msg = f"Ollama doesn't have a model called {p['model']}. Check the name at ollama.com/library."
            p.update(step="failed", error=msg)
        p["finished"] = time.time()

    def close(self) -> None:
        for t in list(self._tasks):
            t.cancel()
