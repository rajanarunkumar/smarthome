"""Everything in Home Assistant shows on the hub: every integration's devices, their readings and extra controls,
and sensor-only devices; brands the hub reads itself aren't shown twice."""

import asyncio

import pytest

from hub.adapters.ha_adapter import HA_ONLY_BRANDS, HomeAssistant, tidy
from hub.config import Secrets
from hub.models import HubError, StateIn

STATES = {
    "media_player.bravia": {"state": "on", "attributes": {"friendly_name": "BRAVIA Guest Room", "device_class": "tv", "volume_level": 0.2,
                                                           "is_volume_muted": False, "source_list": ["HDMI 1", "Netflix"], "source": "Netflix"}},
    "remote.bravia": {"state": "on", "attributes": {"friendly_name": "BRAVIA Guest Room"}},
    "sensor.epson_black_ink": {"state": "46", "attributes": {"friendly_name": "EPSON Black ink", "unit_of_measurement": "%"}},
    "sensor.epson_status": {"state": "idle", "attributes": {"friendly_name": "EPSON"}},
    "sensor.router_download": {"state": "628.77443019", "attributes": {"friendly_name": "Router Download speed", "unit_of_measurement": "Mbit/s"}},
    "light.office_room": {"state": "on", "attributes": {"friendly_name": "Office", "is_hue_group": True}},
    "select.office_scene": {"state": "Relax", "attributes": {"friendly_name": "Office Scene", "options": ["Relax", "Read"]}},
    "light.desk": {"state": "on", "attributes": {"friendly_name": "Desk", "brightness": 255}},
    "select.desk_effect": {"state": "None", "attributes": {"friendly_name": "Desk Effect", "options": ["None", "Candle"]}},
    "binary_sensor.porch_motion": {"state": "on", "attributes": {"friendly_name": "Porch Motion", "device_class": "motion"}},
    "sensor.porch_battery": {"state": "80", "attributes": {"friendly_name": "Porch Battery", "device_class": "battery", "unit_of_measurement": "%"}},
    "switch.rainbird_zone_1": {"state": "off", "attributes": {"friendly_name": "Front lawn"}},
    "lock.front_door": {"state": "locked", "attributes": {"friendly_name": "Front door"}},
    "sun.sun": {"state": "above_horizon", "attributes": {"friendly_name": "Sun"}},
}
ENTITIES = {
    "media_player.bravia": {"platform": "braviatv", "device_id": "tv"},
    "remote.bravia": {"platform": "braviatv", "device_id": "tv"},
    "sensor.epson_black_ink": {"platform": "ipp", "device_id": "printer"},
    "sensor.epson_status": {"platform": "ipp", "device_id": "printer"},
    "sensor.router_download": {"platform": "upnp", "device_id": "router"},
    "light.office_room": {"platform": "hue", "device_id": "room"},
    "select.office_scene": {"platform": "hue", "device_id": "room"},
    "light.desk": {"platform": "hue", "device_id": "bulb"},
    "select.desk_effect": {"platform": "hue", "device_id": "bulb"},
    "binary_sensor.porch_motion": {"platform": "hue", "device_id": "motion"},
    "sensor.porch_battery": {"platform": "hue", "device_id": "motion"},
    "switch.rainbird_zone_1": {"platform": "rainbird", "device_id": "rb"},
    "lock.front_door": {"platform": "schlage", "device_id": "lock"},
    "sun.sun": {"platform": "sun"},
}
DEVICES = {"printer": {"name": "EPSON ET-2800"}, "router": {"name": "Router"}, "motion": {"name": "Porch"}, "tv": {"name": "BRAVIA Guest Room"}}


@pytest.fixture
def ha(tmp_path):
    h = HomeAssistant(Secrets(tmp_path / "s.json"))
    h.states = {k: {"entity_id": k, **v} for k, v in STATES.items()}
    h.entities = {k: {"entity_id": k, **v} for k, v in ENTITIES.items()}
    h.devices_reg = DEVICES
    h.moved = set(HA_ONLY_BRANDS)
    h.served_by_hub = lambda: {"rainbird", "thinq", "govee"}     # the hub reads these itself
    h.calls = []

    async def call(msg, timeout=20):
        h.calls.append((msg["domain"], msg["service"], msg["target"]["entity_id"], msg["service_data"]))
    h._call = call
    return h


def test_every_integration_shows_and_nothing_twice(ha):
    devs = {d.id: d for d in asyncio.run(ha.devices())}
    assert set(devs) == {"ha:media_player.bravia", "ha:sensor.epson_black_ink", "ha:sensor.router_download", "ha:light.desk",
                         "ha:binary_sensor.porch_motion", "ha:lock.front_door"}
    # no Hue room or its scene picker, no Rain Bird zone (the hub reads Rain Bird itself), no sun
    tv = devs["ha:media_player.bravia"]
    assert (tv.kind, tv.brand, tv.source, tv.muted) == ("tv", "braviatv", "Netflix", False)
    assert [s["id"] for s in tv.sources] == ["HDMI 1", "Netflix"] and {"source", "mute", "volume"} <= set(tv.capabilities)
    assert tv.controls == [{"id": "remote.bravia", "type": "switch", "label": "Remote", "value": True}]
    printer = devs["ha:sensor.epson_black_ink"]
    assert (printer.kind, printer.name) == ("sensor", "EPSON ET-2800")
    assert {"label": "Black ink", "value": "46 %"} in printer.details and printer.media.startswith("46 %")
    assert devs["ha:sensor.router_download"].details == [{"label": "Download speed", "value": "629 Mbit/s"}]
    porch = devs["ha:binary_sensor.porch_motion"]
    assert porch.battery == 80 and {"label": "Motion", "value": "Motion"} in porch.details
    assert devs["ha:light.desk"].controls[0]["type"] == "select"
    assert set(ha.names()) == set(devs)
    ha.served_by_hub = lambda: set()                                # Rain Bird not connected in the hub: HA's shows
    assert "ha:switch.rainbird_zone_1" in {d.id for d in asyncio.run(ha.devices())}


def test_controls_and_inputs(ha):
    asyncio.run(ha.set_state("ha:media_player.bravia", StateIn(source="HDMI 1")))
    asyncio.run(ha.set_state("ha:media_player.bravia", StateIn(muted=True)))
    asyncio.run(ha.set_state("ha:media_player.bravia", StateIn(control="remote.bravia", value=False)))
    asyncio.run(ha.set_state("ha:light.desk", StateIn(control="select.desk_effect", value="Candle")))
    assert ha.calls == [("media_player", "select_source", "media_player.bravia", {"source": "HDMI 1"}),
                        ("media_player", "volume_mute", "media_player.bravia", {"is_volume_muted": True}),
                        ("remote", "turn_off", "remote.bravia", {}),
                        ("select", "select_option", "select.desk_effect", {"option": "Candle"})]
    for device, state in (("ha:media_player.bravia", StateIn(source="Hulu")),                         # not an input it has
                          ("ha:light.desk", StateIn(control="select.desk_effect", value="Disco")),    # not an option
                          ("ha:light.desk", StateIn(control="remote.bravia", value=True)),            # another device's control
                          ("ha:light.desk", StateIn(control="lock.front_door", value=False))):        # never a lock
        with pytest.raises(HubError):
            asyncio.run(ha.set_state(device, state))
    assert len(ha.calls) == 4


def test_readings_read_like_people_write_them():
    assert tidy("3431611043", "B") == ("3.43", "GB")
    assert tidy("21.456", "°F") == ("21.5", "°F") and tidy("idle", "") == ("idle", "")


def test_speaker_groups_show_but_other_groups_do_not(ha):
    def put(eid, state, **a):
        ha.states[eid] = {"entity_id": eid, "state": state, "attributes": {"friendly_name": eid, **a}}
    put("media_player.a", "playing")
    put("media_player.b", "idle")
    put("media_player.all_speakers", "on", entity_id=["media_player.a", "media_player.b"], volume_level=0.3)
    put("light.all_lights", "on", entity_id=["light.desk"])
    ha.entities["media_player.all_speakers"] = {"platform": "group"}
    devs = {d.id: d for d in asyncio.run(ha.devices())}
    g = devs["ha:media_player.all_speakers"]
    assert g.members == ["ha:media_player.a", "ha:media_player.b"] and g.kind == "speaker" and g.playing and g.media == "1 of 2 speakers"
    assert {"ha:media_player.a", "ha:media_player.b", "ha:light.desk"} <= set(devs) and "ha:light.all_lights" not in devs
    asyncio.run(ha.set_state(g.id, StateIn(volume=20)))
    assert ha.calls == [("media_player", "volume_set", "media_player.all_speakers", {"volume_level": 0.2})]


def test_google_and_alexa_groups(ha):
    ha.devices_reg = {**ha.devices_reg, "g": {"id": "g", "model": "Google Cast Group"}, "n": {"id": "n", "model": "Google Nest Mini"},
                      "w": {"id": "w", "model": "Speaker Group", "model_id": "A3C9PE6TNYLTCH"}}
    for eid, platform, dev in (("media_player.downstairs", "cast", "g"), ("media_player.hall", "cast", "n"), ("media_player.everywhere", "alexa_devices", "w")):
        ha.states[eid] = {"entity_id": eid, "state": "idle", "attributes": {"friendly_name": eid.split(".")[1].title(), "supported_features": 4096 | (256 if platform == "cast" else 0)}}
        ha.entities[eid] = {"entity_id": eid, "platform": platform, "device_id": dev}
    devs = {d.id: d for d in asyncio.run(ha.devices())}
    assert [devs[f"ha:media_player.{n}"].group for n in ("downstairs", "hall", "everywhere")] == ["Google Home", None, "Alexa"]
    assert asyncio.run(ha.sync_speaker_groups(wait=0.01)) == [{"app": "Google Home", "connected": True, "groups": ["Downstairs"]},
                                                              {"app": "Alexa", "connected": True, "groups": ["Everywhere"]}]
    assert [c[:2] for c in ha.calls] == [("homeassistant", "reload_config_entry")] * 2
    ha.calls.clear()
    for n in ("everywhere", "downstairs"):
        asyncio.run(ha.set_state(f"ha:media_player.{n}", StateIn(on=False)))
    assert [c[1] for c in ha.calls] == ["media_stop", "turn_off"]
