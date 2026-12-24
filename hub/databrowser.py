"""Admin → Data: what the hub has stored (and so what every backup contains), as tables, plus a check that a backup
made right now holds all of it and opens with this Mac's key.

The hub's S3 key can only add backups (s3:PutObject), so it can't read one back; the check builds tonight's backup
exactly as it would be uploaded, encrypts it, decrypts it again and compares every table with the live database.
Sign-in tables and anything that looks like a token or key are masked; secrets.json is never shown.
"""

from __future__ import annotations

import io
import re
import sqlite3
import tarfile
import tempfile
from pathlib import Path
from typing import Any

from .models import HubError

HIDDEN_TABLES = {"sessions", "passkeys", "app_tokens"}          # counted, never shown
SECRET_COLUMN = re.compile(r"token|hash|credential|secret|password|public_key|private|challenge|key$", re.I)
TIME_COLUMNS = ("start", "started", "day", "hour", "slot", "taken", "created", "at", "t", "period_end", "when_at", "ts")
MAX_LIMIT = 500


def _tables(db: sqlite3.Connection) -> list[str]:
    return sorted(r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"))


def _columns(db: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in db.execute(f'PRAGMA table_info("{table}")')]


def _time_column(cols: list[str]) -> str | None:
    return next((c for c in TIME_COLUMNS if c in cols), None)


def tables(db: sqlite3.Connection, groups: dict[str, list[str]]) -> list[dict]:
    group_of = {t: g for g, ts in groups.items() for t in ts}
    out = []
    for t in _tables(db):
        cols = _columns(db, t)
        rows = db.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        tc = _time_column(cols)
        first = last = None
        if tc and rows:
            first, last = db.execute(f'SELECT min("{tc}"), max("{tc}") FROM "{t}"').fetchone()
        out.append({"table": t, "group": group_of.get(t, "Other"), "rows": rows, "columns": len(cols),
                    "from": first, "to": last, "hidden": t in HIDDEN_TABLES})
    out.sort(key=lambda r: (list(groups).index(r["group"]) if r["group"] in groups else 99, r["table"]))
    return out


FILTER = re.compile(r"^\s*(>=|<=|!=|>|<|=)?\s*(.*?)\s*$", re.S)
AGGS = {"count", "sum", "avg", "min", "max"}
MAX_EXPORT = 200_000


def _num(text: str):
    try:
        return float(text) if "." in text or "e" in text.lower() else int(text)
    except ValueError:
        return None


def _where(cols: list[str], filters: dict[str, str] | None, q: str | None) -> tuple[str, list]:
    """Per-column filters, typed like a spreadsheet: `abc` contains, `=abc` equals, `!=abc`, `>5`, `>=5`, `<5`, `<=5`,
    `empty`, `!empty`. Numbers compare as numbers. Plus `q`, contains in any (non-secret) column."""
    clauses, params = [], []
    for col, raw in (filters or {}).items():
        if col not in cols:
            raise HubError(400, f"Unknown column {col}")
        if SECRET_COLUMN.search(col):
            raise HubError(400, f"{col} is masked and can't be filtered.")
        raw = str(raw)
        if not raw.strip():
            continue
        if raw.strip().lower() in ("empty", "!empty"):
            neg = raw.strip().startswith("!")
            clauses.append(f'("{col}" IS {"NOT " if neg else ""}NULL {"AND" if neg else "OR"} "{col}" {"!=" if neg else "="} \'\')')
            continue
        op, value = FILTER.match(raw).groups()
        n = _num(value)
        if op in (">", "<", ">=", "<="):
            clauses.append(f'"{col}" {op} ?')
            params.append(n if n is not None else value)
        elif op in ("=", "!="):
            match = f'("{col}" = ? OR CAST("{col}" AS TEXT) = ?)'
            clauses.append(match if op == "=" else f'(NOT {match} OR "{col}" IS NULL)')
            params += [n if n is not None else value, value]
        else:
            clauses.append(f'CAST("{col}" AS TEXT) LIKE ?')
            params.append(f"%{value}%")
    if q:
        searchable = [c for c in cols if not SECRET_COLUMN.search(c)]
        clauses.append("(" + " OR ".join(f'CAST("{c}" AS TEXT) LIKE ?' for c in searchable) + ")")
        params += [f"%{q}%"] * len(searchable)
    return ("WHERE " + " AND ".join(clauses)) if clauses else "", params


def query(db: sqlite3.Connection, table: str, offset: int = 0, limit: int = 100, q: str | None = None,
          sort: str | None = None, direction: str = "desc", filters: dict[str, str] | None = None,
          group: str | None = None, aggs: dict[str, str] | None = None, export: bool = False) -> dict:
    """One page of a table, sorted and filtered on the hub; or, with `group`, one row per value of that column with a
    count and the chosen sum/avg/min/max of other columns."""
    if table not in _tables(db):
        raise HubError(404, "Unknown table")
    if table in HIDDEN_TABLES:
        raise HubError(403, "Sign-in data is counted but not shown.")
    cols = _columns(db, table)
    limit = MAX_EXPORT if export else max(1, min(limit, MAX_LIMIT))
    direction = "ASC" if str(direction).lower() == "asc" else "DESC"
    where, params = _where(cols, filters, q)
    masked = {c for c in cols if SECRET_COLUMN.search(c)}
    if group:
        if group not in cols or group in masked:
            raise HubError(400, f"Can't group by {group}")
        select, out_cols = [f'"{group}"', "COUNT(*)"], [group, "count"]
        for col, fn in (aggs or {}).items():
            if col not in cols or col in masked or fn not in AGGS - {"count"}:
                raise HubError(400, f"Can't {fn} {col}")
            select.append(f'ROUND({fn.upper()}("{col}"), 3)')
            out_cols.append(f"{fn}({col})")
        sort_expr = None
        if sort in out_cols:
            sort_expr = str(out_cols.index(sort) + 1)
        base = f'SELECT {", ".join(select)} FROM "{table}" {where} GROUP BY "{group}"'
        total = db.execute(f"SELECT COUNT(*) FROM ({base})", params).fetchone()[0]
        data = db.execute(f"{base} ORDER BY {sort_expr or '2'} {direction} LIMIT ? OFFSET ?", [*params, limit, offset]).fetchall()
        return {"table": table, "columns": out_cols, "rows": [list(r) for r in data], "total": total, "offset": offset,
                "limit": limit, "grouped_by": group, "masked": [], "all_columns": cols}
    if sort and (sort not in cols or sort in masked):
        raise HubError(400, f"Can't sort by {sort}")
    tc = _time_column(cols)
    order = f'ORDER BY "{sort}" {direction}' if sort else (f'ORDER BY "{tc}" DESC' if tc else "ORDER BY rowid DESC")
    total = db.execute(f'SELECT COUNT(*) FROM "{table}" {where}', params).fetchone()[0]
    data = db.execute(f'SELECT * FROM "{table}" {where} {order} LIMIT ? OFFSET ?', [*params, limit, offset]).fetchall()
    idx = {i for i, c in enumerate(cols) if c in masked}
    out = [[("•••" if i in idx and v is not None else v) for i, v in enumerate(tuple(r))] for r in data]
    numeric = [c for i, c in enumerate(cols) if c not in masked and data and all(isinstance(r[i], (int, float)) or r[i] is None for r in data)]
    return {"table": table, "columns": cols, "rows": out, "total": total, "offset": offset, "limit": limit,
            "masked": sorted(masked), "numeric": numeric, "all_columns": cols, "grouped_by": None,
            "sorted_by": sort or tc, "direction": direction if sort else "DESC"}


def rows(db: sqlite3.Connection, table: str, offset: int = 0, limit: int = 100, q: str | None = None) -> dict:
    return query(db, table, offset, limit, q)


def to_csv(result: dict) -> str:
    import csv
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(result["columns"])
    w.writerows(result["rows"])
    return buf.getvalue()


def verify_backup(folder: Path, live: sqlite3.Connection, include_photos: bool = True) -> dict:
    """Build tonight's backup, encrypt and decrypt it with this Mac's key, and compare it with the live data."""
    from .backup import decrypt, encrypt, load_or_create_key, make_archive
    if not (folder / "hub.db").exists():
        raise HubError(409, "No database to back up yet.")
    archive = make_archive(folder, include_photos)
    key = load_or_create_key(folder)
    sealed = encrypt(archive, key)
    opened = decrypt(sealed, key)              # proves the key on this Mac opens it
    report: dict[str, Any] = {"encrypted_bytes": len(sealed), "archive_bytes": len(archive), "tables": []}
    with tarfile.open(fileobj=io.BytesIO(opened), mode="r:gz") as tar:
        names = tar.getnames()
        report["has_settings"] = "secrets.json" in names
        report["photos"] = sum(1 for n in names if n.startswith("photos/") and n.endswith(".jpg"))
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "hub.db"
            db_path.write_bytes(tar.extractfile("hub.db").read())
            copy = sqlite3.connect(db_path)
            try:
                ok_integrity = copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                for t in _tables(live):
                    live_n = live.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                    try:
                        copy_n = copy.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                    except sqlite3.OperationalError:
                        copy_n = None
                    # A row or two can arrive while the check runs (the recorder never stops), so >= live - 2 passes.
                    report["tables"].append({"table": t, "live": live_n, "backup": copy_n,
                                             "ok": copy_n is not None and copy_n >= live_n - 2})
            finally:
                copy.close()
    live_photos = len(list((folder / "photos").glob("*.jpg"))) if include_photos and (folder / "photos").exists() else 0
    report["photos_live"] = live_photos
    report["integrity"] = ok_integrity
    report["ok"] = ok_integrity and report["has_settings"] and all(t["ok"] for t in report["tables"]) and report["photos"] >= live_photos
    return report
