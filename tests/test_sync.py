"""Replica hubs: joining from a baseline, changes both ways, conflicts, shared sign-ins, the S3 leader lease and locks."""

import asyncio
import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path

import pytest

from hub import sync as sync_mod
from hub.auth import Auth, Pending
from hub.config import Secrets
from hub.models import ScheduleIn
from hub.scheduler import HubScheduler
from hub.store import Store
from hub.sync import Gone, Sync, SyncError, peer_token

S3_CFG = {"bucket": "my-bucket", "region": "us-east-2", "prefix": "smarthome"}


class ClientError(Exception):
    def __init__(self, code, status):
        super().__init__(code)
        self.response = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}


class EndpointConnectionError(Exception):
    pass


class FakeS3:
    """get_object / put_object with S3's conditional writes (If-None-Match, If-Match)."""

    def __init__(self):
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.n = 0
        self.down = False

    def get_object(self, Bucket, Key):
        if self.down:
            raise EndpointConnectionError("no route")
        if Key not in self.objects:
            raise ClientError("NoSuchKey", 404)
        body, etag = self.objects[Key]

        class Body:
            def read(self):
                return body
        return {"Body": Body(), "ETag": etag}

    def put_object(self, Bucket, Key, Body, IfNoneMatch=None, IfMatch=None, **kw):
        if self.down:
            raise EndpointConnectionError("no route")
        if IfNoneMatch == "*" and Key in self.objects:
            raise ClientError("PreconditionFailed", 412)
        if IfMatch is not None and (Key not in self.objects or self.objects[Key][1] != IfMatch):
            raise ClientError("PreconditionFailed", 412)
        self.n += 1
        etag = f'"{self.n}"'
        self.objects[Key] = (Body, etag)
        return {"ETag": etag}


class Network:
    """Routes one hub's calls to another, as HttpPeer does over the tailnet."""

    def __init__(self):
        self.hubs: dict[str, "FakeHub"] = {}
        self.down: set[str] = set()

    def peer(self, address, token):
        net = self

        class LocalPeer:
            def _target(self):
                if address in net.down or address not in net.hubs:
                    raise SyncError(f"Can't reach {address}")
                target = net.hubs[address].sync
                if token != peer_token(target.key):
                    raise SyncError("401 Wrong sync token")
                return target

            async def log(self, after, me):
                return json.loads(json.dumps(self._target().serve_log(after, me["hub"], me["name"], me["address"] or "")))

            async def snapshot(self):
                return json.loads(json.dumps(self._target().build_snapshot()))

            async def poke(self, hub):
                return await self._target().on_poke(hub)

            async def hello(self, me):
                return self._target().on_hello(me)

            async def bye(self, hub):
                self._target().on_bye(hub)

            async def photo(self, name):
                path = self._target().photo_path(name)
                return path.read_bytes() if path else None
        return LocalPeer()


class FakeHub:
    def __init__(self, tmp: Path, name: str, net: Network, s3: FakeS3):
        self.address = f"https://{name}.tail.ts.net"
        self.folder = tmp / name
        self.folder.mkdir()
        self.secrets = Secrets(self.folder / "secrets.json")
        self.secrets.set("s3_backup", S3_CFG)
        self.store = Store(self.folder / "hub.db")
        self.db = self.store.db
        self.auth = Auth(self.secrets, self.db)
        self.applied: list[tuple] = []
        self.scheduler = HubScheduler(self.db, self._apply)
        self.sync = Sync(self.secrets, self.db, self.folder, store_factory=lambda cfg: s3, peer_factory=net.peer,
                         origins=lambda: self.auth.origins)
        self.scheduler.coord = self.sync
        self.touched: list[set] = []
        self.sync.on_applied.append(self.touched.append)
        net.hubs[self.address] = self

    async def _apply(self, device_id, state):
        self.applied.append((device_id, state.on))

    def rooms(self):
        return sorted((r["id"], r["name"]) for r in self.store.rooms())


@pytest.fixture
def pair(tmp_path):
    net, s3 = Network(), FakeS3()
    a, b = FakeHub(tmp_path, "old-mac", net, s3), FakeHub(tmp_path, "new-mac", net, s3)
    return a, b, net, s3


def run(coro):
    return asyncio.run(coro)


async def joined(a, b):
    info = await a.sync.start_new("Old Mac", a.address)
    await b.sync.join(a.address, info["key"], "New Mac", b.address)
    return info


def test_join_starts_from_the_old_hub_and_keeps_each_hubs_own_fields(pair):
    a, b, _net, _s3 = pair
    kitchen = a.store.add_room("Kitchen")
    a.store.set_device_room("kasa:1", kitchen["id"])
    a.store.set_device_name("govee:9", "Porch")
    a.secrets.set("auth", {"google_client_id": "old.apps.googleusercontent.com", "allowed_emails": ["me@example.com"],
                           "origins": [a.address]})
    a.secrets.set("ring", {"email": "me@example.com", "token": {"refresh": "old-mac-token"}, "hardware_id": "hw-a"})
    a.secrets.set("lennox", {"email": "me@example.com", "password": "pw", "app_id": "smarthomehubaaaa"})
    a.secrets.set("govee_api_key", "govee-key")
    (a.folder / "backup.key").write_text("old-mac-backup-key")
    b.secrets.set("auth", {"google_client_id": "new.apps.googleusercontent.com", "allowed_emails": ["me@example.com"],
                           "origins": [b.address]})
    b.store.add_room("Leftover")   # replaced by the baseline

    run(joined(a, b))

    assert b.rooms() == a.rooms() == [(kitchen["id"], "Kitchen")]
    assert b.store.room_map() == {"kasa:1": kitchen["id"]}
    assert b.store.device_names() == {"govee:9": "Porch"}
    auth = b.secrets.get("auth")
    assert auth["google_client_id"] == "old.apps.googleusercontent.com" and auth["origins"] == [b.address]
    assert b.secrets.get("ring") == {"email": "me@example.com"}           # Ring: sign in once on this hub
    lennox = b.secrets.get("lennox")
    assert lennox["password"] == "pw" and lennox["app_id"].startswith("smarthomehub") and lennox["app_id"] != "smarthomehubaaaa"
    assert b.secrets.get("govee_api_key") == "govee-key"
    assert (b.folder / "backup.key").read_text() == "old-mac-backup-key"  # one recovery key for both hubs' backups
    assert b.sync.peers() == {a.sync.hub_id: {"name": "Old Mac", "address": a.address}}
    assert a.sync.peers() == {b.sync.hub_id: {"name": "New Mac", "address": b.address}}
    assert "sync" not in json.dumps(b.sync.build_snapshot()["secrets"])


def test_changes_travel_both_ways_including_deletes(pair):
    a, b, _net, _s3 = pair
    office = a.store.add_room("Office")
    a.store.set_device_room("kasa:1", office["id"])
    run(joined(a, b))

    den = b.store.add_room("Den")                   # made on the new Mac
    b.store.set_device_name("kasa:2", "Lamp")
    run(a.sync.cycle())
    assert (den["id"], "Den") in a.rooms() and a.store.device_names()["kasa:2"] == "Lamp"

    a.store.rename_room(den["id"], "Study")         # changed on the old Mac
    a.store.delete_room(office["id"])               # cascades kasa:1's assignment on this hub
    run(b.sync.cycle())
    assert b.rooms() == a.rooms() == [(den["id"], "Study")]
    assert b.store.room_map() == {}


def test_the_same_row_changed_on_both_hubs_ends_the_same_on_both(pair):
    a, b, _net, _s3 = pair
    run(joined(a, b))
    a.store.set_device_name("hue:1", "Old Mac's name")
    run(a.sync.cycle())                              # stamped first
    time.sleep(0.002)
    b.store.set_device_name("hue:1", "New Mac's name")
    run(b.sync.cycle())
    run(a.sync.cycle())
    run(b.sync.cycle())
    assert a.store.device_names() == b.store.device_names() == {"hue:1": "New Mac's name"}


def test_a_room_made_with_the_same_name_on_both_hubs_becomes_one_room(pair):
    a, b, _net, _s3 = pair
    run(joined(a, b))
    a.store.add_room("Garage")
    time.sleep(0.002)
    b.store.add_room("Garage")
    for _ in range(2):
        run(a.sync.cycle())
        run(b.sync.cycle())
    assert a.rooms() == b.rooms() and [n for _i, n in a.rooms()] == ["Garage"]


def test_settings_sync_but_ring_tokens_stay_on_each_hub(pair):
    a, b, _net, _s3 = pair
    a.secrets.set("ring", {"email": "me@example.com", "token": {"t": "a"}})
    run(joined(a, b))
    b.secrets.set("ring", {"email": "me@example.com", "token": {"t": "b"}})  # signed in on the new Mac too
    a.secrets.set("ring", {"email": "me@example.com", "token": {"t": "a2"}})  # Ring refreshed the old Mac's token
    a.secrets.set("tariff", {"plan": "free nights"})
    run(b.sync.cycle())
    assert b.secrets.get("ring")["token"] == {"t": "b"}
    assert b.secrets.get("tariff") == {"plan": "free nights"}
    assert "__secrets__:tariff" in set().union(*b.touched)


def test_a_sign_in_on_one_hub_works_on_the_other_at_once(pair):
    a, b, _net, _s3 = pair
    a.secrets.set("auth", {"google_client_id": "x", "allowed_emails": ["me@example.com"], "origins": [a.address]})
    run(joined(a, b))
    token = a.auth.create_session("me@example.com", "google")
    key = a.auth._put(Pending("passkey-login", b"\x01challenge", "https://hub.tail.ts.net", None, time.time() + 300))
    run(a.sync.replicate())                         # what the middleware does before answering a sign-in step
    assert b.auth.session(token)["email"] == "me@example.com"
    pending = b.auth._take(key, "passkey-login")    # Face ID's answer came back to the other hub
    assert pending.value == b"\x01challenge"
    run(b.sync.replicate())
    with pytest.raises(Exception):
        a.auth._take(key, "passkey-login")          # used once, on either hub
    b.auth.end_session(token)
    run(b.sync.replicate())
    assert a.auth.session(token) is None            # signing out on one signs out on both


def test_leader_lease_takeover_and_one_time_locks(pair, monkeypatch):
    a, b, _net, s3 = pair
    run(joined(a, b))
    now = [1_000_000.0]
    monkeypatch.setattr(sync_mod.time, "time", lambda: now[0])
    caught_up = []

    async def catch_up():
        caught_up.append(True)
    b.sync.on_leader.append(catch_up)

    run(a.sync.lease_tick())
    run(b.sync.lease_tick())
    assert a.sync.leader() and not b.sync.leader()
    assert run(a.sync.claim("schedule/7/2026-12-25 07:00"))
    assert not run(b.sync.claim("schedule/7/2026-12-25 07:00"))   # not the leader

    now[0] += sync_mod.LEASE_SECONDS + sync_mod.SKEW_SECONDS - 1  # the old Mac went quiet: not long enough yet
    run(b.sync.lease_tick())
    assert not b.sync.leader()
    now[0] += 2
    run(b.sync.lease_tick())
    assert b.sync.leader() and caught_up == [True]
    assert not run(b.sync.claim("schedule/7/2026-12-25 07:00"))   # the old leader already ran this one
    assert run(b.sync.claim("schedule/7/2026-12-25 07:01"))
    run(a.sync.lease_tick())                                        # the old Mac wakes up
    assert not a.sync.leader()


def test_the_leader_keeps_acting_when_s3_is_unreachable(pair):
    a, b, _net, s3 = pair
    run(joined(a, b))
    run(a.sync.lease_tick())
    assert a.sync.leader()
    s3.down = True
    run(a.sync.lease_tick())
    run(b.sync.lease_tick())
    assert a.sync.leader() and not b.sync.leader() and a.sync.lease_error
    assert run(a.sync.claim("irrigation/3/2026-12-25 05:00"))


def test_only_the_leader_runs_a_schedule_and_only_once(pair):
    a, b, _net, _s3 = pair
    run(joined(a, b))
    run(a.sync.lease_tick())
    run(b.sync.lease_tick())
    spec = ScheduleIn(name="Porch on", device_ids=["kasa:1"], action={"on": True}, trigger={"type": "time", "time": "07:00"},
                      days=["fri"])
    run(a.scheduler.create_schedule(spec, ["kasa:1"]))
    run(b.sync.cycle())
    friday_7 = datetime(2026, 12, 25, 7, 0)
    assert run(b.scheduler.run_due(friday_7)) == []          # follower
    assert len(run(a.scheduler.run_due(friday_7))) == 1
    b.sync._is_leader = True                                  # both think they lead (the lease just moved)
    assert run(b.scheduler.run_due(friday_7)) == []          # the lock stops a second run
    assert a.applied == [("kasa:1", True)] and b.applied == []


def test_a_hub_away_too_long_is_told_to_join_again(pair):
    a, b, _net, _s3 = pair
    run(joined(a, b))
    for i in range(5):
        a.store.set_device_name(f"x:{i}", "n")
    a.sync.seal_outbox()
    with a.sync.sdb.lock:
        a.db.execute("UPDATE _sync_log SET at = ?", (time.time() - 40 * 86400,))
        a.db.execute("UPDATE _sync_kv SET v = ? WHERE k LIKE 'seen:%'", (time.time() - 40 * 86400,))
        a.db.commit()
    a.sync.prune()
    with pytest.raises(Gone):
        a.sync.serve_log(0, b.sync.hub_id)


def test_photos_follow_their_rows(pair):
    a, b, _net, _s3 = pair
    (a.folder / "photos").mkdir()
    (a.folder / "photos" / "zone1-20261225-070000.jpg").write_bytes(b"\xff\xd8 jpeg")
    a.db.execute("CREATE TABLE zone_photos (id INTEGER PRIMARY KEY, zone INTEGER NOT NULL, taken TEXT NOT NULL, file TEXT NOT NULL, "
                 "green_share REAL, coverage REAL, vari REAL, ai TEXT)")
    b.db.execute("CREATE TABLE zone_photos (id INTEGER PRIMARY KEY, zone INTEGER NOT NULL, taken TEXT NOT NULL, file TEXT NOT NULL, "
                 "green_share REAL, coverage REAL, vari REAL, ai TEXT)")
    a.db.execute("INSERT INTO zone_photos (id, zone, taken, file) VALUES (5, 1, '2026-12-25T07:00', 'zone1-20261225-070000.jpg')")
    a.db.commit()
    run(joined(a, b))
    assert (b.folder / "photos" / "zone1-20261225-070000.jpg").read_bytes() == b"\xff\xd8 jpeg"


def test_a_wrong_key_or_unreachable_hub_cannot_join(pair):
    a, b, net, _s3 = pair
    run(a.sync.start_new("Old Mac", a.address))
    import base64
    from hub.models import HubError
    with pytest.raises(HubError):
        run(b.sync.join(a.address, base64.b64encode(bytes(32)).decode(), "New Mac", b.address))
    assert not b.sync.enabled
    net.down.add(a.address)
    with pytest.raises(HubError):
        run(b.sync.join(a.address, a.sync.sync_key(), "New Mac", b.address))
    with pytest.raises(HubError):
        run(b.sync.start_new("Second", b.address))            # this bucket folder already has hubs


def test_peer_routes_need_the_sync_token(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTHOME_HOME", str(tmp_path))
    from fastapi.testclient import TestClient
    from hub import app as app_module
    with TestClient(app_module.app) as client:
        hub = app_module.app.state.hub
        assert client.get("/api/sync/peer/log").status_code == 401
        hub.secrets.set("sync", {"hub_id": "abc", "key": __import__("base64").b64encode(bytes(range(32))).decode(),
                                 "name": "x", "address": "https://x.tail.ts.net", "peers": {}})
        assert client.get("/api/sync/peer/log", headers={"X-Sync-Token": "nope"}).status_code == 401
        api = {"Authorization": f"Bearer {hub.secrets.access_token()}"}
        assert client.get("/api/sync/peer/log", headers=api).status_code == 401   # the API token isn't enough
        ok = client.get("/api/sync/peer/log", headers={"X-Sync-Token": peer_token(bytes(range(32)))})
        assert ok.status_code == 200 and ok.json()["hub"] == "abc"
        assert client.get("/api/sync/key", headers=api).status_code == 403     # a person, not a script


def test_joining_a_real_hub_over_its_http_routes(tmp_path, monkeypatch):
    """The new Mac joins the old one through the real /api/sync/peer/* routes (HttpPeer, retries, compression)."""
    monkeypatch.setenv("SMARTHOME_HOME", str(tmp_path / "old"))
    s3 = FakeS3()
    from hub import backup
    monkeypatch.setattr(backup, "make_client", lambda cfg: s3)
    from fastapi.testclient import TestClient
    from hub import app as app_module
    from hub.sync import HttpPeer

    class Adapter:  # TestClient (blocking) behind HttpPeer's async client interface
        def __init__(self, client):
            self.client = client

        async def request(self, method, url, headers=None, **kw):
            kw.pop("timeout", None)
            return self.client.request(method, url, headers=headers, **kw)

    with TestClient(app_module.app, base_url="http://testserver") as client:
        old = app_module.app.state.hub
        old.secrets.set("s3_backup", S3_CFG)
        old.secrets.set("auth", {"google_client_id": "old-id", "allowed_emails": ["me@example.com"],
                                 "origins": ["https://hub.example.ts.net"]})
        monkeypatch.setattr(old.auth, "session", lambda cookie: {"email": "me@example.com", "method": "passkey"})
        origin = {"Origin": "https://hub.example.ts.net"}
        porch = client.post("/api/rooms", json={"name": "Porch"}, headers=origin)
        assert porch.status_code == 200, porch.text
        r = client.post("/api/sync/start", json={"name": "Old Mac", "address": "http://testserver"}, headers=origin)
        assert r.status_code == 200, r.text
        key = r.json()["key"]

        net = Network()
        new = FakeHub(tmp_path, "new-mac", net, s3)
        new.sync._peer_factory = lambda address, token: HttpPeer(address, token, client=Adapter(client))
        report = run(new.sync.join("http://testserver", key, "New Mac", new.address))
        assert report["from"] == "Old Mac"
        assert [n for _i, n in new.rooms()] == ["Porch"]
        assert new.secrets.get("auth")["google_client_id"] == "old-id"
        assert client.get("/api/sync").json()["peers"][0]["address"] == new.address  # the old Mac learnt the new one

        client.post("/api/rooms", json={"name": "Garage"}, headers=origin)
        run(new.sync.cycle())
        assert sorted(n for _i, n in new.rooms()) == ["Garage", "Porch"]
        with pytest.raises(SyncError):
            run(HttpPeer("http://testserver", "wrong", client=Adapter(client)).log(0, new.sync.me()))


def test_s3_without_list_permission_still_elects_a_leader(pair):
    """Without s3:ListBucket, S3 answers 403 (not 404) for a file that doesn't exist yet."""
    a, b, _net, s3 = pair
    real_get = s3.get_object

    def get_403_when_missing(Bucket, Key):
        if Key not in s3.objects:
            raise ClientError("AccessDenied", 403)
        return real_get(Bucket, Key)
    s3.get_object = get_403_when_missing
    run(joined(a, b))
    run(b.sync.lease_tick())
    assert a.sync.leader() and not b.sync.leader() and not b.sync.lease_error

    s3.get_object = lambda Bucket, Key: (_ for _ in ()).throw(ClientError("AccessDenied", 403))  # reads really refused
    b.sync._is_leader = False
    run(b.sync.lease_tick())
    assert "GetObject" in b.sync.lease_error and not b.sync.leader()


def test_a_change_made_while_a_hub_joins_is_not_lost(pair):
    a, b, _net, _s3 = pair
    info = run(a.sync.start_new("Old Mac", a.address))
    snap = a.sync.build_snapshot()
    a.store.add_room("Made during the join")
    a.sync.seal_outbox()
    a.sync.prune()                                   # no other hub yet: recent changes must stay for the joiner
    assert a.db.execute("SELECT COUNT(*) FROM _sync_log").fetchone()[0] >= 1
    run(b.sync.join(a.address, info["key"], "New Mac", b.address))
    assert "Made during the join" in [n for _i, n in b.rooms()]
    assert snap["pointers"][a.sync.hub_id] >= 0


def test_a_sign_in_isnt_held_up_by_a_hub_that_is_off(pair):
    a, b, net, _s3 = pair
    run(joined(a, b))
    net.down.add(b.address)
    a.auth.create_session("me@example.com", "google")
    run(a.sync.replicate())                           # fails once and is remembered
    t0 = time.monotonic()
    run(a.sync.replicate())
    assert time.monotonic() - t0 < 0.1
