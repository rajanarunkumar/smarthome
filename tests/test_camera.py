"""The DeepLens camera: hubcam on the device (motion, token, HTTP) and the hub side (events, AI job, pruning)."""

import asyncio
import importlib.util
import json
import sqlite3
import threading
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")


def load_hubcam():
    spec = importlib.util.spec_from_file_location("hubcam", ROOT / "deeplens" / "hubcam.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_hubcam_source_is_python_35_compatible():
    src = (ROOT / "deeplens" / "hubcam.py").read_text()
    import re
    assert not re.search(r"""(?<![A-Za-z0-9_])f["']""", src), "f-strings need Python 3.6; the DeepLens has 3.5"
    assert ":=" not in src and "ThreadingHTTPServer" not in src and "from __future__ import annotations" not in src


def test_hubcam_detects_motion_and_only_answers_with_the_token(tmp_path):
    hc = load_hubcam()
    scene = {"frame": np.full((720, 1280, 3), 90, np.uint8)}

    class FakeFrames:
        source = "test"

        def read(self):
            return scene["frame"].copy()
    hc.Frames = FakeFrames
    cfg = dict(hc.DEFAULTS, fps=20.0, min_gap_s=0, token="t" * 32)
    cam = hc.Camera(cfg)
    threading.Thread(target=cam.run, daemon=True).start()
    server = hc.Server(("127.0.0.1", 0), hc.make_handler(cam, cfg["token"]))
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def get(path, token="t" * 32):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    try:
        assert get("/health", token="wrong")[0] == 401 and get("/snapshot.jpg", token="")[0] == 401
        time.sleep(0.6)
        status, body = get("/health")
        assert status == 200 and json.loads(body)["source"] == "test"
        assert json.loads(get("/events?after=0&wait=0")[1])["events"] == []     # a still picture: no motion
        assert get("/snapshot.jpg")[1][:2] == b"\xff\xd8"
        t0 = time.time()
        threading.Timer(0.5, lambda: scene.update(frame=cv2.rectangle(scene["frame"].copy(), (300, 200), (800, 650), (250, 250, 250), -1))).start()
        events = json.loads(get("/events?after=0&wait=8")[1])["events"]          # long-poll returns when motion starts
        assert events and events[0]["changed"] >= 0.02 and time.time() - t0 < 6
        status, jpeg = get(f"/events/{events[0]['id']}.jpg")
        assert status == 200 and jpeg[:2] == b"\xff\xd8"
        assert get("/events/123.jpg")[0] == 404 and get("/events?after=x")[0] == 400
    finally:
        server.shutdown()


class FakeCam:
    def __init__(self):
        self.events, self.token = [], "k" * 32

    async def get_json(self, url, token, timeout):
        assert token == self.token
        if url.endswith("/health"):
            return {"ok": True, "source": "awscam"}
        after = int(url.split("after=")[1].split("&")[0])
        return {"events": [e for e in self.events if e["id"] > after]}

    async def get_bytes(self, url, token, timeout):
        return b"\xff\xd8jpeg"


class Secrets(dict):
    def get(self, k, d=None):
        return super().get(k, d)

    def set(self, k, v):
        self[k] = v


def test_hub_stores_events_queues_an_ai_check_and_reads_the_answer(tmp_path):
    from hub.camera import Camera, parse_reply
    from hub.localai import JobQueue, Machines

    async def go():
        db = sqlite3.connect(":memory:", check_same_thread=False)     # as the hub's own connection
        db.row_factory = sqlite3.Row
        secrets = Secrets(ai_machines=[{"id": "m1", "name": "Intel Mac", "url": "http://100.64.0.2:11434", "role": "background", "model": "gemma4:26b"}])
        jobs = JobQueue(db, Machines(secrets))
        fake = FakeCam()
        cam = Camera(secrets, db, tmp_path / "camera", jobs=jobs, http=fake)
        await cam.connect("10.0.0.40", fake.token)
        cam.close()
        assert secrets["deeplens"]["url"] == "http://10.0.0.40:8085"
        now = time.time()
        fake.events = [{"id": 101, "t": now - 5, "changed": 0.04}, {"id": 102, "t": now, "changed": 0.1}]
        assert await cam.poll_once(wait=0) == 2 and await cam.poll_once(wait=0) == 0         # nothing twice
        rows = cam.events()
        assert [r["camera_event"] for r in rows] == [102, 101] and all(r["has_image"] and r["job_id"] for r in rows)
        job = jobs.get(rows[0]["job_id"])
        assert job["kind"] == "camera" and job["priority"] == 2
        payload = json.loads(db.execute("SELECT payload FROM ai_jobs WHERE id = ?", (job["id"],)).fetchone()[0])
        assert Path(payload["image_path"]).exists() and "JSON" in payload["prompt"]
        await cam._on_done({"payload": json.dumps(payload),
                            "result": {"text": '```json\n{"people": 1, "vehicles": 0, "animals": 0, "package": true, "summary": "A courier leaves a box.", "important": true}\n```'}})
        top = cam.events()[0]
        assert top["people"] == 1 and top["package"] == 1 and top["important"] == 1 and top["summary"] == "A courier leaves a box."
        assert [e["camera_event"] for e in cam.events(important_only=True)] == [102]
        assert cam.image(top["id"]).read_bytes() == b"\xff\xd8jpeg"
        # Old snapshots go after 7 days, files included.
        db.execute("UPDATE camera_events SET t = '2020-01-01T00:00:00' WHERE camera_event = 101")
        old_image = Path(db.execute("SELECT image FROM camera_events WHERE camera_event = 101").fetchone()[0])
        cam._prune()
        assert [e["camera_event"] for e in cam.events()] == [102] and not old_image.exists()
    asyncio.run(go())


def test_model_replies_are_read_loosely():
    from hub.camera import parse_reply
    assert parse_reply('Sure! {"people": 2, "summary": "Two people at the door"}')["important"] is True
    r = parse_reply("I can't tell.")
    assert r["people"] == 0 and r["important"] is False and r["summary"] == "I can't tell."
