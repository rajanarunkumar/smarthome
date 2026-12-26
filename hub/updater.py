"""Update the hub from Admin: see which branch and commit it runs, fetch, switch branch, pull, install new
requirements, and restart.

Only fast-forward pulls: if the Mac's copy has commits or edits of its own, the update stops and says so
instead of merging or discarding anything.

Blue/green: the new version is first checked out beside the running one and started on a spare port, with a copy of
the database and no accounts. Only if it answers does the hub switch to it (hub/deploy.py keeps the socket open during
the switch, and goes back to the previous version if the new one can't start).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import signal
import socket
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

import httpx

from . import deploy
from .config import data_dir
from .models import HubError

log = logging.getLogger(__name__)

REPO = Path(__file__).resolve().parent.parent
SERVICE_LABEL = "local.smarthome.hub"
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,120}$")
TAG_RE = re.compile(r"^v\d+\.\d+\.\d+$")


def changelog_section(text: str, version: str) -> tuple[str | None, str]:
    """The heading after "## <version>" and the notes under it, from a CHANGELOG.md."""
    title, lines, on = None, [], False
    for line in text.splitlines():
        if line.startswith("## v"):
            if on:
                break
            if line[3:].split(" ", 1)[0] == version:
                on, title = True, line[3:].strip()
                continue
        elif on:
            lines.append(line)
    return title, "\n".join(lines).strip()


def version_key(tag: str) -> tuple[int, ...]:
    return tuple(int(x) for x in tag[1:].split("."))


def new_notes(ours: str, base: str) -> tuple[str | None, str]:
    """What a branch adds to CHANGELOG.md: its newest section, or only the entries the base doesn't have in it."""
    head = next((line[3:].split(" ", 1)[0] for line in ours.splitlines() if line.startswith("## v")), None)
    if head is None:
        return None, ""
    title, notes = changelog_section(ours, head)
    _, had = changelog_section(base, head)
    if not had:
        return title, notes

    def entries(text: str) -> list[str]:
        out: list[str] = []
        for line in text.splitlines():
            if line.startswith((" ", "\t")) and out:
                out[-1] += "\n" + line
            elif line.strip():
                out.append(line)
        return out
    old = set(entries(had))
    fresh = [e for e in entries(notes) if e not in old]
    return (title, "\n".join(fresh)) if any(not e.startswith("#") for e in fresh) else (None, "")


GIT_TIMEOUT = 90
PIP_TIMEOUT = 900
REHEARSAL_S = 60          # how long the new version gets to answer on the spare port


class Updater:
    def __init__(self, repo: Path = REPO, python: str = sys.executable) -> None:
        self.repo = repo
        self.python = python
        self.job: dict | None = None      # the running or last update: {"state", "log", "started", ...}
        self._task: asyncio.Task | None = None

    async def _run(self, *args: str, timeout: float = GIT_TIMEOUT, check: bool = True) -> str:
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=self.repo, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})   # never wait for a password prompt
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError as exc:
            proc.kill()
            raise HubError(504, f"{' '.join(args[:2])} took too long.") from exc
        text = out.decode(errors="replace").strip()
        if check and proc.returncode != 0:
            raise HubError(502, f"{' '.join(args[:3])} failed: {text[-400:]}")
        return text

    async def git(self, *args: str, check: bool = True) -> str:
        return await self._run("git", *args, check=check)

    async def status(self, fetch: bool = True) -> dict:
        if not (self.repo / ".git").exists():
            raise HubError(409, "The hub isn't running from a git checkout, so it can't update itself.")
        fetch_error = None
        if fetch:
            try:
                await self.git("fetch", "--prune", "origin")
                await self.git("fetch", "--tags", "--force", "origin")
            except HubError as exc:
                fetch_error = exc.message
        branch = await self.git("rev-parse", "--abbrev-ref", "HEAD")
        releases = await self.releases()
        running_release = await self.git("describe", "--tags", "--exact-match", "--match", "v*", "HEAD", check=False)
        running_release = running_release if TAG_RE.match(running_release or "") else None
        head = await self.git("log", "-1", "--format=%h\x1f%s\x1f%cr")
        short, subject, when = (head.split("\x1f") + ["", "", ""])[:3]
        dirty = [line[3:] for line in (await self.git("status", "--porcelain", "--untracked-files=no")).splitlines() if line.strip()]
        refs = await self.git("for-each-ref", "--sort=-committerdate", "--format=%(refname:short)\x1f%(committerdate:relative)\x1f%(subject)",
                              "refs/remotes/origin")
        branches = []
        for line in refs.splitlines():
            name, rel, subj = (line.split("\x1f") + ["", "", ""])[:3]
            name = name.removeprefix("origin/")
            if name in ("HEAD", "origin") or not BRANCH_RE.match(name):
                continue
            branches.append({"name": name, "updated": rel, "subject": subj[:100], "new": 0, "version": None})
        for b in branches[:40]:                       # what each has that the running version doesn't: a preview to try
            new = await self.git("rev-list", "--count", f"HEAD..origin/{b['name']}", check=False)
            if new.isdigit() and int(new):
                b.update(new=int(new), version=await asyncio.to_thread(deploy.name_of, f"refs/remotes/origin/{b['name']}", self.repo))
        behind = ahead = 0
        incoming: list[str] = []
        if any(b["name"] == branch for b in branches):
            counts = await self.git("rev-list", "--left-right", "--count", f"HEAD...origin/{branch}")
            ahead, behind = (int(x) for x in counts.split())
            if behind:
                incoming = (await self.git("log", "--format=%h %s", "-n", "15", f"HEAD..origin/{branch}")).splitlines()
        current_key = version_key(running_release) if running_release else None
        if current_key is None:          # on a branch: the newest release this commit already contains
            for r in releases:
                if await self._contains(r["tag"]):
                    current_key = version_key(r["tag"])
                    break
        for r in releases:
            r["running"] = r["tag"] == running_release
            r["newer"] = current_key is None or version_key(r["tag"]) > current_key
        return {"name": await asyncio.to_thread(deploy.name_of, "HEAD", self.repo), "release": running_release, "releases": releases, "detached": branch == "HEAD",
                "branch": branch, "commit": short, "subject": subject, "when": when, "dirty": dirty,
                "ahead": ahead, "behind": behind, "incoming": incoming, "branches": branches[:40],
                "fetch_error": fetch_error, "service": self.under_launchd(), "job": self.job, "last": deploy.last_result()}

    async def branch_details(self, branch: str) -> dict:
        """What a release page says, for a branch: its notes, its changes since main, and what installing it means."""
        if not BRANCH_RE.match(branch) or branch.startswith("-") or ".." in branch:
            raise HubError(400, "That isn't a branch name.")
        ref = f"refs/remotes/origin/{branch}"
        if not await self.git("rev-parse", "--verify", "--quiet", ref, check=False):
            raise HubError(404, f"There's no branch {branch} on GitHub.")
        tags = [r for r in (await self.git("tag", "--merged", ref, "--list", "v*", check=False)).splitlines() if TAG_RE.match(r)]
        release = max(tags, key=version_key) if tags else None
        # main is compared with its newest release; any other branch with main
        base = (f"refs/tags/{release}" if release else None) if branch == "main" else "refs/remotes/origin/main"
        if base and not await self.git("rev-parse", "--verify", "--quiet", base, check=False):
            base = None
        span = f"{base}..{ref}" if base else ref
        commits = []
        for line in (await self.git("log", "--no-merges", "-n", "60", "--format=%h\x1f%s\x1f%cs", span)).splitlines():
            h, subject, day = (line.split("\x1f") + ["", ""])[:3]
            commits.append({"commit": h, "subject": subject, "date": day})
        count = int(await self.git("rev-list", "--no-merges", "--count", span))
        behind = int(await self.git("rev-list", "--count", f"{ref}..{base}")) if base else 0
        ours = await self.git("show", f"{ref}:CHANGELOG.md", check=False)
        theirs = await self.git("show", f"{base}:CHANGELOG.md", check=False) if base else ""
        title, notes = new_notes(ours, theirs)
        files = (await self.git("diff", "--name-only", f"{base}...{ref}")).splitlines() if base else []
        packages = "requirements.txt" in (await self.git("diff", "--name-only", "HEAD", ref)).splitlines()
        return {"name": branch, "title": title, "notes": notes[:20000], "commits": commits, "count": count, "files": len(files),
                "release": release, "base": "main" if branch != "main" else release, "behind_base": behind, "packages": packages,
                "to_install": int(await self.git("rev-list", "--count", f"HEAD..{ref}")),
                "dropped": int(await self.git("rev-list", "--count", f"{ref}..HEAD"))}

    async def version_notes(self, commit: str | None) -> dict:
        """The notes of the version that commit is, then of each one before it, from the changelog as it was there
        (a pull that isn't running yet changes the file, not what this answers)."""
        text = await self.git("show", f"{commit}:CHANGELOG.md", check=False) if commit else ""
        days = dict(line.split("\x1f") for line in (await self.git(
            "for-each-ref", "--format=%(refname:short)\x1f%(creatordate:short)", "refs/tags/v*", check=False)).splitlines() if "\x1f" in line)
        versions = []
        for tag in [line[3:].split(" ", 1)[0] for line in text.splitlines() if line.startswith("## v")][:30]:
            title, notes = changelog_section(text, tag)
            versions.append({"version": tag, "title": title, "notes": notes[:40000], "released": days.get(tag)})
        commits = []
        if versions and commit:
            for line in (await self.git("log", "--no-merges", "-n", "10", "--format=%h\x1f%s\x1f%cs", commit)).splitlines():
                h, subject, day = (line.split("\x1f") + ["", ""])[:3]
                commits.append({"commit": h, "subject": subject, "date": day})
        return {"versions": versions, "commits": commits}

    async def _contains(self, tag: str) -> bool:
        proc = await asyncio.create_subprocess_exec("git", "merge-base", "--is-ancestor", tag, "HEAD", cwd=self.repo,
                                                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        return await proc.wait() == 0

    async def releases(self) -> list[dict]:
        """Version tags, newest first, each with its title and notes from that version's own CHANGELOG.md."""
        out = await self.git("for-each-ref", "--format=%(refname:short)\x1f%(creatordate:short)", "refs/tags/v*", check=False)
        found = []
        for line in out.splitlines():
            tag, day = (line.split("\x1f") + [""])[:2]
            if TAG_RE.match(tag):
                found.append((tag, day))
        found.sort(key=lambda t: version_key(t[0]), reverse=True)
        result = []
        for tag, day in found[:30]:
            text = await self.git("show", f"{tag}:CHANGELOG.md", check=False)
            title, notes = changelog_section(text, tag) if "## v" in text else (None, "")
            if not notes:                 # older tags: fall back to the tag's own message
                notes = await self.git("tag", "-l", "--format=%(contents)", tag, check=False)
            result.append({"tag": tag, "date": day, "title": title or tag, "notes": notes[:20000]})
        return result

    def start(self, branch: str | None, restart: bool, tag: str | None = None) -> dict:
        if tag is not None:
            if not TAG_RE.match(tag):
                raise HubError(400, "That isn't a release tag (like v0.2.0).")
        elif not branch or not BRANCH_RE.match(branch) or branch.startswith("-") or ".." in branch:
            raise HubError(400, "That isn't a branch name.")
        if self._task and not self._task.done():
            raise HubError(409, "An update is already running.")
        self.job = {"state": "running", "branch": tag or branch, "log": [], "started": time.time(), "restart": restart}
        self._task = asyncio.create_task(self._install_tag(tag, restart) if tag else self._update(branch, restart))
        return self.job

    # ---- try the new version beside the running one ----
    async def rehearse(self, rev: str) -> None:
        """Start `rev` on a spare port with a copy of the data. Raises, with nothing changed, if it doesn't answer."""
        self._say("Trying the new version beside the running one…")
        work = Path(tempfile.mkdtemp(prefix="smarthome-next-"))      # only this user can open it
        tree = work / "hub"
        try:
            await self.git("worktree", "add", "--detach", str(tree), rev)
            python = self.python
            if (await self.git("diff", "--name-only", "HEAD", rev, "--", "requirements.txt")).strip():
                self._say("It needs other packages: installing them apart from the running ones (a few minutes)…")
                await self._run(self.python, "-m", "venv", str(work / "venv"), timeout=PIP_TIMEOUT)
                python = str(work / "venv" / "bin" / "python")
                await self._run(python, "-m", "pip", "install", "-q", "-r", str(tree / "requirements.txt"), timeout=PIP_TIMEOUT)
            await self._start_copy(tree, work, python)
            self._say("It starts and answers.")
        finally:
            await self.git("worktree", "remove", "--force", str(tree), check=False)
            await asyncio.to_thread(shutil.rmtree, work, True)
            await self.git("worktree", "prune", check=False)

    async def _start_copy(self, tree: Path, work: Path, python: str) -> None:
        home = work / "data"
        home.mkdir(mode=0o700)
        env = {k: v for k, v in os.environ.items() if k not in (deploy.FD_ENV, "XPC_SERVICE_NAME")}
        env |= {"SMARTHOME_HOME": str(home), deploy.REHEARSAL_ENV: "1", "PYTHONDONTWRITEBYTECODE": "1"}
        app = tree / "hub" / "app.py"
        if not app.exists() or "deploy.rehearsing()" not in app.read_text():
            # an older version would start its schedules and talk to devices, so only check that it loads
            args, port = [python, "-c", "import hub.app"], None
        else:
            await asyncio.to_thread(self._copy_db, home)
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            args = [python, "-m", "hub", "--port", str(port)]
        out = work / "start.log"
        with out.open("wb") as f:
            proc = await asyncio.create_subprocess_exec(*args, cwd=tree, env=env, stdout=f, stderr=f)
        try:
            ends = time.monotonic() + REHEARSAL_S
            async with httpx.AsyncClient(trust_env=False, timeout=3) as http:
                while time.monotonic() < ends:
                    if proc.returncode is not None:
                        if port is None and proc.returncode == 0:
                            return
                        break
                    if port is not None:
                        try:
                            if (await http.get(f"http://127.0.0.1:{port}/api/health")).status_code == 200:
                                return
                        except httpx.HTTPError:
                            pass
                    await asyncio.sleep(0.3)
            tail = "\n".join(out.read_text(errors="replace").strip().splitlines()[-6:])
            raise HubError(502, "The new version doesn't start, so nothing was changed. The hub keeps running as it is.\n" + tail[-800:])
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 8)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()

    @staticmethod
    def _copy_db(home: Path) -> None:
        """The new version upgrades a copy of the real database, so a failing upgrade shows here first."""
        source = data_dir() / "hub.db"
        if not source.exists():
            return
        src, dst = sqlite3.connect(f"file:{source}?mode=ro", uri=True), sqlite3.connect(home / "hub.db")
        try:
            src.backup(dst)
        finally:
            src.close()
            dst.close()

    async def _install_tag(self, tag: str, restart: bool) -> None:
        """Move the hub to exactly that release (git checkout of the tag), install changed packages, restart."""
        job = self.job
        try:
            await self.git("fetch", "--tags", "--force", "origin")
            if not await self.git("rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}", check=False):
                raise HubError(404, f"There's no release {tag}.")
            dirty = (await self.git("status", "--porcelain", "--untracked-files=no")).strip()
            if dirty:
                raise HubError(409, "The Mac's copy has changes of its own, so nothing was changed. Commit or discard them first:\n" + dirty[:400])
            before = await self.git("rev-parse", "HEAD")
            target = await self.git("rev-parse", f"refs/tags/{tag}^{{commit}}")
            if target != before:
                await self.rehearse(target)
            await self.git("checkout", "--detach", f"refs/tags/{tag}")
            after = await self.git("rev-parse", "HEAD")
            self._say(f"Now on release {tag}." if before != after else f"Already on {tag}.")
            if before != after:
                changed = (await self.git("diff", "--name-only", before, after)).splitlines()
                if "requirements.txt" in changed:
                    self._say("requirements.txt changed: installing (this can take a few minutes)…")
                    out = await self._run(self.python, "-m", "pip", "install", "-q", "-r", "requirements.txt", timeout=PIP_TIMEOUT)
                    self._say("Packages installed." + (f"\n{out[-600:]}" if out else ""))
            job["state"], job["changed"] = "done", before != after
            if restart and before != after:
                deploy.expect(before, after, tag, "requirements.txt" in changed)
                self._say("Switching over… requests wait a few seconds.")
                job["state"] = "restarting"
                asyncio.get_running_loop().call_later(1.0, self.restart_now)
        except HubError as exc:
            job["state"], job["error"] = "failed", exc.message
            self._say(exc.message)
        except Exception as exc:  # noqa: BLE001
            job["state"], job["error"] = "failed", str(exc)
            self._say(f"{type(exc).__name__}: {exc}")
        finally:
            job["finished"] = time.time()

    def _say(self, line: str) -> None:
        self.job["log"].append(line)
        log.info("update: %s", line)

    async def _update(self, branch: str, restart: bool) -> None:
        job = self.job
        try:
            await self.git("fetch", "--prune", "origin")
            remote = f"origin/{branch}"
            if not await self.git("rev-parse", "--verify", "--quiet", remote, check=False):
                raise HubError(404, f"There's no branch {branch} on GitHub.")
            dirty = (await self.git("status", "--porcelain", "--untracked-files=no")).strip()
            if dirty:
                raise HubError(409, "The Mac's copy has changes of its own, so nothing was pulled. Commit or discard them first:\n" + dirty[:400])
            before = await self.git("rev-parse", "HEAD")
            target = await self.git("rev-parse", remote)
            if target != before:
                await self.rehearse(target)
            current = await self.git("rev-parse", "--abbrev-ref", "HEAD")
            if current != branch:
                exists = await self.git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
                if exists:
                    await self.git("checkout", branch)
                else:
                    await self.git("checkout", "-b", branch, "--track", remote)
                self._say(f"Switched from {current} to {branch}.")
            try:
                out = await self.git("merge", "--ff-only", remote)
            except HubError as exc:
                raise HubError(409, f"{branch} on this Mac has commits that aren't on GitHub, so it can't simply be "
                                    "updated. Nothing was changed beyond switching branch.") from exc
            after = await self.git("rev-parse", "HEAD")
            if before == after:
                self._say("Already up to date.")
            else:
                self._say(out.splitlines()[0] if out else "Pulled.")
                self._say(await self.git("log", "-1", "--format=Now at %h: %s"))
                changed = (await self.git("diff", "--name-only", before, after)).splitlines()
                if "requirements.txt" in changed:
                    self._say("requirements.txt changed: installing (this can take a few minutes)…")
                    out = await self._run(self.python, "-m", "pip", "install", "-q", "-r", "requirements.txt", timeout=PIP_TIMEOUT)
                    self._say("Packages installed." + (f"\n{out[-600:]}" if out else ""))
            job["state"] = "done"
            job["changed"] = before != after
            if restart and before != after:
                deploy.expect(before, after, branch, "requirements.txt" in changed)
                self._say("Switching over… requests wait a few seconds.")
                job["state"] = "restarting"
                asyncio.get_running_loop().call_later(1.0, self.restart_now)
        except HubError as exc:
            job["state"], job["error"] = "failed", exc.message
            self._say(exc.message)
        except Exception as exc:  # noqa: BLE001
            job["state"], job["error"] = "failed", str(exc)
            self._say(f"{type(exc).__name__}: {exc}")
        finally:
            job["finished"] = time.time()

    @staticmethod
    def under_launchd() -> bool:
        return os.environ.get("XPC_SERVICE_NAME") == SERVICE_LABEL

    def restart_now(self) -> None:
        """Finish open requests, then replace this process with a fresh one that takes over its socket."""
        if deploy.request_restart():
            return
        if self.under_launchd():
            os.kill(os.getpid(), signal.SIGTERM)
        else:
            os.execv(self.python, [self.python, "-m", "hub"])
