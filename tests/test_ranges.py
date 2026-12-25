"""One date range for every report: past ranges end where they should and don't see later readings."""
from datetime import date, datetime, timedelta

import pytest

from hub.history import HistoryStore, build_insights
from hub.models import HubError
from hub.ranges import Period, Until

NOW = datetime(2026, 7, 20, 15, 0)


def test_period_covers_whole_days():
    p = Period(7, "2026-07-10", NOW)
    assert (p.past, p.first, p.last, p.today) == (True, date(2026, 7, 4), date(2026, 7, 10), date(2026, 7, 11))
    for end in (None, "2026-07-20", "2026-08-01"):
        live = Period(28, end, NOW)
        assert not live.past and live.now == NOW and live.last == NOW.date()
    assert Period(9999, None, NOW).days == 366 and Period(0, None, NOW).days == 1
    with pytest.raises(HubError):
        Period(7, "yesterday", NOW)


def test_a_past_store_hides_later_rows():
    class Store:
        other = 5
        def samples(self): return [{"t": "2026-07-10T23:59:00"}, {"t": "2026-07-11T00:00:00"}]
        def hours(self): return ({"2026-07-10T23": 1, "2026-07-11T00": 2}, {"clock": "ok"})
        def watts(self): return {"lamp": 9}
    s = Until(Store(), date(2026, 7, 10))
    assert s.samples() == [{"t": "2026-07-10T23:59:00"}]
    assert s.hours() == ({"2026-07-10T23": 1}, {"clock": "ok"})
    assert s.watts() == {"lamp": 9} and s.other == 5


def test_water_for_past_days_counts_only_those_days(tmp_path):
    import sqlite3
    db = sqlite3.connect(":memory:"); db.row_factory = sqlite3.Row
    store = HistoryStore(db)
    store.put_water_daily([(f"2026-07-{d:02d}", 100.0 if d <= 10 else 900.0) for d in range(1, 20)])
    p = Period(7, "2026-07-10", NOW)
    out = build_insights(p.store(store), str, {}, p.days, today=p.last)
    assert out["summary"]["total_gal"] == 700
    assert [r["day"] for r in out["series"]][0] == "2026-07-04" and out["series"][-1]["day"] == "2026-07-10"
