"""Suggest a room for each device that has none, from its name and what it is.

An existing room wins when its name appears in the device's name ("Kitchen speaker" goes to Kitchen). Otherwise
the words of the name point to a usual room ("Island pendants" to Kitchen, "Porch light" to Porch), and some kinds
of device have an obvious place (the pool pump, the sprinklers, a printer). Devices nothing points to are left
out and listed, rather than guessed. Rooms that don't exist yet are created when the plan is applied.
"""
from __future__ import annotations

import re

# word in a device name -> the room it suggests; longer phrases are tried first
WORDS: dict[str, str] = {
    "living room": "Living Room", "living": "Living Room", "lounge": "Living Room",
    "family room": "Family Room", "family": "Family Room", "great room": "Great Room",
    "kitchen": "Kitchen", "island": "Kitchen", "pantry": "Kitchen", "breakfast": "Kitchen",
    "dining": "Dining Room",
    "master bedroom": "Primary Bedroom", "master": "Primary Bedroom", "primary bedroom": "Primary Bedroom", "primary": "Primary Bedroom",
    "guest": "Guest Bedroom", "nursery": "Nursery", "kids": "Kids' Room", "bedroom": "Bedroom",
    "bathroom": "Bathroom", "bath": "Bathroom", "vanity": "Bathroom", "powder": "Bathroom", "shower": "Bathroom",
    "office": "Office", "study": "Office", "desk": "Office",
    "game room": "Game Room", "media room": "Media Room", "theater": "Media Room", "theatre": "Media Room", "den": "Den", "loft": "Loft",
    "laundry": "Laundry", "utility": "Laundry", "washer": "Laundry", "dryer": "Laundry", "mudroom": "Mudroom",
    "hallway": "Hallway", "hall": "Hallway", "stairs": "Hallway", "staircase": "Hallway", "landing": "Hallway",
    "entry": "Entry", "foyer": "Entry", "front door": "Entry",
    "garage": "Garage", "driveway": "Garage",
    "porch": "Porch", "patio": "Patio", "deck": "Patio", "pergola": "Patio",
    "backyard": "Backyard", "back yard": "Backyard", "front yard": "Front Yard", "yard": "Backyard", "landscape": "Backyard",
    "garden": "Backyard", "flood": "Backyard",
    "pool": "Pool", "spa": "Pool",
    "attic": "Attic", "basement": "Basement", "closet": "Closet",
    "upstairs": "Upstairs", "downstairs": "Downstairs",
}
# what a kind of device suggests when its name doesn't
KINDS: dict[str, str] = {"pool": "Pool", "sprinkler": "Backyard", "doorbell": "Entry", "printer": "Office"}


def _norm(text: str) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", text.lower().replace("'", "")).strip() + " "


def _find(name: str, phrases) -> str | None:
    n = _norm(name)
    for phrase in sorted(phrases, key=len, reverse=True):
        if _norm(phrase) in n:
            return phrase
    return None


def suggest(devices: list[dict], rooms: list[dict]) -> tuple[list[dict], list[dict]]:
    """devices: {id, name, kind, room_id}; rooms: {id, name}. Returns (moves, unsure): a move is
    {device_id, room, new, reason}; unsure lists devices nothing points to."""
    by_name = {r["name"]: r for r in rooms}
    lower = {r["name"].lower(): r["name"] for r in rooms}
    moves, unsure = [], []
    for d in devices:
        if d.get("room_id") is not None:
            continue
        room, reason = None, ""
        hit = _find(d["name"], by_name)
        if hit:
            room, reason = hit, f"“{hit}” is in its name"
        else:
            word = _find(d["name"], WORDS)
            if word:
                room, reason = WORDS[word], f"“{word.title()}” in its name"
            elif d.get("kind") in KINDS:
                room, reason = KINDS[d["kind"]], f"it's a {d['kind']}"
        if room is None:
            unsure.append({"device_id": d["id"], "name": d["name"]})
            continue
        room = lower.get(room.lower(), room)      # use an existing room's own spelling
        moves.append({"device_id": d["id"], "room": room, "new": room not in by_name, "reason": reason})
    return moves, unsure
