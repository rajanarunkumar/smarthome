"""Local AI machines (Ollama) and the priority job queue."""

import asyncio
import sqlite3
from types import SimpleNamespace

import pytest

from hub.localai import JobQueue, Machines, clean_url
from hub.models import HubError


class FakeSecrets(dict):
    def get(self, k, d=None):
        return super().get(k, d)

    def set(self, k, v):
        self[k] = v


def ollama(models_by_url, down=()):
    async def fetch(url, timeout):
        base = url.rsplit("/api/", 1)[0]
        if base in down:
            raise ConnectionRefusedError("Connect call failed")
        if url.endswith("/api/tags"):
            return {"models": [{"name": m, "size": 8_100_000_000} for m in models_by_url.get(base, [])]}
        return {"models": []}
    return fetch


M1, INTEL = "http://127.0.0.1:11434", "http://100.64.0.2:11434"


async def two_macs():
    secrets = FakeSecrets()
    down = set()
    machines = Machines(secrets, fetch=ollama({M1: ["gemma4:12b", "gemma4:e4b"], INTEL: ["gemma4:26b"]}, down))
    m1 = await machines.save("MacBook Pro", "127.0.0.1", "quick")
    intel = await machines.save("Intel Mac", "100.64.0.2:11434", "background", "gemma4:26b")
    return machines, m1, intel, down


def test_addresses_are_cleaned_and_unsafe_ones_refused():
    assert clean_url("127.0.0.1") == "http://127.0.0.1:11434"
    assert clean_url("http://100.64.0.2:11434/") == "http://100.64.0.2:11434"
    for bad in ("ftp://x", "http://user:pw@host:11434", "http://host:11434/api", "http://host:11434?x=1", "javascript:alert(1)"):
        with pytest.raises(HubError):
            clean_url(bad)


def test_machines_are_checked_before_saving_and_pick_a_default_model():
    async def go():
        machines, m1, intel, down = await two_macs()
        assert m1["model"] == "gemma4:12b" and m1["online"] and intel["model"] == "gemma4:26b"
        with pytest.raises(HubError, match="already added"):
            await machines.save("again", "127.0.0.1:11434", "quick")
        with pytest.raises(HubError, match="isn't downloaded"):
            await machines.save("x", "100.64.0.2", "background", "llama9", machine_id=intel["id"])
        down.add("http://100.64.0.9:11434")
        with pytest.raises(HubError, match="Couldn't reach"):
            await machines.save("off", "100.64.0.9", "background")
        assert machines.models() == {"gemma4:12b": ["MacBook Pro"], "gemma4:e4b": ["MacBook Pro"], "gemma4:26b": ["Intel Mac"]}
        assert machines.default_model("quick") == "gemma4:12b" and machines.default_model("background") == "gemma4:26b"
    asyncio.run(go())


def fake_client(log, fail=None):
    async def create(model, messages, **kw):
        log.append(model)
        if fail:
            raise fail
        await asyncio.sleep(0.01)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=f"answer from {model}"))], usage=None)
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


def queue_with(machines, gates):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    q = JobQueue(db, machines, gates=lambda: gates)
    return q


def test_idle_time_work_goes_to_the_background_mac_and_waits_for_quiet():
    async def go():
        machines, m1, intel, down = await two_macs()
        gates = {"chat_running": False, "collecting": True, "in_use": True}
        q = queue_with(machines, gates)
        calls = []
        machines.client = lambda m: fake_client(calls)
        job = q.add("prompt", {"prompt": "summarise"}, priority=3)
        assert q._next() is None and "history collection" in q.waiting_because()
        gates["collecting"] = False
        picked = q._next()
        assert picked[1]["id"] == intel["id"] and picked[2] == "gemma4:26b"         # the Intel Mac, its own model
        q._launch(*picked)
        await q.drain()
        done = q.get(job)
        assert done["status"] == "done" and done["machine"] == "Intel Mac" and done["result"]["text"] == "answer from gemma4:26b"
        assert done["used_model"] == "gemma4:26b" and done["model"] is None
    asyncio.run(go())


def test_the_quick_mac_only_takes_idle_work_when_nobody_is_using_the_app():
    async def go():
        machines, m1, intel, down = await two_macs()
        gates = {"chat_running": False, "collecting": False, "in_use": True}
        q = queue_with(machines, gates)
        q.add("prompt", {"prompt": "x"}, priority=3, model="gemma4:12b")           # only the M1 has it
        assert q._next() is None and "nobody is using the app" in q.waiting_because()
        gates["in_use"] = False
        assert q._next()[1]["id"] == m1["id"]
        gates["chat_running"] = True
        assert q._next() is None                                                     # an Ask Home answer is running
    asyncio.run(go())


def test_urgent_work_runs_first_one_job_per_machine_and_fails_over():
    async def go():
        machines, m1, intel, down = await two_macs()
        gates = {"chat_running": False, "collecting": False, "in_use": True}
        q = queue_with(machines, gates)
        idle = q.add("prompt", {"prompt": "later"}, priority=3)
        urgent = q.add("prompt", {"prompt": "person at the gate?"}, priority=2)
        job, m, model = q._next()
        assert job["id"] == urgent and m["id"] == intel["id"]
        machines.inflight[intel["id"]] = 1                                          # the Intel Mac is busy:
        assert q._next()[1]["id"] == m1["id"]                                        # urgent work moves to the free M1
        machines.inflight[m1["id"]] = 1
        assert q._next() is None                                                     # one job per machine; idle work waits
        machines.inflight[intel["id"]] = machines.inflight[m1["id"]] = 0
        # The Intel Mac drops off mid-job: the job goes back in the queue.
        machines.client = lambda m: fake_client([], fail=ConnectionError("gone"))
        q._launch(job, m, model)
        await q.drain()
        assert q.get(urgent)["status"] == "queued" and machines.status[intel["id"]]["online"] is False
        # With the Intel Mac off, a job that names no model goes to the M1 with its own model.
        job, m, model = q._next()
        assert job["id"] == urgent and m["id"] == m1["id"] and model == "gemma4:12b"
        assert q.get(idle)["status"] == "queued"
    asyncio.run(go())


def test_three_failed_tries_fail_the_job_and_retry_and_cancel_work():
    async def go():
        machines, m1, intel, down = await two_macs()
        q = queue_with(machines, {"chat_running": False, "collecting": False, "in_use": False})
        machines.client = lambda m: fake_client([], fail=ConnectionError("gone"))
        jid = q.add("prompt", {"prompt": "x"}, priority=1, model="gemma4:26b")
        for _ in range(3):
            machines.status[intel["id"]]["online"] = True
            q._launch(*q._next())
            await q.drain()
        assert q.get(jid)["status"] == "failed"
        q.retry(jid)
        assert q.get(jid)["status"] == "queued" and q.get(jid)["attempts"] == 0
        q.cancel(jid)
        assert q.get(jid)["status"] == "cancelled"
        assert "payload" not in q.get(jid)                                           # images never go back to the app
    asyncio.run(go())


def test_a_restart_puts_running_jobs_back_in_the_queue():
    async def go():
        machines, *_ = await two_macs()
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        q = JobQueue(db, machines)
        jid = q.add("prompt", {"prompt": "x"})
        db.execute("UPDATE ai_jobs SET status = 'running', machine = 'Intel Mac' WHERE id = ?", (jid,))
        JobQueue(db, machines)
        assert q.get(jid)["status"] == "queued" and q.get(jid)["machine"] is None
    asyncio.run(go())


def test_ask_home_uses_the_local_model_first_and_falls_over_to_the_next_mac(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTHOME_HOME", str(tmp_path))
    from fastapi.testclient import TestClient
    from hub import app as app_module
    origin = "https://hub.example.ts.net"
    with TestClient(app_module.app, base_url=origin, headers={"Origin": origin}) as client:
        hub = app_module.app.state.hub
        token = {"Authorization": f"Bearer {hub.secrets.access_token()}"}
        hub.machines._fetch = ollama({M1: ["gemma4:12b"], INTEL: ["gemma4:12b", "gemma4:26b"]})
        assert client.post("/api/ai/machines", json={"name": "M1", "url": M1, "role": "quick"}, headers=token).status_code == 403
        hub.secrets.set("auth", {**hub.auth.config, "allowed_emails": ["me@example.com"], "origins": [origin]})
        client.cookies.set("hub_session", hub.auth.create_session("me@example.com", "google"))
        assert client.post("/api/ai/machines", json={"name": "M1", "url": M1, "role": "quick"}).status_code == 200
        assert client.post("/api/ai/machines", json={"name": "Intel", "url": INTEL, "role": "background"}).json()["model"] == "gemma4:12b"
        assert hub.chat.model_for("quick") == "local:gemma4:12b"                       # local first for everyday commands
        assert "local:gemma4:26b" in hub.chat.catalog()

        used = []

        def factory(m):
            async def create(model, messages, tools, **kw):
                used.append(m["name"])
                if m["name"] == "M1":
                    import httpx, openai
                    raise openai.APIConnectionError(request=httpx.Request("POST", m["url"]))
                assert "reasoning_effort" not in kw and tools
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="The porch light is on.", tool_calls=None, refusal=None))])
            return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        hub.chat._openai_factory = factory
        r = client.post("/api/chat", json={"message": "is the porch light on?", "mode": "quick"}).json()
        assert r["reply"] == "The porch light is on." and r["provider"] == "local" and used == ["M1", "Intel"]
        assert r["model_label"].endswith("on Intel") and hub.machines.status[next(m["id"] for m in hub.machines.all() if m["name"] == "M1")]["online"] is False
        assert hub.chat.running == 0

        jobs = client.post("/api/ai/jobs", json={"prompt": "hello", "priority": 3}).json()
        assert jobs["status"] == "queued" and sum(client.get("/api/ai/jobs").json()["counts"].values()) == 1  # the worker may have picked it up already
        listing = client.get("/api/ai/machines").json()["machines"]
        assert {m["name"] for m in listing} == {"M1", "Intel"}


def test_find_looks_on_this_mac_and_the_tailnet_and_optionally_the_home_network(monkeypatch):
    import hub.localai as la

    async def go():
        secrets = FakeSecrets()
        asked = []
        found_at = {"http://127.0.0.1:11434": ["gemma4:12b"], "http://100.64.0.2:11434": ["gemma4:26b"],
                    "http://10.0.0.57:11434": ["gemma4:e4b"]}

        async def fetch(url, timeout):
            asked.append(url)
            base = url.rsplit("/api/", 1)[0]
            if base not in found_at:
                raise ConnectionRefusedError()
            return {"models": [{"name": m} for m in found_at[base]]}
        machines = Machines(secrets, fetch=fetch)
        await machines.save("MacBook Pro", "127.0.0.1", "quick")

        async def ts():
            return {"Self": {"TailscaleIPs": ["100.64.0.1", "fd7a::1"]},
                    "Peer": {"a": {"HostName": "Intel-iMac", "TailscaleIPs": ["100.64.0.2"], "OS": "macOS", "Online": True},
                             "b": {"HostName": "iPhone", "TailscaleIPs": ["100.64.0.3"], "OS": "iOS", "Online": True},
                             "c": {"HostName": "old-laptop", "TailscaleIPs": ["100.64.0.4"], "Online": False}}}
        r = await machines.discover(runner=ts)
        by = {f["address"]: f for f in r["found"]}
        assert set(by) == {"http://127.0.0.1:11434", "http://100.64.0.2:11434"}
        assert by["http://100.64.0.2:11434"]["name"] == "Intel-iMac" and by["http://100.64.0.2:11434"]["suggested_role"] == "background"
        assert by["http://127.0.0.1:11434"]["added"] and not by["http://100.64.0.2:11434"]["added"]
        assert "http://100.64.0.4:11434/api/tags" not in asked and "http://100.64.0.1:11434/api/tags" not in asked  # offline peer; itself
        assert r["tailnet_machines"] == 2 and not r["notes"]

        monkeypatch.setattr(la, "home_network", lambda: "10.0.0")
        asked.clear()

        async def no_ts():
            return None
        r = await machines.discover(lan=True, runner=no_ts)
        assert {f["address"] for f in r["found"]} == {"http://127.0.0.1:11434", "http://10.0.0.57:11434"}
        assert len(asked) == 255 and "Tailscale isn't installed" in r["notes"][0]
    asyncio.run(go())


def test_a_running_job_shows_its_progress_and_keeps_a_timeline():
    async def go():
        machines, m1, intel, down = await two_macs()
        q = queue_with(machines, {"chat_running": False, "collecting": False, "in_use": False})
        seen = []
        release = asyncio.Event()

        async def stream():
            for word in ["The ", "pool ", "looks ", "fine."]:
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=word))], usage=None)
                await asyncio.sleep(0.01)
                if word == "pool ":
                    await release.wait()

        async def create(model, messages, stream=False, **kw):
            assert stream
            return stream_gen()
        stream_gen = stream
        machines.client = lambda m: SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        first = q.add("prompt", {"prompt": "how is the pool?"}, priority=1, label="Pool check")
        second = q.add("prompt", {"prompt": "next"}, priority=1, model="gemma4:12b")
        q._launch(*q._next())
        await asyncio.sleep(0.05)
        r = q.recent()
        running = next(j for j in r["jobs"] if j["id"] == first)
        assert running["status"] == "running" and running["live"]["phase"] == "writing"
        assert running["live"]["tail"] == "The pool " and running["live"]["tokens"] == 2 and running["live"]["elapsed_s"] >= 0
        waiting = next(j for j in r["jobs"] if j["id"] == second)
        assert waiting["position"] == 1 and waiting["why"]
        release.set()
        await q.drain()
        done = q.get(first)
        assert done["result"]["text"] == "The pool looks fine." and done["prompt"] == "how is the pool?" and not done["has_image"]
        steps = [e[1] for e in done["events"]]
        assert steps[0].startswith("Queued (now)") and steps[1].startswith("Started on") and steps[2].startswith("Finished")
        q.cancel(second)
        assert q.get(second)["events"][-1][1] == "Cancelled before it started"
    asyncio.run(go())
