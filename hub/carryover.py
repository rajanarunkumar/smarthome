"""When a brand's devices start coming from Home Assistant, their ids change (kasa:… → ha:switch.…). Carry over what
the hub knew under the old id, matched by device name: the room, watts the owner entered, and hub-run schedules.
History (activity, energy) stays under the old id; it is kept, and names still line up in the insights.

Runs on every device load but does real work only for new HA devices whose name matches an old device of a brand
now served by HA. Each old id is carried over once (remembered in the setting "ha_carryover").
"""

from __future__ import annotations

import json
import logging
from typing import Any

from .adapters.ha_adapter import norm

log = logging.getLogger(__name__)
OLD_PREFIX = {"hue": ("hue:",), "kasa": ("kasa:",), "sonos": ("sonos:",), "schlage": ("schlage:",), "lg": ("lgtv:", "lg:"),
              "ecovacs": ("ecovacs:",), "tuya": ("tuya:",), "govee": ("govee:",), "thinq": ("thinq:",), "rainbird": ("rainbird:",),
              "ring": ("ring:",), "nest": ("nest:",), "lennox": ("lennox:",), "dyson": ("dyson:",)}


def old_names(db) -> dict[str, str]:
    """Old device id → its last known name, from the activity log and the hub's own names."""
    names: dict[str, str] = {}
    for table, sql in (("device_activity", "SELECT device_id, name FROM device_activity ORDER BY id"),
                       ("device_names", "SELECT device_id, name FROM device_names")):
        try:
            for row in db.execute(sql):
                names[row[0]] = row[1]
        except Exception:  # noqa: BLE001 - a table that doesn't exist yet
            pass
    return names


def run(hub: Any, ha_devices: list) -> dict[str, str]:
    done = dict(hub.secrets.get("ha_carryover") or {})
    prefixes = tuple(p for b in hub.ha.moved for p in OLD_PREFIX.get(b, ()))
    if not prefixes:
        return {}
    db = hub.store.db
    by_name: dict[str, list[str]] = {}
    for old, name in old_names(db).items():
        if old.startswith(prefixes) and old not in done:
            by_name.setdefault(norm(name), []).append(old)
    moved: dict[str, str] = {}
    for d in ha_devices:
        olds = by_name.get(norm(d.name)) or []
        if len(olds) == 1:                      # only an unambiguous match
            moved[olds[0]] = d.id
    if not moved:
        return {}
    rooms, favorites = hub.store.room_map(), set(hub.store.favorites())
    for old, new in moved.items():
        if old in rooms and new not in rooms:
            hub.store.set_device_room(new, rooms[old])
        if old in favorites:
            db.execute("UPDATE OR IGNORE favorites SET device_id = ? WHERE device_id = ?", (new, old))
        db.execute("INSERT OR IGNORE INTO device_watts (device_id, watts) SELECT ?, watts FROM device_watts WHERE device_id = ?", (new, old))
    try:
        for row in db.execute("SELECT id, device_ids FROM hub_schedules").fetchall():
            ids = json.loads(row[1])
            new_ids = [moved.get(i, i) for i in ids]
            if new_ids != ids:
                db.execute("UPDATE hub_schedules SET device_ids = ? WHERE id = ?", (json.dumps(new_ids), row[0]))
    except Exception as exc:  # noqa: BLE001
        log.debug("schedules carry-over: %s", exc)
    db.commit()
    done.update(moved)
    hub.secrets.set("ha_carryover", done)
    log.info("Carried over %d device(s) to their Home Assistant ids", len(moved))
    return moved
