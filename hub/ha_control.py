"""Admin → Home Assistant: start, stop and restart it.

Home Assistant runs in a UTM virtual machine on the hub's Mac (docs/PLAN-HOME-ASSISTANT.md).
- Start: boots the virtual machine (`utmctl start`).
- Stop: asks Home Assistant OS to shut down cleanly, which powers the virtual machine off; if Home Assistant doesn't
  answer, or the machine is still running after a minute, the virtual machine is stopped directly.
- Restart: restarts Home Assistant itself (about a minute, the virtual machine keeps running); if Home Assistant
  doesn't answer, the virtual machine is restarted instead.
Which virtual machine is Home Assistant: the one saved in Admin, else the running one with "Home Assistant" in its name.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
from pathlib import Path
from typing import Any

from .models import HubError

log = logging.getLogger(__name__)
UTMCTL = "/Applications/UTM.app/Contents/MacOS/utmctl"
VM_NAME = re.compile(r"^[^\x00-\x1f\"`$\\]{1,100}$")
STOP_WAIT = 60


class HaControl:
    def __init__(self, ha: Any, secrets: Any, utmctl: str | None = None) -> None:
        self.ha = ha
        self.secrets = secrets
        self.utmctl = utmctl or (UTMCTL if Path(UTMCTL).exists() else shutil.which("utmctl"))
        self.busy: str | None = None

    async def _utm(self, *args: str, timeout: float = 60) -> str:
        if not self.utmctl:
            raise HubError(409, "UTM isn't installed on this Mac, so the hub can't start or stop the Home Assistant machine.")
        proc = await asyncio.create_subprocess_exec(self.utmctl, *args, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError as exc:
            proc.kill()
            raise HubError(504, f"UTM didn't answer ({args[0]}).") from exc
        text = out.decode(errors="replace").strip()
        if proc.returncode != 0:
            hint = " Allow the hub to control UTM: System Settings → Privacy & Security → Automation." if "not allowed" in text.lower() or "-1743" in text else ""
            raise HubError(502, f"UTM: {text[-300:] or 'failed'}.{hint}")
        return text

    async def machines(self) -> list[dict]:
        """[{name, status}] from `utmctl list` (UUID, Status, Name columns)."""
        out = await self._utm("list", timeout=20)
        vms = []
        for line in out.splitlines()[1:]:
            parts = line.split(None, 2)
            if len(parts) == 3:
                vms.append({"name": parts[2].strip(), "status": parts[1]})
        return vms

    def _pick(self, vms: list[dict]) -> dict | None:
        saved = self.secrets.get("ha_vm")
        if saved:
            return next((v for v in vms if v["name"] == saved), None)
        named = [v for v in vms if "home assistant" in v["name"].lower()]
        return next((v for v in named if v["status"] == "started"), named[0] if named else None)

    async def status(self) -> dict:
        vms, vm, error = [], None, None
        try:
            vms = await self.machines()
            vm = self._pick(vms)
        except HubError as exc:
            error = exc.message
        return {"connected": self.ha.connected, "version": self.ha.version, "url": self.ha.config.get("url"),
                "entities": len(self.ha.states), "vm": vm, "machines": vms, "saved_vm": self.secrets.get("ha_vm"),
                "utm": bool(self.utmctl), "busy": self.busy, "error": error or self.ha.error}

    def choose(self, name: str | None) -> None:
        if name is not None and not VM_NAME.match(name):
            raise HubError(400, "That isn't a virtual machine name.")
        self.secrets.set("ha_vm", name or None)

    async def _vm(self) -> dict:
        vm = self._pick(await self.machines())
        if vm is None:
            raise HubError(404, "No UTM virtual machine for Home Assistant found. Pick it in Admin → Home Assistant.")
        return vm

    async def _wait(self, name: str, status: str, seconds: float) -> bool:
        for _ in range(int(seconds / 3)):
            vm = next((v for v in await self.machines() if v["name"] == name), None)
            if vm and vm["status"] == status:
                return True
            await asyncio.sleep(3)
        return False

    async def run(self, action: str) -> dict:
        if action not in ("start", "stop", "restart"):
            raise HubError(400, "Start, stop or restart.")
        if self.busy:
            raise HubError(409, f"Already busy: {self.busy}.")
        self.busy = action
        try:
            return await getattr(self, f"_{action}")()
        finally:
            self.busy = None

    async def _start(self) -> dict:
        vm = await self._vm()
        if vm["status"] == "started":
            return {"ok": True, "message": "Home Assistant's machine is already running."}
        await self._utm("start", vm["name"])
        return {"ok": True, "message": "Starting Home Assistant. It answers in about a minute."}

    async def _stop(self) -> dict:
        vm = await self._vm()
        if vm["status"] == "stopped":
            return {"ok": True, "message": "Home Assistant is already stopped."}
        clean = False
        if self.ha.connected:
            try:
                await self.ha._call({"type": "supervisor/api", "endpoint": "/host/shutdown", "method": "post"}, timeout=30)
                clean = await self._wait(vm["name"], "stopped", STOP_WAIT)
            except Exception as exc:  # noqa: BLE001 - fall back to stopping the machine
                log.info("Home Assistant shutdown request: %s", exc)
        if not clean:
            await self._utm("stop", vm["name"])
        return {"ok": True, "message": "Home Assistant shut down cleanly." if clean else "Home Assistant's machine was stopped."}

    async def _restart(self) -> dict:
        if self.ha.connected:
            try:
                await self.ha._call({"type": "call_service", "domain": "homeassistant", "service": "restart"})
                return {"ok": True, "message": "Restarting Home Assistant. It's back in about a minute."}
            except HubError as exc:
                log.info("Home Assistant restart: %s", exc.message)
        vm = await self._vm()
        if vm["status"] == "started":
            await self._utm("stop", vm["name"])
            await self._wait(vm["name"], "stopped", 30)
        await self._utm("start", vm["name"])
        return {"ok": True, "message": "Home Assistant didn't answer, so its machine was restarted. Back in about a minute."}
