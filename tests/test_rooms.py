from hub.rooms import suggest


def test_rooms_come_from_names_existing_rooms_first():
    rooms = [{"id": 1, "name": "Kitchen"}, {"id": 2, "name": "Media"}]
    devices = [
        {"id": "a", "name": "Kitchen speaker", "kind": "speaker", "room_id": None},
        {"id": "b", "name": "Island pendants", "kind": "light", "room_id": None},
        {"id": "c", "name": "Front door", "kind": "lock", "room_id": None},
        {"id": "d", "name": "Media TV", "kind": "tv", "room_id": None},
        {"id": "e", "name": "Pump", "kind": "pool", "room_id": None},
        {"id": "f", "name": "Reading lamp", "kind": "plug", "room_id": None},
        {"id": "g", "name": "Hallway", "kind": "thermostat", "room_id": 1},
        {"id": "h", "name": "Master closet light", "kind": "light", "room_id": None},
    ]
    moves, unsure = suggest(devices, rooms)
    got = {m["device_id"]: (m["room"], m["new"]) for m in moves}
    assert got == {"a": ("Kitchen", False), "b": ("Kitchen", False), "c": ("Entry", True), "d": ("Media", False),
                   "e": ("Pool", True), "h": ("Primary Bedroom", True)}
    assert [u["device_id"] for u in unsure] == ["f"]
