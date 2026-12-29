import asyncio

import pytest


def test_the_search_for_dyson_devices_stays_off_the_hubs_event_loop(tmp_path, monkeypatch):
    """On the hub's loop it ran without pause after the Mac had slept: the two keep different clocks."""
    pytest.importorskip("libdyson")
    from hub.adapters import dyson_adapter as mod
    from hub.config import Secrets
    a = mod.DysonAdapter(Secrets(tmp_path / "secrets.json"))

    async def go():
        a._discover()
        try:
            zc = a._discovery._browser.zc
            assert zc.loop is not asyncio.get_running_loop() and zc.loop.is_running()
        finally:
            await a.close()
        assert a._discovery is None and zc.done
    asyncio.run(go())
