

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
