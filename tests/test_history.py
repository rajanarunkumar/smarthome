

def test_watering_is_read_from_the_meter_when_zone_flow_is_unknown():
    from datetime import datetime, timedelta
    from hub.history import meter_watering
    hourly = {}
    start = datetime(2026, 12, 1)
    for i in range(24 * 20):
        t = start + timedelta(hours=i)
        g = 8.0
        if t.day % 2 == 0 and t.hour in (11, 22):
            g = 250.0                     # watering every other day, twice
        if t.day % 2 == 0 and t.hour == 10:
            g = 70.0                      # the program starts late in the hour before
        if t.day == 7 and t.hour == 15:
            g = 300.0                     # a one-off: filling the pool
        hourly[t.strftime("%Y-%m-%dT%H")] = g
    m = meter_watering(hourly)
    assert m["slots"] == [11, 22]
    assert abs(m["per_day"]["2026-12-02"] - (242 * 2 + 62)) < 0.01
    assert "2026-12-07" not in m["per_day"]
    assert "2026-12-03" not in m["per_day"]


def test_sprinkler_water_splits_by_zone_and_leaves_the_rest_unassigned():
    from hub.history import split_by_zone
    z = lambda n, gal, gpm=10, tests=1: {"zone": n, "label": f"Zone {n}", "gallons": gal, "gpm": gpm, "flow_tests": tests}
    s = split_by_zone([z(1, 200), z(2, 600), z(3, None, gpm=None, tests=0)], 1000)
    assert [(r["zone"], r["share"]) for r in s["zones"]] == [(2, 0.6), (1, 0.2)]
    assert s["unassigned_gal"] == 200 and s["unmeasured"] == ["Zone 3"]
    assert split_by_zone([z(1, 700), z(2, 500)], 1000)["unassigned_gal"] == 0      # never more than 100%
    assert split_by_zone([z(3, None, gpm=None)], 1000) is None and split_by_zone([z(1, 5)], None) is None
