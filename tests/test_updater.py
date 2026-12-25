"""Updating the hub from Admin: real git repositories in a temp folder, a fake pip, no real restart."""

import asyncio
import subprocess
import sys

import pytest

from hub.models import HubError
from hub.updater import Updater


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture(autouse=True)
def data_home(tmp_path_factory, monkeypatch):
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("SMARTHOME_HOME", str(home))      # update.json must never land in a real data folder
    return home


@pytest.fixture
def repos(tmp_path):
    origin, work, clone = tmp_path / "origin.git", tmp_path / "work", tmp_path / "clone"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", "-q", str(origin), str(work))
    for repo in (work,):
        git(repo, "config", "user.email", "t@example.com")
        git(repo, "config", "user.name", "T")
    (work / "requirements.txt").write_text("fastapi\n")
    (work / "app.txt").write_text("v1\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "first")
    git(work, "push", "-q", "origin", "main")
    git(work, "checkout", "-qb", "feature")
    (work / "app.txt").write_text("feature\n")
    git(work, "commit", "-qam", "feature work")
    git(work, "push", "-q", "origin", "feature")
    git(work, "checkout", "-q", "main")
    git(tmp_path, "clone", "-q", str(origin), str(clone))
    git(clone, "config", "user.email", "t@example.com")
    git(clone, "config", "user.name", "T")
    return work, clone


def push_change(work, msg, requirements=False):
    (work / "app.txt").write_text(msg + "\n")
    if requirements:
        (work / "requirements.txt").write_text("fastapi\nnewpkg\n")
    git(work, "commit", "-qam", msg)
    git(work, "push", "-q", "origin", "main")


class FakePython(Updater):
    """pip is replaced by a harmless command; restarts are recorded, not done."""

    def __init__(self, repo):
        super().__init__(repo=repo, python=sys.executable)
        self.pip_calls, self.restarts, self.tried = [], 0, []

    async def _run(self, *args, **kw):
        if args[1:3] == ("-m", "venv"):
            return ""
        if args[1:3] == ("-m", "pip"):
            self.pip_calls.append(args)
            return ""
        return await super()._run(*args, **kw)

    async def _start_copy(self, tree, work, python):
        self.tried.append((tree / "app.txt").read_text().strip())
        if "broken" in self.tried[-1]:
            raise HubError(502, "The new version doesn't start, so nothing was changed.")

    def restart_now(self):
        self.restarts += 1


def run_update(u, branch, restart=True):
    async def go():
        u.start(branch, restart)
        await u._task
        await asyncio.sleep(1.1)      # let a scheduled restart fire
        return u.job
    return asyncio.run(go())


def test_status_shows_branch_incoming_changes_and_branches(repos):
    work, clone = repos
    push_change(work, "second")
    st = asyncio.run(FakePython(clone).status())
    assert st["branch"] == "main" and st["behind"] == 1 and st["ahead"] == 0 and st["incoming"][0].endswith("second")
    assert {b["name"] for b in st["branches"]} == {"main", "feature"} and st["dirty"] == []
    assert next(b for b in st["branches"] if b["name"] == st["branch"])["new"] == st["behind"] > 0      # shown even when nothing is folded open


def test_pull_installs_new_requirements_and_restarts(repos):
    work, clone = repos
    push_change(work, "needs a package", requirements=True)
    u = FakePython(clone)
    job = run_update(u, "main")
    assert job["state"] == "restarting" and job["changed"] and u.restarts == 1
    assert (clone / "app.txt").read_text() == "needs a package\n"
    assert len(u.pip_calls) == 2 and "smarthome-next-" in u.pip_calls[0][-1]      # beside the running hub first
    assert u.pip_calls[1][0] == sys.executable and u.pip_calls[1][-1] == "requirements.txt"
    assert any("Now at" in line for line in job["log"])


def test_nothing_new_means_no_restart(repos):
    _, clone = repos
    u = FakePython(clone)
    job = run_update(u, "main")
    assert job["state"] == "done" and not job["changed"] and u.restarts == 0 and u.pip_calls == []
    assert "Already up to date." in job["log"]


def test_switching_branch(repos):
    _, clone = repos
    u = FakePython(clone)
    job = run_update(u, "feature", restart=False)
    assert job["state"] == "done" and git(clone, "rev-parse", "--abbrev-ref", "HEAD") == "feature"
    assert (clone / "app.txt").read_text() == "feature\n" and u.restarts == 0
    assert any("Switched from main to feature" in line for line in job["log"])


def test_local_edits_stop_the_update(repos):
    work, clone = repos
    push_change(work, "second")
    (clone / "app.txt").write_text("edited on the mac\n")
    u = FakePython(clone)
    job = run_update(u, "main")
    assert job["state"] == "failed" and "changes of its own" in job["error"] and u.restarts == 0
    assert (clone / "app.txt").read_text() == "edited on the mac\n"      # nothing was discarded


def test_diverged_branch_is_not_merged(repos):
    work, clone = repos
    push_change(work, "on github")
    (clone / "local.txt").write_text("x\n")
    git(clone, "add", "local.txt")
    git(clone, "commit", "-qm", "local only")
    job = run_update(FakePython(clone), "main")
    assert job["state"] == "failed" and "commits that aren't on GitHub" in job["error"]
    assert git(clone, "log", "-1", "--format=%s") == "local only"


def test_bad_branch_names_and_unknown_branches(repos):
    _, clone = repos
    u = FakePython(clone)
    for bad in ("--upload-pack=x", "a..b", "x y"):
        with pytest.raises(HubError):
            u.start(bad, True)
    job = run_update(u, "nope")
    assert job["state"] == "failed" and "no branch nope" in job["error"]


def test_routes_need_a_signed_in_person(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTHOME_HOME", str(tmp_path))
    from fastapi.testclient import TestClient
    from hub import app as app_module
    with TestClient(app_module.app) as client:
        hub = app_module.app.state.hub
        token = {"Authorization": f"Bearer {hub.secrets.access_token()}"}
        restarts = []
        monkeypatch.setattr(hub.updater, "restart_now", lambda: restarts.append(1))
        assert client.get("/api/admin/update", headers=token).status_code == 403
        assert client.post("/api/admin/update", json={"branch": "main"}, headers=token).status_code == 403
        assert client.post("/api/admin/restart", headers=token).status_code == 403
        assert restarts == []


def test_log_tail_follow_and_masking(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTHOME_HOME", str(tmp_path))
    from fastapi.testclient import TestClient
    from hub import app as app_module
    with TestClient(app_module.app) as client:
        hub = app_module.app.state.hub
        token = {"Authorization": f"Bearer {hub.secrets.access_token()}"}
        assert client.get("/api/admin/logfile", headers=token).status_code == 403      # scripts can't read it
        hub.secrets.set("auth", {**hub.auth.config, "allowed_emails": ["me@example.com"]})
        client.cookies.set("hub_session", hub.auth.create_session("me@example.com", "google"))
        log = tmp_path / "logs" / "hub.log"
        log.parent.mkdir(exist_ok=True)
        log.write_text("".join(f"line {i}\n" for i in range(1500)) + "login password=hunter2 ok\nAuthorization: Bearer abc.def\n")
        r = client.get("/api/admin/logfile?lines=1000").json()
        lines = r["text"].splitlines()
        assert len(lines) == 1000 and lines[0] == "line 502" and r["reset"]
        assert "hunter2" not in r["text"] and "abc.def" not in r["text"] and "password=•••" in r["text"]
        with log.open("a") as f:
            f.write("new 1\nnew 2\n")
        more = client.get(f"/api/admin/logfile?after={r['end']}").json()
        assert more["text"] == "new 1\nnew 2\n" and not more["reset"] and more["end"] > r["end"]
        log.write_text("rotated\n")                                   # the file got smaller: start over
        again = client.get(f"/api/admin/logfile?after={more['end']}").json()
        assert again["reset"] and again["text"] == "rotated\n"


def test_energy_watts_route(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTHOME_HOME", str(tmp_path))
    from fastapi.testclient import TestClient
    from hub import app as app_module
    with TestClient(app_module.app) as client:
        hub = app_module.app.state.hub
        token = {"Authorization": f"Bearer {hub.secrets.access_token()}"}
        hub.last_devices = {}
        assert client.put("/api/energy/watts/leviton:chand", json={"watts": 960}, headers=token).json() == {"ok": True}
        assert client.get("/api/energy/watts", headers=token).json()["watts"] == {"leviton:chand": 960}
        assert client.put("/api/energy/watts/leviton:chand", json={"watts": 50000}, headers=token).status_code == 422
        client.put("/api/energy/watts/leviton:chand", json={"watts": None}, headers=token)
        assert client.get("/api/energy/watts", headers=token).json()["watts"] == {}


def test_profiler_finds_the_busy_thread():
    import threading
    import time as _time

    from hub import profiler
    stop = threading.Event()

    def spin():
        while not stop.is_set():
            sum(i * i for i in range(2000))

    def nap():
        stop.wait()

    busy = threading.Thread(target=spin, name="spinner", daemon=True)
    idle = threading.Thread(target=nap, name="sleeper", daemon=True)
    busy.start(); idle.start()
    try:
        out = profiler.sample(seconds=1.5, interval=0.01)
    finally:
        stop.set(); busy.join(); idle.join()
    names = {t["name"]: t for t in out["threads"]}
    assert names["spinner"]["busy_pct"] > 80 and "spin" in names["spinner"]["top"][0]["where"]
    assert "sleeper" not in names and out["cpu_pct"] > 50


def release(work, version, title, notes, requirements=False):
    """Commit a CHANGELOG section for `version`, push main, and tag it as the workflow does."""
    old = (work / "CHANGELOG.md").read_text() if (work / "CHANGELOG.md").exists() else "# Changelog\n"
    head, _, rest = old.partition("\n")
    (work / "CHANGELOG.md").write_text(f"{head}\n\n## {version} — {title}\n\n{notes}\n{rest}")
    (work / "app.txt").write_text(version + "\n")
    if requirements:
        (work / "requirements.txt").write_text(f"fastapi\npkg-{version}\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", f"Release {version}")
    git(work, "tag", "-a", version, "-m", f"{version} notes")
    git(work, "push", "-q", "origin", "main", version)


def test_releases_show_notes_and_which_is_running_and_install_one(repos):
    from hub.updater import changelog_section
    work, clone = repos
    release(work, "v0.1.0", "The hub", "### Added\n- Rooms and devices")
    git(clone, "pull", "-q")
    release(work, "v0.2.0", "Local AI", "### Highlights\n- Ollama on your Macs", requirements=True)
    u = FakePython(clone)
    st = asyncio.run(u.status())
    assert [r["tag"] for r in st["releases"]] == ["v0.2.0", "v0.1.0"]
    newest, older = st["releases"]
    assert newest["title"] == "v0.2.0 — Local AI" and "Ollama on your Macs" in newest["notes"] and "Rooms" not in newest["notes"]
    assert newest["newer"] and not older["newer"]                  # on main at v0.1.0's commit: only v0.2.0 is new
    assert st["release"] == "v0.1.0" and older["running"]

    async def go(tag):
        u.start(None, True, tag=tag)
        await u._task
        await asyncio.sleep(1.1)
        return u.job
    job = asyncio.run(go("v0.2.0"))
    assert job["state"] == "restarting" and u.restarts == 1 and len(u.pip_calls) == 2      # tried apart, then installed
    assert (clone / "app.txt").read_text() == "v0.2.0\n"
    st = asyncio.run(u.status(fetch=False))
    assert st["release"] == "v0.2.0" and st["detached"] and not any(r["newer"] for r in st["releases"])
    # Back to an older release, and then back onto the branch.
    job = asyncio.run(go("v0.1.0"))
    assert (clone / "app.txt").read_text() == "v0.1.0\n" and u.restarts == 2
    assert run_update(u, "main")["state"] in ("restarting", "done") and (clone / "app.txt").read_text() == "v0.2.0\n"
    with pytest.raises(Exception):
        u.start(None, True, tag="main; rm -rf /")
    assert changelog_section("## v1.0.0 — X\n\nnotes\n## v0.9.0\nold", "v1.0.0") == ("v1.0.0 — X", "notes")


def test_a_version_that_does_not_start_changes_nothing(repos, data_home):
    work, clone = repos
    before = git(clone, "rev-parse", "HEAD")
    push_change(work, "broken")
    u = FakePython(clone)
    job = run_update(u, "main")
    assert job["state"] == "failed" and "nothing was changed" in job["error"] and u.restarts == 0 and u.tried == ["broken"]
    assert git(clone, "rev-parse", "HEAD") == before and git(clone, "worktree", "list").count("\n") == 0
    assert not (data_home / "update.json").exists()


def test_the_guard_goes_back_when_the_new_version_cannot_start(repos, data_home, monkeypatch):
    from hub import deploy
    work, clone = repos
    before = git(clone, "rev-parse", "HEAD")
    push_change(work, "second")
    run_update(FakePython(clone), "main")
    assert deploy.pending()["from"] == before and git(clone, "rev-parse", "HEAD") != before
    deploy.confirm()                                                    # it ran long enough
    assert deploy.pending() is None and deploy.last_result()["ok"]
    push_change(work, "third")
    run_update(FakePython(clone), "main")
    second = deploy.pending()["from"]
    assert deploy.go_back("It stopped while starting.", repo=clone)
    assert git(clone, "rev-parse", "HEAD") == second and not deploy.pending()
    assert deploy.last_result()["ok"] is False and deploy.last_result()["back_to"] == second[:7]
    assert not deploy.go_back("again", repo=clone)                      # nothing left to undo: no loop
    assert run_update(FakePython(clone), "main")["state"] == "restarting"      # and the branch can be tried again


def test_branch_details_read_like_a_release(repos):
    from hub.updater import new_notes
    work, clone = repos
    release(work, "v0.1.0", "The hub", "### Added\n- Rooms")
    git(work, "checkout", "-q", "feature")
    git(work, "merge", "-q", "-X", "theirs", "main", "-m", "merge")
    old = (work / "CHANGELOG.md").read_text().split("\n", 1)[1]
    (work / "CHANGELOG.md").write_text("# Changelog\n\n## v0.2.0 — Next\n\n### Added\n- A thing\n" + old)
    git(work, "commit", "-qam", "Add a thing")
    git(work, "push", "-q", "origin", "feature")
    git(clone, "fetch", "-q", "--tags")
    u = FakePython(clone)
    d = asyncio.run(u.branch_details("feature"))
    assert d["title"] == "v0.2.0 — Next" and "A thing" in d["notes"] and "Rooms" not in d["notes"]
    assert d["release"] == "v0.1.0" and d["base"] == "main" and d["behind_base"] == 0
    assert "Add a thing" in [c["subject"] for c in d["commits"]] and d["to_install"] >= 2 and d["count"] == 2
    m = asyncio.run(u.branch_details("main"))
    assert m["count"] == 0 and m["notes"] == ""
    with pytest.raises(HubError):
        asyncio.run(u.branch_details("--all"))
    # same version already on main: only the entries main doesn't have
    assert new_notes("## v1.0.0 — X\n- a\n- b\n  more", "## v1.0.0 — X\n- a") == ("v1.0.0 — X", "- b\n  more")


def test_the_live_version_is_the_process_not_the_files(repos, monkeypatch):
    from hub import deploy
    work, clone = repos
    monkeypatch.setattr(deploy, "REPO", clone)
    monkeypatch.setattr(deploy, "_running", None)
    first = git(clone, "rev-parse", "--short", "HEAD")
    assert deploy.running()["commit"] == first and deploy.running()["label"] == "main"
    push_change(work, "second")
    git(clone, "pull", "-q")
    assert git(clone, "rev-parse", "--short", "HEAD") != first and deploy.running()["commit"] == first


def test_version_route_needs_sign_in_and_answers_carry_it(data_home):
    from fastapi.testclient import TestClient
    from hub import app as app_module, deploy
    with TestClient(app_module.app) as client:
        hub = app_module.app.state.hub
        token = {"Authorization": f"Bearer {hub.secrets.access_token()}"}
        assert client.get("/api/version").status_code == 401
        assert "x-hub-version" not in client.get("/api/health").headers      # nothing for strangers
        r = client.get("/api/version", headers=token)
        assert r.json()["state"] == "live" and r.headers["x-hub-version"] == (deploy.running()["commit"] or "")
        hub.updater.job = {"state": "running"}
        assert client.get("/api/version", headers=token).json()["state"] == "trying"
        hub.updater.job = None
        deploy.expect("a", "b", "main", False)
        assert client.get("/api/version", headers=token).json()["state"] == "checking"


def test_version_notes_are_the_running_version_then_the_ones_before(repos):
    work, clone = repos
    (work / "CHANGELOG.md").write_text("# Changelog\n\n## v0.1.0 — First\n\n- Rooms\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "first release")
    git(work, "tag", "v0.1.0")
    (work / "CHANGELOG.md").write_text("# Changelog\n\n## v0.2.0 — Next\n\n- A thing\n\n## v0.1.0 — First\n\n- Rooms\n")
    git(work, "commit", "-qam", "second")
    git(work, "push", "-q", "--tags", "origin", "main")
    git(clone, "pull", "-q", "--tags")
    live = git(clone, "rev-parse", "--short", "HEAD")
    push_change(work, "third")                      # pulled, but the hub still runs `live`
    (clone / "CHANGELOG.md").write_text("## v9.9.9 — Not running\n- x\n")
    r = asyncio.run(FakePython(clone).version_notes(live))
    assert [(v["version"], v["notes"], bool(v["released"])) for v in r["versions"]] == [("v0.2.0", "- A thing", False), ("v0.1.0", "- Rooms", True)]
    assert r["commits"][0]["subject"] == "second"
    assert asyncio.run(FakePython(clone).version_notes(None)) == {"versions": [], "commits": []}


def test_versions_have_names(repos):
    from hub import deploy
    work, _ = repos
    log = work / "CHANGELOG.md"

    def commit(text):
        log.write_text(text)
        git(work, "add", ".")
        git(work, "commit", "-qm", "x")
    assert deploy.name_of("HEAD", work) == git(work, "rev-parse", "--short", "HEAD")     # no tag, no changelog
    first = "## v0.1.0 — First\n- a\n"
    commit(first)
    assert deploy.name_of("HEAD", work) == "v0.1.0 preview"
    git(work, "tag", "v0.1.0")
    assert deploy.name_of("HEAD", work) == "v0.1.0"
    commit(first + "- b\n")
    assert deploy.name_of("HEAD", work) == "v0.1.0 +1"
    commit("## v0.2.0 — Next\n- c\n\n" + first)
    assert deploy.name_of("HEAD", work) == "v0.2.0 preview 2"
    assert deploy.name_of("v0.1.0", work) == "v0.1.0" and deploy.name_of("nope", work) is None
