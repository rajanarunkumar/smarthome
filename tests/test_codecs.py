"""Schedule and color conversions. Kasa fixtures are real rule shapes written by the Kasa app."""

import pytest

from hub.color import hex_to_xy, mirek_to_hex, xy_to_hex
from hub.models import Action, HubError, Trigger

ALL = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

# Kasa: days


# Kasa: parsing rules from the Kasa app










# Kasa: building rules






# Hue








# Color
def test_color_round_trip_is_close():
    for hexval in ["#ff0000", "#00ff00", "#0000ff", "#ffa500"]:
        x, y = hex_to_xy(hexval)
        back = xy_to_hex(x, y)
        orig = [int(hexval[i:i + 2], 16) for i in (1, 3, 5)]
        got = [int(back[i:i + 2], 16) for i in (1, 3, 5)]
        assert max(abs(a - b) for a, b in zip(orig, got)) <= 3, (hexval, back)


def test_mirek_warm_is_redder_than_cool():
    warm, cool = mirek_to_hex(454), mirek_to_hex(153)
    assert int(warm[5:7], 16) < int(cool[5:7], 16)
