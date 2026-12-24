"""Installing Ollama on the hub's Mac (signature-checked) and downloading models onto any Mac."""

import asyncio
import json
from pathlib import Path

import pytest

import hub.ollama_setup as osu
from hub.models import HubError


class Resp:
    def __init__(self, status=200, chunks=(), lines=()):
        self.status, self._chunks, self._lines = status, list(chunks), list(lines)
        self.headers = {"Content-Length": str(sum(len(c) for c in self._chunks))}
        outer = self

        class Content:
            async def iter_chunked(self, n):
                for c in outer._chunks:
                    yield c

            def __aiter__(self):
                async def gen():
                    for l in outer._lines:
                        yield l
                return gen()
        self.content = Content()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class Session:
    def __init__(self, resp):
        self.resp, self.posted = resp, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def get(self, url, **kw):
        return self.resp

    def post(self, url, json=None, **kw):
        self.posted.append((url, json))
        return self.resp


def fake_mac(tmp_path, monkeypatch, signature_ok=True):
    monkeypatch.setattr(osu.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(osu.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(osu, "app_paths", lambda: [tmp_path / "Applications" / "Ollama.app"])
    monkeypatch.setattr(osu.os, "access", lambda p, mode: False)        # /Applications not writable: use ~/Applications
    ran = []

    async def run(*args, timeout=120):
        ran.append(args)
        if args[0] == "ditto" and args[1] == "-x":
            (Path(args[4]) / "Ollama.app" / "Contents").mkdir(parents=True)
        elif args[0] == "ditto":
            Path(args[2]).mkdir(parents=True, exist_ok=True)
        elif args[0] == "codesign" and not signature_ok:
            return 1, "a sealed resource is missing or invalid"
        elif args[0] == "spctl":
            return 0, "accepted\nsource=Notarized Developer ID\norigin=Developer ID Application: Ollama Inc. (TEAMID)"
        return 0, ""
    started = {"up": False}

    async def fetch(url, timeout):
        if url.endswith("/api/version") and started["up"]:
            return {"version": "0.30.1"}
        raise ConnectionRefusedError()

    async def run_and_start(*args, timeout=120):
        if args[0] == "open":
            started["up"] = True
        return await run(*args, timeout=timeout)
    setup = osu.OllamaSetup(fetch_json=fetch, run=run_and_start, http=lambda: Session(Resp(chunks=[b"PK" + b"x" * 1000])))
    return setup, ran


def test_install_checks_the_signature_installs_and_starts_ollama(tmp_path, monkeypatch):
    async def go():
        setup, ran = fake_mac(tmp_path, monkeypatch)
        real_sleep = asyncio.sleep
        monkeypatch.setattr(osu.asyncio, "sleep", lambda s: real_sleep(0))
        assert (await setup.local_status())["installed"] is False
        setup.start_install()
        with pytest.raises(HubError, match="Already installing"):
            setup.start_install()
        await asyncio.gather(*setup._tasks)
        st = setup.install_state
        assert st["step"] == "done", st
        assert st["version"] == "0.30.1" and "Ollama Inc." in st["signed_by"] and st["bytes"] == 1002
        cmds = [a[0] for a in ran]
        assert cmds == ["ditto", "codesign", "spctl", "ditto", "launchctl", "open"]
        assert ("launchctl", "setenv", "OLLAMA_KEEP_ALIVE", "5m") in ran
        assert (tmp_path / "Applications" / "Ollama.app").exists()
        assert (await setup.local_status())["installed"] is True
    asyncio.run(go())


def test_a_bad_signature_installs_nothing(tmp_path, monkeypatch):
    async def go():
        setup, ran = fake_mac(tmp_path, monkeypatch, signature_ok=False)
        setup.start_install()
        await asyncio.gather(*setup._tasks)
        assert setup.install_state["step"] == "failed" and "signature check failed" in setup.install_state["error"]
        assert not (tmp_path / "Applications" / "Ollama.app").exists()
        assert [a[0] for a in ran] == ["ditto", "codesign"]
    asyncio.run(go())


def test_install_refuses_off_a_mac(monkeypatch):
    monkeypatch.setattr(osu.platform, "system", lambda: "Linux")
    with pytest.raises(HubError, match="Mac only"):
        osu.OllamaSetup(fetch_json=None).start_install()


def test_model_downloads_report_progress_and_explain_unknown_models():
    async def go():
        lines = [json.dumps(x).encode() + b"\n" for x in (
            {"status": "pulling manifest"}, {"status": "pulling abc", "total": 8_000, "completed": 4_000},
            {"status": "verifying sha256 digest"}, {"status": "success"})]
        session = Session(Resp(lines=lines))
        setup = osu.OllamaSetup(fetch_json=None, http=lambda: session)
        p = setup.start_pull("http://100.64.0.2:11434", "gemma4:26b", "Intel Mac")
        assert setup.start_pull("http://100.64.0.2:11434", "gemma4:26b", "Intel Mac") is p        # not twice at once
        await asyncio.gather(*setup._tasks)
        assert p["step"] == "done" and p["total"] == 8_000 and session.posted == [("http://100.64.0.2:11434/api/pull", {"model": "gemma4:26b", "stream": True})]

        bad = osu.OllamaSetup(fetch_json=None, http=lambda: Session(Resp(lines=[b'{"error":"pull model manifest: file does not exist"}\n'])))
        q = bad.start_pull("http://127.0.0.1:11434", "gemma9:1b", "This Mac")
        await asyncio.gather(*bad._tasks)
        assert q["step"] == "failed" and "doesn't have a model called gemma9:1b" in q["error"]
        with pytest.raises(HubError):
            bad.start_pull("http://127.0.0.1:11434", "rm -rf /", "This Mac")
    asyncio.run(go())
