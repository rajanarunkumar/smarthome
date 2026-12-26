"""Replica hubs: two or more Macs that each run the whole hub and keep each other in step.

Every hub keeps a full copy of the data, answers the app on its own and keeps
working if the others are off. With a Tailscale Service in front (README →
Replica hubs → One address) the app reaches whichever hub is up at one address.

The hubs talk to each other directly over the tailnet, at each Mac's own
https://<mac>.<tailnet>.ts.net address, with the sync token (derived from the
sync key) in X-Sync-Token. Every call retries with backoff.

  GET  /api/sync/peer/log?after=N   this hub's changes after N (the other hub pulls them)
  POST /api/sync/peer/poke          "I have changes": the other hub pulls right away
  GET  /api/sync/peer/snapshot      everything shared, for a hub that joins
  POST /api/sync/peer/hello         a joining hub introduces itself
  GET  /api/sync/peer/photo/NAME    a zone photo

What is shared: rooms, names, hub schedules, sprinkler programs and history,
flow tests, electricity, water, weather, thermostat, pool and bill history; the
settings and logins (Google sign-in client ID and allowed emails included);
and the sign-ins themselves (sessions, passkeys, app tokens and sign-ins in
progress), so the app stays signed in whichever hub answers. Each hub keeps
for itself: its own addresses (auth origins), the Ring and Nest login tokens
(both services replace them on every refresh, so one shared token would keep
signing the other hub out), the per-install ids Ecovacs, Lennox and LG ThinQ
use to tell clients apart, and its backup log.

How changes travel: SQLite triggers note every changed row in _sync_outbox.
Each change is then stamped with a hybrid logical clock and written to
_sync_log with the row's current values. The other hubs pull the log. A row
changed on two hubs at once keeps the newer change, decided the same way on
every hub; a change of ours that the others haven't pulled yet always wins
over an incoming one. Sign-ins are pushed to the other hubs before the sign-in
answer goes back, so the next request can land on any hub.

Who runs the automations: every hub serves the app, but only the leader runs
hub schedules, sprinkler programs, flow tests, the nightly backup and the
collectors (meter, water, weather, activity). The leader is chosen through S3
(the bucket from Settings → Backup), because two hubs alone can't tell "the
other hub is down" from "the link between us is down". The leader renews a
lease (leader.json) every 15 s; if it stops for about 75 s, another hub takes
over (S3 conditional writes let only one win). Each run of a job also takes a
one-time lock in S3 first (ShedLock style: locks/schedule/12/2026-12-25_07-00),
so a job can't run twice while the lease changes hands, and a new leader
catches up on the last few minutes. If S3 can't be reached, the leader keeps
acting and the others never take over; the one case that can double an action
is a hub that loses the internet while the other still reaches S3.

A hub that hasn't heard from the others for 25 days joins again: the log keeps
30 days.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets as pysecrets
import shutil
import socket
import sqlite3
import threading
import time
import uuid
import zlib
from pathlib import Path
from typing import Any, Awaitable, Callable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .config import Secrets
from .models import HubError

log = logging.getLogger(__name__)

# Tables every hub shares. Anything else in hub.db (the backup log, sync's own tables) stays per hub.
SYNCED_TABLES = (
    "rooms", "device_rooms", "device_names", "favorites",
    "hub_schedules", "irrigation_programs", "irrigation_decisions", "flow_tests", "trials", "watering",
    "water_hourly", "water_daily", "water_events", "weather",
    "gas_daily", "leviton_daily",
    "energy_interval", "device_activity", "device_watts", "fixed_loads", "device_estimated", "device_reported",
    "hvac_samples", "hvac_maintenance", "pool_samples", "pool_maintenance", "bills", "zone_photos",
    "sessions", "passkeys", "app_tokens", "auth_pending",
)
SECRETS = "__secrets__"
LOCAL_KEYS = {"sync"}  # how this hub reaches the others: never shared
# Fields of a shared setting that each hub keeps for itself. A generator makes one for a hub that has none yet.
LOCAL_FIELDS: dict[str, dict[str, Callable[[], Any] | None]] = {
    "auth": {"origins": None},                                   # each hub's own addresses
    "ring": {"token": None, "hardware_id": None},                # Ring replaces its token on every refresh
    "nest": {"refresh_token": None},                             # so does Google, for Nest
    "pentair": {"access_token": None, "id_token": None},         # short-lived, refreshed hourly
    "ecovacs": {"device_id": lambda: uuid.uuid4().hex},          # its MQTT client id: two the same kick each other off
    "lennox": {"app_id": lambda: "smarthomehub" + pysecrets.token_hex(6)},
    "thinq": {"client_id": lambda: f"smarthome-hub-{uuid.uuid4()}"},
}

CYCLE_SECONDS = 30        # pull from every hub at least this often
RENEW_SECONDS = 15        # leader lease renewal
LEASE_SECONDS = 60        # a lease lasts this long without renewal
SKEW_SECONDS = 15         # extra wait before taking an expired lease, for clocks that differ a little
CATCH_UP_MINUTES = 3      # a new leader re-checks this many past minutes of schedules (locks stop doubles)
KEEP_DAYS = 30            # the log keeps this long for a hub that is away
STALE_DAYS = 25
PAGE = 2000               # log entries per call
PHOTOS_PER_PASS = 20
RETRIES = 3
TIMEOUT = 20
MAGIC = b"SHS1"
TAILSCALE_PATHS = ("/usr/local/bin/tailscale", "/opt/homebrew/bin/tailscale",
                   "/Applications/Tailscale.app/Contents/MacOS/Tailscale")


class SyncError(Exception):
    pass


class Gone(SyncError):
    """The other hub no longer has the changes this hub needs: join again."""


class Conflict(Exception):
    """An S3 conditional write lost: someone else wrote first."""


class Denied(Exception):
    """S3 refused a read. Without s3:ListBucket, that is also how S3 answers for a file that doesn't exist."""


# ---------- keys and encryption (S3 lease and locks) ----------
def seal(key: bytes, name: str, data: bytes) -> bytes:
    nonce = os.urandom(12)
    return MAGIC + nonce + AESGCM(key).encrypt(nonce, zlib.compress(data, 6), name.encode())


def unseal(key: bytes, name: str, blob: bytes) -> bytes:
    if blob[:4] != MAGIC:
        raise SyncError(f"{name} isn't a hub sync file")
    try:
        return zlib.decompress(AESGCM(key).decrypt(blob[4:16], blob[16:], name.encode()))
    except InvalidTag:
        raise SyncError(f"{name} in S3 was written with a different sync key") from None


def parse_key(text: str) -> bytes:
    try:
        key = base64.b64decode((text or "").strip(), validate=True)
    except ValueError:
        key = b""
    if len(key) != 32:
        raise HubError(400, "That isn't a sync key. Copy it from Settings → Sync on the other hub.")
    return key


def peer_token(key: bytes) -> str:
    return hmac.new(key, b"smarthome-sync-peer-v1", hashlib.sha256).hexdigest()


def clean_address(text: str) -> str:
    text = (text or "").strip().rstrip("/")
    if not re.fullmatch(r"https?://[A-Za-z0-9.-]+(:\d+)?", text):
        raise HubError(400, "Enter the other hub's address, like https://mac.tailnet.ts.net")
    return text


async def device_address() -> str | None:
    """This Mac's own https://<name>.<tailnet>.ts.net, from Tailscale."""
    exe = shutil.which("tailscale") or next((p for p in TAILSCALE_PATHS if os.path.exists(p)), None)
    if not exe:
        return None
    try:
        proc = await asyncio.create_subprocess_exec(exe, "status", "--json", stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.DEVNULL,
                                                    env={**os.environ, "TAILSCALE_BE_CLI": "1"})
        out, _ = await asyncio.wait_for(proc.communicate(), 5)
        name = (json.loads(out).get("Self") or {}).get("DNSName", "").rstrip(".")
        return f"https://{name}" if name else None
    except Exception:  # noqa: BLE001
        return None


# ---------- S3: the leader lease and one-time locks ----------
class S3Store:
    """The two S3 calls sync needs, under <prefix>/sync/. Blocking: call them with asyncio.to_thread."""

    def __init__(self, client, bucket: str, prefix: str = "") -> None:
        self.client, self.bucket = client, bucket
        self.base = (prefix.strip("/") + "/sync/").lstrip("/")

    @staticmethod
    def _code(exc) -> tuple[str, int]:
        resp = getattr(exc, "response", None) or {}
        return resp.get("Error", {}).get("Code", ""), resp.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)

    def get(self, name: str) -> tuple[bytes, str] | None:
        try:
            r = self.client.get_object(Bucket=self.bucket, Key=self.base + name)
        except Exception as exc:  # noqa: BLE001 - botocore's ClientError
            code, status = self._code(exc)
            if code in ("NoSuchKey", "404") or status == 404:
                return None
            if code == "AccessDenied" or status == 403:
                raise Denied(name) from None
            raise
        return r["Body"].read(), r["ETag"]

    def put(self, name: str, data: bytes, *, if_none_match: bool = False, if_match: str | None = None) -> str:
        kw: dict[str, Any] = {"Bucket": self.bucket, "Key": self.base + name, "Body": data,
                              "ServerSideEncryption": "AES256", "ContentType": "application/octet-stream"}
        if if_none_match:
            kw["IfNoneMatch"] = "*"
        if if_match:
            kw["IfMatch"] = if_match
        try:
            return self.client.put_object(**kw)["ETag"]
        except Exception as exc:  # noqa: BLE001
            code, status = self._code(exc)
            if code in ("PreconditionFailed", "ConditionalRequestConflict") or status in (409, 412):
                raise Conflict(name) from None
            raise


def explain(exc: Exception) -> str:
    if isinstance(exc, HubError):
        return exc.message
    if isinstance(exc, SyncError):
        return str(exc)
    code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code", "")
    if isinstance(exc, Denied) or code == "AccessDenied":
        return ("S3 refused access. The backup user needs s3:GetObject on the sync folder too "
                "(README → Replica hubs).")
    if type(exc).__name__ in ("EndpointConnectionError", "ConnectTimeoutError", "ReadTimeoutError"):
        return "Can't reach S3 (is the internet down?)"
    return f"{type(exc).__name__}: {exc}"


# ---------- the other hubs ----------
class HttpPeer:
    """Calls to another hub, retried with backoff (all of them are safe to repeat)."""

    def __init__(self, address: str, token: str, client=None) -> None:
        import httpx

        self.address = address.rstrip("/")
        self.headers = {"X-Sync-Token": token}
        self.client = client or httpx.AsyncClient(timeout=TIMEOUT)

    async def _call(self, method: str, path: str, **kw):
        import httpx

        delay = 0.5
        for attempt in range(RETRIES):
            try:
                r = await self.client.request(method, self.address + path, headers=self.headers, **kw)
            except httpx.TransportError as exc:
                if attempt == RETRIES - 1:
                    raise SyncError(f"Can't reach {self.address}: {type(exc).__name__}") from None
            else:
                if r.status_code == 410:
                    raise Gone(r.json().get("detail", "Join again"))
                if r.status_code < 500:
                    if r.status_code >= 400:
                        detail = r.json().get("detail") if "json" in r.headers.get("content-type", "") else r.text[:200]
                        raise SyncError(f"{self.address} said {r.status_code}: {detail}")
                    return r
                if attempt == RETRIES - 1:
                    raise SyncError(f"{self.address} answered {r.status_code}")
            await asyncio.sleep(delay)
            delay *= 2

    async def log(self, after: int, me: dict) -> dict:
        r = await self._call("GET", "/api/sync/peer/log", params={"after": after, "hub": me["hub"],
                                                                 "name": me["name"], "address": me["address"] or ""})
        return r.json()

    async def snapshot(self) -> dict:
        r = await self._call("GET", "/api/sync/peer/snapshot", timeout=300)
        return json.loads(zlib.decompress(r.content)) if r.headers.get("content-type") == "application/x-sync-snapshot" else r.json()

    async def poke(self, hub: str) -> dict:
        return (await self._call("POST", "/api/sync/peer/poke", json={"hub": hub})).json()

    async def hello(self, me: dict) -> dict:
        return (await self._call("POST", "/api/sync/peer/hello", json=me)).json()

    async def bye(self, hub: str) -> None:
        await self._call("POST", "/api/sync/peer/bye", json={"hub": hub})

    async def photo(self, name: str) -> bytes | None:
        try:
            return (await self._call("GET", f"/api/sync/peer/photo/{name}")).content
        except SyncError:
            return None


# ---------- clock and values ----------
class Clock:
    """Hybrid logical clock: wall-clock milliseconds, a counter, and the hub id. Sorts as text."""

    def __init__(self, hub_id: str) -> None:
        self.hub_id, self.ms, self.n = hub_id, 0, 0

    def now(self) -> str:
        ms = int(time.time() * 1000)
        if ms > self.ms:
            self.ms, self.n = ms, 0
        else:
            self.n += 1
        return f"{self.ms:013d}.{self.n:05d}.{self.hub_id}"

    def observe(self, hlc: str) -> None:
        try:
            ms, n = int(hlc[:13]), int(hlc[14:19])
        except ValueError:
            return
        if (ms, n) > (self.ms, self.n):
            self.ms, self.n = ms, n


def canon(pk: Any) -> str:
    """One text form for a primary key, the same as SQLite's json_array() writes."""
    if isinstance(pk, str):
        pk = json.loads(pk)
    return json.dumps(pk, separators=(",", ":"), ensure_ascii=False)


def enc(v: Any) -> Any:
    return {"$b": base64.b64encode(bytes(v)).decode()} if isinstance(v, (bytes, memoryview)) else v


def dec(v: Any) -> Any:
    return base64.b64decode(v["$b"]) if isinstance(v, dict) and "$b" in v else v


def shared_value(key: str, value: Any) -> Any:
    fields = LOCAL_FIELDS.get(key)
    if fields and isinstance(value, dict):
        return {k: v for k, v in value.items() if k not in fields}
    return value


def merge_value(key: str, remote: Any, local: Any) -> Any:
    fields = LOCAL_FIELDS.get(key)
    if not fields or not isinstance(remote, dict):
        return remote
    out = {k: v for k, v in remote.items() if k not in fields}
    for field, make in fields.items():
        if isinstance(local, dict) and field in local:
            out[field] = local[field]
        elif make is not None:
            out[field] = make()
    return out


def lock_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9/_.-]", "_", name)


# ---------- the database side ----------
class SyncDB:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db
        self.lock = threading.RLock()
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS _sync_outbox (seq INTEGER PRIMARY KEY AUTOINCREMENT, tbl TEXT NOT NULL, pk TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS _sync_log (seq INTEGER PRIMARY KEY AUTOINCREMENT, tbl TEXT NOT NULL, pk TEXT NOT NULL,
                hlc TEXT NOT NULL, value TEXT, at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS _sync_rows (tbl TEXT NOT NULL, pk TEXT NOT NULL, hlc TEXT NOT NULL,
                PRIMARY KEY (tbl, pk)) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS _sync_kv (k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS _sync_flag (id INTEGER PRIMARY KEY CHECK (id = 1), applying INTEGER NOT NULL);
            INSERT OR IGNORE INTO _sync_flag (id, applying) VALUES (1, 0);
            """
        )
        db.commit()
        self._unique: dict[str, list[list[str]]] = {}

    def get(self, k: str, default: str | None = None) -> str | None:
        row = self.db.execute("SELECT v FROM _sync_kv WHERE k = ?", (k,)).fetchone()
        return row[0] if row else default

    def put(self, k: str, v: Any) -> None:
        self.db.execute("INSERT INTO _sync_kv (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                        (k, None if v is None else str(v)))

    def tables(self) -> dict[str, dict]:
        out = {}
        for t in SYNCED_TABLES:
            info = self.db.execute(f"PRAGMA table_info({t})").fetchall()
            if not info:
                continue
            pk = [r[1] for r in sorted((r for r in info if r[5]), key=lambda r: r[5])]
            if pk:
                out[t] = {"cols": [r[1] for r in info], "pk": pk}
        return out

    def unique_sets(self, table: str) -> list[list[str]]:
        if table not in self._unique:
            sets = []
            for idx in self.db.execute(f"PRAGMA index_list({table})").fetchall():
                if idx[2] and idx[3] != "pk":
                    sets.append([r[2] for r in self.db.execute(f"PRAGMA index_info('{idx[1]}')")])
            self._unique[table] = sets
        return self._unique[table]

    def install_triggers(self) -> None:
        with self.lock:
            for t, meta in self.tables().items():
                new = "json_array(" + ", ".join(f"NEW.{c}" for c in meta["pk"]) + ")"
                old = "json_array(" + ", ".join(f"OLD.{c}" for c in meta["pk"]) + ")"
                when = "WHEN (SELECT applying FROM _sync_flag WHERE id = 1) = 0"
                for name, body in (
                    ("ins", f"AFTER INSERT ON {t} {when} BEGIN INSERT INTO _sync_outbox (tbl, pk) VALUES ('{t}', {new}); END"),
                    ("upd", f"AFTER UPDATE ON {t} {when} BEGIN INSERT INTO _sync_outbox (tbl, pk) VALUES ('{t}', {old}); "
                            f"INSERT INTO _sync_outbox (tbl, pk) SELECT '{t}', {new} WHERE {new} != {old}; END"),
                    ("del", f"AFTER DELETE ON {t} {when} BEGIN INSERT INTO _sync_outbox (tbl, pk) VALUES ('{t}', {old}); END"),
                ):
                    self.db.execute(f"DROP TRIGGER IF EXISTS _sync_{t}_{name}")
                    self.db.execute(f"CREATE TRIGGER _sync_{t}_{name} {body}")
            self.db.commit()

    def reset(self) -> None:
        """Stop capturing and forget all sync state (the data itself stays)."""
        with self.lock:
            names = self.db.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE '\\_sync\\_%' ESCAPE '\\'")
            for (name,) in names.fetchall():
                self.db.execute(f"DROP TRIGGER IF EXISTS {name}")
            for t in ("_sync_outbox", "_sync_log", "_sync_rows", "_sync_kv"):
                self.db.execute(f"DELETE FROM {t}")
            self.db.commit()

    def note(self, tbl: str, pk: Any) -> None:
        with self.lock:
            self.db.execute("INSERT INTO _sync_outbox (tbl, pk) VALUES (?, ?)", (tbl, canon(pk)))
            self.db.commit()

    def row(self, table: str, pk_cols: list[str], pk: str) -> dict | None:
        where = " AND ".join(f"{c} = ?" for c in pk_cols)
        cur = self.db.execute(f"SELECT * FROM {table} WHERE {where}", json.loads(pk))
        r = cur.fetchone()
        if r is None:
            return None
        return {d[0]: enc(v) for d, v in zip(cur.description, tuple(r))}

    def hlc(self, tbl: str, pk: str) -> str:
        r = self.db.execute("SELECT hlc FROM _sync_rows WHERE tbl = ? AND pk = ?", (tbl, pk)).fetchone()
        return r[0] if r else ""

    def set_hlc(self, tbl: str, pk: str, hlc: str) -> None:
        self.db.execute("INSERT INTO _sync_rows (tbl, pk, hlc) VALUES (?, ?, ?) "
                        "ON CONFLICT(tbl, pk) DO UPDATE SET hlc = excluded.hlc", (tbl, pk, hlc))

    def apply_row(self, tables: dict, tbl: str, pk: str, value: dict | None, hlc: str) -> bool:
        meta = tables[tbl]
        keys = json.loads(pk)
        where = " AND ".join(f"{c} = ?" for c in meta["pk"])
        if value is None:
            self.db.execute(f"DELETE FROM {tbl} WHERE {where}", keys)
            return True
        vals = {c: dec(v) for c, v in value.items() if c in meta["cols"]}
        for cols in self.unique_sets(tbl):  # e.g. two hubs made a room with the same name: the newer one stays
            if not all(c in vals for c in cols):
                continue
            match = " AND ".join(f"{c} = ?" for c in cols)
            others = self.db.execute(f"SELECT {', '.join(meta['pk'])} FROM {tbl} WHERE {match} AND NOT ({where})",
                                     [vals[c] for c in cols] + keys).fetchall()
            if any(self.hlc(tbl, canon(list(o))) > hlc for o in others):
                return False
            for other in others:
                self.db.execute(f"DELETE FROM {tbl} WHERE {where}", list(other))
        names = list(vals)
        rest = [c for c in names if c not in meta["pk"]]
        update = f"DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in rest)}" if rest else "DO NOTHING"
        self.db.execute(f"INSERT INTO {tbl} ({', '.join(names)}) VALUES ({', '.join('?' * len(names))}) "
                        f"ON CONFLICT({', '.join(meta['pk'])}) {update}", [vals[c] for c in names])
        return True


# ---------- the coordinator ----------
class Solo:
    """What a hub that doesn't sync uses: it is always the leader and every job is its own."""

    enabled = False

    def leader(self) -> bool:
        return True

    async def claim(self, name: str) -> bool:
        return True


SOLO = Solo()


class Sync:
    def __init__(self, secrets: Secrets, db: sqlite3.Connection, folder: Path,
                 store_factory: Callable[[dict], Any] | None = None,
                 peer_factory: Callable[[str, str], Any] | None = None,
                 origins: Callable[[], list[str]] = lambda: []) -> None:
        self.secrets, self.folder, self.db = secrets, folder, db
        self.sdb = SyncDB(db)
        self._store_factory = store_factory
        self._store_cache: tuple[str, Any] | None = None
        self._peer_factory = peer_factory or (lambda address, token: HttpPeer(address, token))
        self._peers: dict[str, Any] = {}
        self.origins = origins
        self._pull_locks: dict[str, asyncio.Lock] = {}
        self._applying_secrets = False
        self._tasks: list[asyncio.Task] = []
        self._kick = asyncio.Event()
        self._takeover = False
        self._is_leader = bool(self.enabled and self.sdb.get("was_leader") == self.hub_id)  # keeps acting through an outage
        self.lease: dict | None = None
        self.lease_error: str | None = None
        self.claims: dict[str, bool] = {}
        self.peer_state: dict[str, dict] = {}
        self.error: str | None = None
        self.on_applied: list[Callable[[set[str]], None]] = []
        self.on_leader: list[Callable[[], Awaitable[None]]] = []
        self.clock = Clock(self.hub_id or "-")
        secrets.listeners.append(self._secret_changed)
        if self.enabled:
            self.sdb.install_triggers()

    # ----- config -----
    @property
    def config(self) -> dict:
        return self.secrets.get("sync") or {}

    @property
    def enabled(self) -> bool:
        return bool(self.config.get("key"))

    @property
    def hub_id(self) -> str:
        return self.config.get("hub_id", "")

    @property
    def name(self) -> str:
        return self.config.get("name") or socket.gethostname().split(".")[0]

    @property
    def address(self) -> str | None:
        return self.config.get("address")

    @property
    def key(self) -> bytes:
        return base64.b64decode(self.config["key"])

    def peer_ok(self, token: str | None) -> bool:
        return bool(self.enabled and token and hmac.compare_digest(token, peer_token(self.key)))

    def me(self) -> dict:
        return {"hub": self.hub_id, "name": self.name, "address": self.address}

    def _save(self, **changes) -> None:
        self._applying_secrets = True
        try:
            self.secrets.set("sync", {**self.config, **changes})
        finally:
            self._applying_secrets = False

    def peers(self) -> dict[str, dict]:
        return dict(self.config.get("peers") or {})

    def _peer(self, hub: str):
        info = self.peers().get(hub)
        if not info:
            raise SyncError(f"Unknown hub {hub}")
        cached = self._peers.get(hub)
        if cached is None or cached[0] != info["address"]:
            cached = (info["address"], self._peer_factory(info["address"], peer_token(self.key)))
            self._peers[hub] = cached
        return cached[1]

    def _remember_peer(self, hub: str, name: str, address: str) -> None:
        if not hub or hub == self.hub_id or not address:
            return
        peers = self.peers()
        if peers.get(hub) != {"name": name, "address": address}:
            peers[hub] = {"name": name, "address": address}
            self._save(peers=peers)

    def store(self):
        s3 = self.secrets.get("s3_backup") or {}
        if not s3.get("bucket"):
            raise SyncError("Set up the S3 bucket (Settings → Backup): it decides which hub runs the automations.")
        sig = json.dumps(s3, sort_keys=True)
        if self._store_cache is None or self._store_cache[0] != sig:
            if self._store_factory:
                client = self._store_factory(s3)
            else:
                from .backup import make_client
                client = make_client(s3)
            self._store_cache = (sig, S3Store(client, s3["bucket"], s3.get("prefix", "")))
        return self._store_cache[1]

    async def _get_json(self, store, name: str, denied_is_missing: bool = False) -> tuple[dict, str] | None:
        try:
            got = await asyncio.to_thread(store.get, name)
        except Denied:
            if denied_is_missing:
                return None
            raise
        if got is None:
            return None
        return json.loads(unseal(self.key, name, got[0])), got[1]

    async def _put_json(self, store, name: str, data: Any, **kw) -> str:
        blob = seal(self.key, name, json.dumps(data, separators=(",", ":")).encode())
        return await asyncio.to_thread(store.put, name, blob, **kw)

    # ----- what the rest of the hub asks -----
    def leader(self) -> bool:
        return not self.enabled or self._is_leader

    async def claim(self, name: str) -> bool:
        """Take the one-time lock for one run of a job. True: this hub runs it."""
        if not self.enabled:
            return True
        name = lock_name(name)
        if name in self.claims:
            return self.claims[name]
        if not self.leader():
            return False
        try:
            await self._put_json(self.store(), f"locks/{name}", {"hub": self.hub_id, "at": time.time()}, if_none_match=True)
            ok = True
        except Conflict:
            ok = False
            log.info("Sync: %s already ran on another hub", name)
        except Exception as exc:  # noqa: BLE001 - S3 unreachable: the leader carries on
            log.warning("Sync: couldn't take the lock for %s (%s); running it as the leader", name, explain(exc))
            ok = True
        self.claims[name] = ok
        if len(self.claims) > 5000:
            for k in list(self.claims)[:1000]:
                del self.claims[k]
        return ok

    def note_change(self) -> None:
        if self.enabled:
            self._kick.set()

    def _secret_changed(self, key: str) -> None:
        if self._applying_secrets or key in LOCAL_KEYS or not self.enabled:
            return
        self.sdb.note(SECRETS, [key])
        self._kick.set()

    # ----- the log -----
    def seal_outbox(self) -> int:
        """Stamp the noted changes and move them, with the rows' current values, into the log."""
        with self.sdb.lock:
            rows = self.db.execute("SELECT seq, tbl, pk FROM _sync_outbox ORDER BY seq").fetchall()
            if not rows:
                return 0
            tables = self.sdb.tables()
            now, seen, n = time.time(), set(), 0
            for _seq, tbl, pk in reversed(rows):  # the latest note of each row is enough
                pk = canon(pk)
                if (tbl, pk) in seen:
                    continue
                seen.add((tbl, pk))
                if tbl == SECRETS:
                    name = json.loads(pk)[0]
                    value = shared_value(name, self.secrets.get(name))
                elif tbl in tables:
                    value = self.sdb.row(tbl, tables[tbl]["pk"], pk)
                else:
                    continue
                hlc = self.clock.now()
                self.db.execute("DELETE FROM _sync_log WHERE tbl = ? AND pk = ? AND seq > ?",
                                (tbl, pk, int(self.sdb.get("pulled_by_all") or 0)))
                self.db.execute("INSERT INTO _sync_log (tbl, pk, hlc, value, at) VALUES (?, ?, ?, ?, ?)",
                                (tbl, pk, hlc, json.dumps(value, separators=(",", ":")), now))
                self.sdb.set_hlc(tbl, pk, hlc)
                n += 1
            self.db.execute("DELETE FROM _sync_outbox WHERE seq <= ?", (rows[-1][0],))
            self.db.commit()
            return n

    def serve_log(self, after: int, hub: str, name: str = "", address: str = "") -> dict:
        """Answer another hub's pull, and note how far it has got."""
        self.seal_outbox()
        self._remember_peer(hub, name, address)
        with self.sdb.lock:
            if after < int(self.sdb.get("pruned_through") or 0):
                raise Gone("This hub no longer has all the changes you missed. Leave sync and join again.")
            if hub:
                self.sdb.put(f"pulled:{hub}", after)
                self.sdb.put(f"seen:{hub}", time.time())
                self.db.commit()
            rows = self.db.execute("SELECT seq, tbl, pk, hlc, value FROM _sync_log WHERE seq > ? ORDER BY seq LIMIT ?",
                                   (after, PAGE + 1)).fetchall()
        entries = [[s, t, p, h, json.loads(v)] for s, t, p, h, v in rows[:PAGE]]
        return {**self.me(), "leader": self._is_leader, "entries": entries, "more": len(rows) > PAGE}

    def prune(self) -> None:
        """Drop log entries every hub has pulled, and anything older than 30 days."""
        with self.sdb.lock:
            now = time.time()
            active = [h for h in self.peers() if now - float(self.sdb.get(f"seen:{h}") or now) < STALE_DAYS * 86400]
            floor = min((int(self.sdb.get(f"pulled:{h}") or 0) for h in active), default=None)
            if floor is None:  # no other hub (yet): keep the last 10 minutes for one that is joining right now
                recent = self.db.execute("SELECT MAX(seq) FROM _sync_log WHERE at < ?", (now - 600,)).fetchone()[0]
                floor = (recent or 0) if not self.peers() else 0
            self.sdb.put("pulled_by_all", floor)
            old = self.db.execute("SELECT MAX(seq) FROM _sync_log WHERE at < ?", (now - KEEP_DAYS * 86400,)).fetchone()[0] or 0
            cut = max(floor, old)
            if cut > int(self.sdb.get("pruned_through") or 0):
                self.db.execute("DELETE FROM _sync_log WHERE seq <= ?", (cut,))
                self.sdb.put("pruned_through", cut)
            self.db.commit()

    # ----- applying other hubs' changes -----
    def apply(self, entries: list[list]) -> set[str]:
        """Apply other hubs' changes (each [seq, tbl, pk, hlc, value]). Returns the tables that changed."""
        touched: set[str] = set()
        secret_updates: list[tuple[str, Any]] = []
        self.seal_outbox()  # our own changes get their stamps first, so the comparison below is fair
        with self.sdb.lock:
            tables = self.sdb.tables()
            try:
                self.db.execute("UPDATE _sync_flag SET applying = 1 WHERE id = 1")
                self.db.execute("PRAGMA defer_foreign_keys = ON")
                for _seq, tbl, pk, hlc, value in entries:
                    self.clock.observe(hlc)
                    pk = canon(pk)
                    if self.sdb.hlc(tbl, pk) >= hlc:
                        continue  # already have it, or something newer (every hub decides the same way)
                    if tbl == SECRETS:
                        secret_updates.append((json.loads(pk)[0], value))
                        self.sdb.set_hlc(tbl, pk, hlc)
                        continue
                    if tbl not in tables:
                        continue
                    self.db.execute("SAVEPOINT sync_row")
                    try:
                        if self.sdb.apply_row(tables, tbl, pk, value, hlc):
                            self.sdb.set_hlc(tbl, pk, hlc)
                            touched.add(tbl)
                        self.db.execute("RELEASE sync_row")
                    except sqlite3.Error as exc:
                        self.db.execute("ROLLBACK TO sync_row")
                        self.db.execute("RELEASE sync_row")
                        log.warning("Sync: skipped a %s row: %s", tbl, exc)
                # A child whose parent is gone (a room deleted on the other hub): drop it, as ON DELETE CASCADE would.
                for table, rowid, _parent, _fk in self.db.execute("PRAGMA foreign_key_check").fetchall():
                    if table in tables:
                        self.db.execute(f"DELETE FROM {table} WHERE rowid = ?", (rowid,))
                        touched.add(table)
                self.db.execute("UPDATE _sync_flag SET applying = 0 WHERE id = 1")
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
        for key, value in secret_updates:
            if self._apply_secret(key, value):
                touched.add(f"{SECRETS}:{key}")
        return touched

    def _apply_secret(self, key: str, remote: Any) -> bool:
        if key in LOCAL_KEYS:
            return False
        local = self.secrets.get(key)
        merged = merge_value(key, remote, local)
        if merged == local:
            return False
        self._applying_secrets = True
        try:
            self.secrets.set(key, merged)
        finally:
            self._applying_secrets = False
        return True

    def _notify(self, touched: set[str]) -> None:
        for cb in self.on_applied:
            try:
                cb(touched)
            except Exception as exc:  # noqa: BLE001
                log.warning("Sync: after applying: %s", exc)

    async def pull_from(self, hub: str) -> int:
        """Fetch and apply everything new from one hub. One pull per hub at a time."""
        lock = self._pull_locks.setdefault(hub, asyncio.Lock())
        async with lock:
            peer = self._peer(hub)
            applied, touched = 0, set()
            state = self.peer_state.setdefault(hub, {})
            try:
                while True:
                    after = int(self.sdb.get(f"applied:{hub}") or 0)
                    page = await peer.log(after, self.me())
                    if page["entries"]:
                        touched |= self.apply(page["entries"])
                        with self.sdb.lock:
                            self.sdb.put(f"applied:{hub}", page["entries"][-1][0])
                            self.db.commit()
                        applied += len(page["entries"])
                    self._remember_peer(hub, page.get("name", ""), page.get("address") or self.peers()[hub]["address"])
                    state.update(ok=time.time(), error=None, leader=page.get("leader"))
                    if not page.get("more"):
                        break
            except Exception as exc:
                state.update(error=explain(exc), failed=time.time())
                raise
            finally:
                if touched:
                    self._notify(touched)
            return applied

    async def replicate(self, timeout: float = 4) -> None:
        """Make the other hubs take our latest changes now (used after a sign-in, before answering)."""
        if not self.enabled or not self.peers():
            return
        self.seal_outbox()

        async def one(hub):
            state = self.peer_state.setdefault(hub, {})
            if state.get("failed", 0) > state.get("ok", 0) and time.time() - state["failed"] < 60:
                return  # it was unreachable a moment ago: don't hold up the sign-in; the regular pass catches up
            try:
                await asyncio.wait_for(self._peer(hub).poke(self.hub_id), timeout)
                state["ok"] = time.time()
            except Exception as exc:  # noqa: BLE001
                state.update(failed=time.time(), error=explain(exc) if not isinstance(exc, asyncio.TimeoutError) else "No answer")
                log.info("Sync: %s didn't take the change at once: %s", self.peers().get(hub, {}).get("name"), state["error"])

        await asyncio.gather(*(one(h) for h in self.peers()))

    async def on_poke(self, hub: str) -> dict:
        if hub not in self.peers():
            return {"applied": 0}
        return {"applied": await self.pull_from(hub)}

    # ----- photos -----
    def photo_path(self, name: str) -> Path | None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.jpe?g", name):
            return None
        path = self.folder / "photos" / name
        return path if path.exists() else None

    async def fetch_photos(self) -> int:
        if "zone_photos" not in self.sdb.tables() or not self.peers():
            return 0
        folder = self.folder / "photos"
        missing = [Path(f).name for (f,) in self.db.execute("SELECT file FROM zone_photos")
                   if f and not (folder / Path(f).name).exists()][:PHOTOS_PER_PASS]
        got = 0
        for name in missing:
            for hub in self.peers():
                try:
                    data = await self._peer(hub).photo(name)
                except Exception:  # noqa: BLE001
                    data = None
                if data:
                    folder.mkdir(mode=0o700, exist_ok=True)
                    tmp = folder / (name + ".part")
                    tmp.write_bytes(data)
                    os.chmod(tmp, 0o600)
                    os.replace(tmp, folder / name)
                    got += 1
                    break
        return got

    # ----- snapshots (joining) -----
    def build_snapshot(self) -> dict:
        self.seal_outbox()
        with self.sdb.lock:
            tables = {}
            for t in self.sdb.tables():
                cur = self.db.execute(f"SELECT * FROM {t}")
                tables[t] = {"cols": [d[0] for d in cur.description],
                             "rows": [[enc(v) for v in tuple(r)] for r in cur.fetchall()]}
            hlcs = [list(r) for r in self.db.execute("SELECT tbl, pk, hlc FROM _sync_rows")]
            pointers = {k[len("applied:"):]: int(v) for k, v in self.db.execute("SELECT k, v FROM _sync_kv WHERE k LIKE 'applied:%'")}
            pointers[self.hub_id] = self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM _sync_log").fetchone()[0] or \
                int(self.sdb.get("pruned_through") or 0)
        key_file = self.folder / "backup.key"
        return {
            "v": 1, **self.me(), "created": time.time(), "tables": tables, "hlcs": hlcs, "pointers": pointers,
            "peers": {**self.peers(), self.hub_id: {"name": self.name, "address": self.address}},
            "secrets": {k: shared_value(k, self.secrets.get(k)) for k in self.secrets.keys() if k not in LOCAL_KEYS},
            "backup_key": base64.b64encode(key_file.read_bytes()).decode() if key_file.exists() else None,
        }

    def load_snapshot(self, snap: dict) -> None:
        tables = self.sdb.tables()
        with self.sdb.lock:
            self.db.commit()
            self.db.execute("PRAGMA foreign_keys = OFF")
            try:
                self.db.execute("UPDATE _sync_flag SET applying = 1 WHERE id = 1")
                for t in tables:
                    self.db.execute(f"DELETE FROM {t}")
                for t, data in snap["tables"].items():
                    if t not in tables:
                        continue
                    keep = [i for i, c in enumerate(data["cols"]) if c in tables[t]["cols"]]
                    cols = [data["cols"][i] for i in keep]
                    self.db.executemany(f"INSERT OR REPLACE INTO {t} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                                        [[dec(r[i]) for i in keep] for r in data["rows"]])
                for t in ("_sync_rows", "_sync_outbox", "_sync_log"):
                    self.db.execute(f"DELETE FROM {t}")
                self.db.executemany("INSERT OR REPLACE INTO _sync_rows (tbl, pk, hlc) VALUES (?, ?, ?)",
                                    [(t, canon(p), h) for t, p, h in snap["hlcs"]])
                for _t, _p, h in snap["hlcs"]:
                    self.clock.observe(h)
                self.db.execute("DELETE FROM _sync_kv WHERE k LIKE 'applied:%'")
                for hub, seq in snap["pointers"].items():
                    if hub != self.hub_id:
                        self.sdb.put(f"applied:{hub}", seq)
                self.db.execute("UPDATE _sync_flag SET applying = 0 WHERE id = 1")
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
            finally:
                self.db.execute("PRAGMA foreign_keys = ON")
        changed = {f"{SECRETS}:{k}" for k, v in snap["secrets"].items() if self._apply_secret(k, v)}
        for key in self.secrets.keys():  # settings only this hub had: share them
            if key not in snap["secrets"] and key not in LOCAL_KEYS:
                self.sdb.note(SECRETS, [key])
        key_file = self.folder / "backup.key"
        if snap.get("backup_key") and not key_file.exists():  # backups from either hub open with one recovery key
            fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(base64.b64decode(snap["backup_key"]))
        self._notify(set(tables) | changed)

    # ----- leader lease -----
    async def lease_tick(self) -> None:
        if not self.enabled:
            return
        was = self._is_leader
        try:
            store = self.store()
            got = await self._get_json(store, "leader.json", denied_is_missing=True)
            now = time.time()
            body = {"hub": self.hub_id, "name": self.name, "address": self.address, "until": now + LEASE_SECONDS}
            if got is None:
                body["term"] = 1
                try:
                    await self._put_json(store, "leader.json", body, if_none_match=True)
                    self._is_leader, self.lease = True, body
                except Conflict:  # it exists after all: either someone just made it, or S3 won't let us read it
                    if await self._get_json(store, "leader.json", denied_is_missing=True) is None:
                        raise SyncError("S3 won't let this hub read the leader lease. Give the AWS user s3:GetObject "
                                        "on the sync folder (README → Replica hubs).") from None
                    self._is_leader = False
            else:
                lease, etag = got
                mine = lease.get("hub") == self.hub_id
                if mine or self._takeover or now > lease.get("until", 0) + SKEW_SECONDS:
                    body["term"] = lease.get("term", 0) + (0 if mine else 1)
                    try:
                        await self._put_json(store, "leader.json", body, if_match=etag)
                        self._is_leader, self.lease = True, body
                    except Conflict:
                        self._is_leader = False
                else:
                    self._is_leader, self.lease = False, lease
            self._takeover = False
            self.lease_error = None
        except Exception as exc:  # noqa: BLE001 - can't reach S3: keep the current role
            self.lease_error = explain(exc)
            log.warning("Sync: leader lease: %s", self.lease_error)
            return
        if self._is_leader != was:
            log.warning("Sync: this hub is now the %s", "leader" if self._is_leader else "follower")
            with self.sdb.lock:
                self.sdb.put("was_leader", self.hub_id if self._is_leader else "")
                self.db.commit()
            if self._is_leader:
                for cb in self.on_leader:
                    try:
                        await cb()
                    except Exception as exc:  # noqa: BLE001
                        log.warning("Sync: catching up as the new leader: %s", exc)

    async def take_over(self) -> None:
        self._takeover = True
        await self.lease_tick()
        if not self._is_leader:
            raise HubError(502, self.lease_error or "Another hub took the lead at the same moment. Try again.")

    async def release(self) -> None:
        """Give up the lease, so another hub takes over at its next renewal."""
        if not self._is_leader:
            return
        try:
            store = self.store()
            got = await self._get_json(store, "leader.json")
            if got and got[0].get("hub") == self.hub_id:
                await self._put_json(store, "leader.json", {**got[0], "until": 0}, if_match=got[1])
        except Exception as exc:  # noqa: BLE001
            log.warning("Sync: releasing the lease: %s", explain(exc))
        self._is_leader = False

    # ----- one pass -----
    async def cycle(self) -> dict:
        if not self.enabled:
            return {}
        report: dict = {"received": 0}
        errors = []
        report["sealed"] = self.seal_outbox()
        for hub in list(self.peers()):
            try:
                report["received"] += await self.pull_from(hub)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{self.peers().get(hub, {}).get('name', hub)}: {explain(exc)}")
        try:
            report["photos"] = await self.fetch_photos()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"photos: {explain(exc)}")
        self.prune()
        self.error = "; ".join(errors) or None
        if self.error:
            report["error"] = self.error
            log.warning("Sync: %s", self.error)
        return report

    async def _poke_all(self) -> None:
        for hub in list(self.peers()):
            try:
                await self._peer(hub).poke(self.hub_id)
            except Exception as exc:  # noqa: BLE001 - it pulls on its own every 30 s anyway
                log.info("Sync: poke %s: %s", hub, explain(exc))

    # ----- starting, joining and leaving -----
    def _new_config(self, key: bytes, name: str | None, address: str | None) -> dict:
        return {"hub_id": uuid.uuid4().hex[:12], "key": base64.b64encode(key).decode(), "peers": {},
                "name": (name or socket.gethostname().split(".")[0]).strip()[:40], "address": address,
                "since": time.time()}

    async def _my_address(self, given: str | None) -> str:
        if given:
            return clean_address(given)
        found = await device_address()
        if found:
            return found
        origins = [o for o in self.origins() if ".ts.net" in o]
        if origins:
            return origins[0]
        raise HubError(400, "Couldn't find this Mac's Tailscale address. Enter it (https://<mac>.<tailnet>.ts.net).")

    async def start_new(self, name: str | None = None, address: str | None = None, force: bool = False) -> dict:
        """Start syncing with this hub's data as the baseline. The others join it."""
        if self.enabled:
            raise HubError(409, "This hub already syncs.")
        store = self.store()
        try:
            lease = await asyncio.to_thread(store.get, "leader.json")
        except Denied:
            lease = None  # the lease attempt below says whether reading is really refused
        if lease is not None and not force:
            raise HubError(409, "Hubs already sync through this bucket folder. Join one of them with its sync key, "
                                "or, if those hubs are gone, start anyway.")
        self.secrets.set("sync", self._new_config(AESGCM.generate_key(256), name, await self._my_address(address)))
        self.clock = Clock(self.hub_id)
        self.sdb.reset()
        self.sdb.install_triggers()
        if lease is not None:  # take over the folder from hubs that are gone
            body = {"hub": self.hub_id, "name": self.name, "address": self.address, "until": time.time() + LEASE_SECONDS, "term": 1}
            try:
                await self._put_json(store, "leader.json", body)
            except Exception as exc:  # noqa: BLE001
                self.lease_error = explain(exc)
        await self.lease_tick()
        if self.lease_error:
            self._leave_locally()
            raise HubError(502, f"Couldn't start sync: {self.lease_error}")
        self._start_tasks()
        return {"key": self.config["key"], "address": self.address}

    async def join(self, peer_address: str, key_text: str, name: str | None = None, address: str | None = None) -> dict:
        """Replace this hub's shared data with the other hub's, then keep in step with it."""
        if self.enabled:
            raise HubError(409, "This hub already syncs.")
        key = parse_key(key_text)
        peer_address = clean_address(peer_address)
        mine = await self._my_address(address)
        if mine == peer_address:
            raise HubError(400, "That is this hub's own address. Enter the other hub's.")
        peer = self._peer_factory(peer_address, peer_token(key))
        try:
            snap = await peer.snapshot()
        except SyncError as exc:
            raise HubError(502, f"Couldn't get the data from {peer_address}: {exc}") from None
        self.secrets.set("sync", self._new_config(key, name, mine))
        self.clock = Clock(self.hub_id)
        self.sdb.reset()
        self.sdb.install_triggers()
        try:
            self.load_snapshot(snap)
        except Exception as exc:
            self._leave_locally()
            raise HubError(500, f"Couldn't load the other hub's data: {exc}") from exc
        peers = {h: p for h, p in snap["peers"].items() if h != self.hub_id and p.get("address")}
        self._save(peers=peers)
        for hub in peers:
            try:
                await self._peer(hub).hello(self.me())
            except Exception as exc:  # noqa: BLE001
                log.warning("Sync: couldn't introduce this hub to %s: %s", peers[hub]["name"], explain(exc))
        await self.lease_tick()
        self._start_tasks()
        report = await self.cycle()
        return {"from": snap.get("name"), "rows": sum(len(t["rows"]) for t in snap["tables"].values()), **report}

    def on_hello(self, info: dict) -> dict:
        self._remember_peer(info.get("hub", ""), info.get("name", ""), info.get("address", ""))
        return {**self.me(), "peers": self.peers()}

    def on_bye(self, hub: str) -> None:
        peers = self.peers()
        if peers.pop(hub, None) is not None:
            self._save(peers=peers)
            with self.sdb.lock:
                self.db.execute("DELETE FROM _sync_kv WHERE k IN (?, ?, ?)", (f"pulled:{hub}", f"seen:{hub}", f"applied:{hub}"))
                self.db.commit()

    async def leave(self) -> None:
        self.seal_outbox()
        await self._poke_all()   # hand over the last changes
        await self.release()
        for hub in list(self.peers()):
            try:
                await self._peer(hub).bye(self.hub_id)
            except Exception as exc:  # noqa: BLE001
                log.info("Sync: bye %s: %s", hub, explain(exc))
        self._leave_locally()

    def _leave_locally(self) -> None:
        self._stop_tasks()
        self.sdb.reset()
        self._applying_secrets = True
        try:
            self.secrets.set("sync", None)
        finally:
            self._applying_secrets = False
        self._is_leader = False
        self._peers, self.peer_state, self.lease, self.error = {}, {}, None, None

    def sync_key(self) -> str:
        if not self.enabled:
            raise HubError(409, "Sync isn't on.")
        return self.config["key"]

    # ----- background -----
    async def start(self) -> None:
        """Before the automations start: learn this hub's role first."""
        if not self.enabled:
            return
        self.clock = Clock(self.hub_id)
        for (h,) in self.db.execute("SELECT MAX(hlc) FROM _sync_rows"):
            if h:
                self.clock.observe(h)
        try:
            await asyncio.wait_for(self.lease_tick(), 10)
        except asyncio.TimeoutError:
            log.warning("Sync: S3 didn't answer within 10 s; starting as the %s", "leader" if self._is_leader else "follower")
        self._start_tasks()

    def _start_tasks(self) -> None:
        if not self._tasks:
            self._tasks = [asyncio.create_task(self._lease_loop()), asyncio.create_task(self._cycle_loop())]

    def _stop_tasks(self) -> None:
        for t in self._tasks:
            t.cancel()
        self._tasks = []

    async def _lease_loop(self) -> None:
        while True:
            await asyncio.sleep(RENEW_SECONDS)
            try:
                await self.lease_tick()
            except Exception as exc:  # noqa: BLE001
                log.warning("Sync: lease loop: %s", exc)

    async def _cycle_loop(self) -> None:
        last_full = 0.0
        while True:
            try:
                if time.monotonic() - last_full >= CYCLE_SECONDS:
                    await self.cycle()
                    last_full = time.monotonic()
                elif self.seal_outbox():
                    await self._poke_all()   # changes made here: the others pull them now
            except Exception as exc:  # noqa: BLE001
                log.warning("Sync: %s", exc)
            self._kick.clear()
            try:
                await asyncio.wait_for(self._kick.wait(), max(1.0, CYCLE_SECONDS - (time.monotonic() - last_full)))
                await asyncio.sleep(1)  # a burst of changes goes in one pull
            except asyncio.TimeoutError:
                pass

    async def close(self) -> None:
        self._stop_tasks()

    # ----- status -----
    def status(self) -> dict:
        s3 = self.secrets.get("s3_backup") or {}
        out: dict = {"enabled": self.enabled, "s3_ready": bool(s3.get("bucket"))}
        if not self.enabled:
            return out
        now = time.time()
        lease = self.lease or {}
        with self.sdb.lock:
            unpulled = self.db.execute("SELECT COUNT(*) FROM _sync_log WHERE seq > ?",
                                       (int(self.sdb.get("pulled_by_all") or 0),)).fetchone()[0]
        out.update({
            **self.me(), "role": "leader" if self._is_leader else "follower",
            "leader": {"name": lease.get("name"), "hub": lease.get("hub"), "address": lease.get("address"),
                       "expires_in": round(lease.get("until", 0) - now)} if lease else None,
            "lease_error": self.lease_error,
            "peers": [{"hub": h, "name": p.get("name"), "address": p.get("address"),
                       "leader": (self.peer_state.get(h) or {}).get("leader"),
                       "last_ok": (self.peer_state.get(h) or {}).get("ok"),
                       "error": (self.peer_state.get(h) or {}).get("error")} for h, p in sorted(self.peers().items())],
            "error": self.error, "waiting": unpulled,
            "folder": f"s3://{s3.get('bucket')}/{((s3.get('prefix') or '').strip('/') + '/sync/').lstrip('/')}" if s3.get("bucket") else None,
        })
        return out
