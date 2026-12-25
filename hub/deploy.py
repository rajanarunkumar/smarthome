"""Changing versions without dropping requests, and going back by itself when the new one doesn't start.

Restart: the process replaces itself (exec) and hands its listening socket to the new code, so requests made
meanwhile wait in the queue instead of being refused.

Guard: the updater writes update.json before restarting into another version. The new version removes it once it has
run for a while. If it can't start, or never gets that far, the previous commit is checked out again and started.
This file is imported before the rest of the hub, so it only uses the standard library.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

REPO = Path(__file__).resolve().parent.parent
FD_ENV = "SMARTHOME_LISTEN_FD"
REHEARSAL_ENV = "SMARTHOME_REHEARSAL"     # a trial copy: answers requests, touches no device and runs no schedule
SETTLE_S = 20                             # running this long counts as started
DEADLINE_S = 240                          # not settled by then: go back
MAX_BOOTS = 2

server = None                             # the uvicorn server, when run as `python -m hub`
_restart = False
_spare: socket.socket | None = None


def rehearsing() -> bool:
    return os.environ.get(REHEARSAL_ENV) == "1"


def _home() -> Path:
    return Path(os.environ.get("SMARTHOME_HOME", Path.home() / ".smarthome"))


def _read(name: str) -> dict | None:
    try:
        return json.loads((_home() / name).read_text())
    except (OSError, ValueError):
        return None


def _write(name: str, data: dict) -> None:
    path = _home() / name
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


# ---- which version this process is ----
_running: dict | None = None


def _git(repo: Path, *args: str) -> str:
    try:
        r = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def name_of(rev: str = "HEAD", repo: Path | None = None) -> str | None:
    """A commit as a person would say it: "v0.7.0" for a release, "v0.7.1 preview 3" for the third change towards the
    next version in the changelog, "v0.7.0 +3" when the changelog has no next version, or the short commit without tags."""
    repo = repo or REPO
    tag, _, rest = _git(repo, "describe", "--tags", "--long", "--match", "v[0-9]*", rev).rpartition("-g")[0].rpartition("-")
    count = int(rest) if rest.isdigit() else 0
    if tag and not count:
        return tag
    log_text = _git(repo, "show", f"{rev}:CHANGELOG.md")
    coming = next((line[3:].split(" ", 1)[0] for line in log_text.splitlines() if line.startswith("## v")), None)
    if tag and coming in (None, tag):
        return f"{tag} +{count}"
    if tag:
        return f"{coming} preview {count}"
    return f"{coming} preview" if coming else _git(repo, "rev-parse", "--short", rev) or None


def running() -> dict:
    """The commit this process was started from. Read once, at the start: a pull changes the files, not the process."""
    global _running
    if _running is None:
        commit, _, subject = _git(REPO, "log", "-1", "--format=%h\x1f%s").partition("\x1f")
        branch = _git(REPO, "rev-parse", "--abbrev-ref", "HEAD")
        _running = {"commit": commit or None, "name": name_of(), "subject": subject, "started": time.time(),
                    "label": branch if branch not in ("", "HEAD") else None}
    return _running


# ---- the guard ----
def expect(before: str, after: str, label: str, packages: bool) -> None:
    """Called just before restarting into another version."""
    _write("update.json", {"from": before, "to": after, "label": label, "packages": packages, "boots": 0, "at": time.time()})


def pending() -> dict | None:
    return _read("update.json")


def last_result() -> dict | None:
    return _read("update-result.json")


def confirm() -> None:
    m = pending()
    if m:
        _write("update-result.json", {"ok": True, "label": m["label"], "to": m["to"], "at": time.time()})
        (_home() / "update.json").unlink(missing_ok=True)
        log.warning("The update to %s is running", m["label"])


def go_back(reason: str, repo: Path = REPO, python: str = sys.executable) -> bool:
    """Check out the version that ran before the update. True when the hub should start over."""
    m = pending()
    if not m:
        return False
    (_home() / "update.json").unlink(missing_ok=True)       # first, so this can never loop
    try:
        subprocess.run(["git", "checkout", "-q", "--detach", m["from"]], cwd=repo, check=True, capture_output=True, timeout=60)
        if m.get("packages"):
            subprocess.run([python, "-m", "pip", "install", "-q", "-r", "requirements.txt"], cwd=repo, check=True,
                           capture_output=True, timeout=900)
        ok = True
    except (OSError, subprocess.SubprocessError) as exc:
        reason, ok = f"{reason} Going back failed too: {exc}", False
    _write("update-result.json", {"ok": False, "label": m["label"], "to": m["to"], "back_to": (name_of(m["from"], repo) or m["from"][:7]) if ok else None,
                                  "reason": reason, "at": time.time()})
    print(f"Update to {m['label']}: {reason} " + (f"Went back to {m['from'][:7]}." if ok else ""), flush=True)
    return ok


def on_boot() -> None:
    m = pending()
    if not m:
        return
    if m["boots"] >= MAX_BOOTS:
        if go_back("It stopped while starting."):
            start_over()
        return
    _write("update.json", {**m, "boots": m["boots"] + 1})

    def watch() -> None:
        time.sleep(DEADLINE_S)
        now = pending()
        if now and now["to"] == m["to"] and go_back(f"It wasn't ready after {DEADLINE_S // 60} minutes."):
            start_over()
    threading.Thread(target=watch, name="update-guard", daemon=True).start()


# ---- the socket ----
def listen(host: str, port: int) -> socket.socket:
    """The socket to serve on: the one the previous process handed over, or a new one."""
    global _spare
    sock, fd = None, os.environ.pop(FD_ENV, None)
    if fd:
        try:
            sock = socket.socket(fileno=int(fd))
            if sock.getsockname()[:2] != (host, port):
                sock.close()
                sock = None
        except (OSError, ValueError):
            sock = None
    if sock is None:
        sock = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(2048)
    _spare = sock.dup()              # uvicorn closes its own copy when it stops; this one keeps the queue open
    return sock


def start_over(repo: Path = REPO) -> None:
    """Replace this process with a fresh one from the files now on disk."""
    env = {**os.environ}
    env.pop(FD_ENV, None)
    main = repo / "hub" / "__main__.py"
    if _spare is not None and main.exists() and "deploy.listen(" in main.read_text():      # an older version opens its own
        os.set_inheritable(_spare.fileno(), True)
        env[FD_ENV] = str(_spare.fileno())
    sys.stdout.flush()
    sys.stderr.flush()
    os.chdir(repo)
    os.execve(sys.executable, [sys.executable, "-m", "hub", *sys.argv[1:]], env)


def request_restart() -> bool:
    """Stop serving, then start over (see hub/__main__.py). False when the hub wasn't started that way."""
    global _restart
    if server is None:
        return False
    _restart = True
    server.should_exit = True
    return True


def restart_requested() -> bool:
    return _restart
