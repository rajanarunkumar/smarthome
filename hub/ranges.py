"""The date range every report shares: how many days, and the last day (none = up to now)."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from .models import HubError

MAX_DAYS = 366
_DATED = re.compile(r"^\d{4}-\d{2}-\d{2}")
_KEYS = ("t", "at", "day", "started", "start")


def _clip(value, last: str):
    """Drop what is dated after the last day: dicts keyed by date, and lists of dated rows."""
    if isinstance(value, dict):
        return {k: v for k, v in value.items() if not (isinstance(k, str) and _DATED.match(k)) or k[:10] <= last}
    if isinstance(value, list):
        def day(row) -> str:
            return str(next((row[k] for k in _KEYS if row.get(k)), ""))[:10] if isinstance(row, dict) else ""
        return [r for r in value if day(r) <= last]
    if isinstance(value, tuple):
        return tuple(_clip(v, last) for v in value)
    return value


class Until:
    """A store as it stood at the end of a day: the same reads, without anything later."""

    def __init__(self, store, last: date) -> None:
        self._store, self._last = store, last.isoformat()

    def __getattr__(self, name):
        attr = getattr(self._store, name)
        if not callable(attr):
            return attr
        return lambda *a, **k: _clip(attr(*a, **k), self._last)


class Period:
    """`today` and `now` are what a report should treat as the present. For a range that ended earlier that is the
    start of the day after its last day, so the reports' "before today" covers the last day in full."""

    def __init__(self, days: int, end: str | None, present: datetime | None = None) -> None:
        present = present or datetime.now()
        try:
            last = date.fromisoformat(end) if end else None
        except ValueError:
            raise HubError(400, "Use a date like 2026-11-30") from None
        self.days = max(1, min(days, MAX_DAYS))
        self.past = last is not None and last < present.date()
        self.last = last if self.past else present.date()
        self.now = datetime.combine(last + timedelta(days=1), datetime.min.time()) if self.past else present
        self.today = self.now.date()
        self.first = self.last - timedelta(days=self.days - 1)

    def store(self, store):
        return Until(store, self.last) if self.past else store
