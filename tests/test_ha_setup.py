"""Setting up Home Assistant integrations from the hub, against a stand-in HA (REST config flows + WebSocket lists)."""

import asyncio
import socket
import threading

import pytest
from aiohttp import web

from hub.ha_setup import HaSetup, clean_text, fields
from hub.models import HubError

TRANSLATIONS = {
    "component.hue.config.step.link.title": "Link Hub",
    "component.hue.config.step.link.description": "Press the button on the bridge to register Philips Hue with Home Assistant.",
    "component.rainbird.config.step.user.title": "Configure Rain Bird",
    "component.rainbird.config.step.user.data.host": "Host",
    "component.rainbird.config.step.user.data.password": "Password",
    "component.rainbird.config.error.cannot_connect": "Failed to connect",
    "component.tuya.config.step.scan.description": "Scan this code with the Smart Life app:\n\n{qrcode}\n\nThen continue.",
}
QR = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


class FakeHA:
    """Records what HA receives; the flows behave like Hue (discovered, link), Rain Bird (form) and Tuya (QR)."""

    def __init__(self):
        self.received, self.flows, self.entries, self.deleted = [], {}, [], []
        self.flows["disc0001hue"] = {"handler": "hue", "context": {"source": "zeroconf"}, "step": "link"}

    def step(self, fid):
        f = self.flows[fid]
        base = {"flow_id": fid, "handler": f["handler"]}
        if f["handler"] == "hue":
            return {**base, "type": "form", "step_id": "link", "data_schema": [], "errors": {}}
        if f["handler"] == "rainbird":
            return {**base, "type": "form", "step_id": "user", "errors": f.get("errors", {}), "data_schema": [
                {"name": "host", "required": True, "type": "string", "default": "192.0.2.5"},
                {"name": "password", "required": True, "selector": {"text": {"type": "password"}}}]}
        if f["handler"] == "tuya":
            return {**base, "type": "form", "step_id": "scan", "data_schema": [],
                    "description_placeholders": {"qrcode": f"![QR]({QR})"}}

    async def start(self, request):
        body = await request.json()
        if body["handler"] in ("lennoxs30",):
            return web.json_response({"message": "Invalid handler specified"}, status=400)
        fid = f"user{len(self.flows):04d}{body['handler'][:4]}"
        self.flows[fid] = {"handler": body["handler"], "context": {"source": "user"}}
        return web.json_response(self.step(fid))

    async def flow(self, request):
        fid = request.match_info["fid"]
        if request.method == "GET":
            return web.json_response(self.step(fid))
        if request.method == "DELETE":
            self.deleted.append(fid)
            self.flows.pop(fid)
            return web.json_response({"message": "ok"})
        values = await request.json()
        self.received.append((fid, values))
        f = self.flows[fid]
        if f["handler"] == "rainbird" and values.get("password") != "right":
            f["errors"] = {"base": "cannot_connect"}
            return web.json_response(self.step(fid))
        self.flows.pop(fid)
        title = {"hue": "Hue Bridge", "rainbird": "Rain Bird Controller", "tuya": "Smart Life"}[f["handler"]]
        self.entries.append({"domain": f["handler"], "title": title, "state": "loaded", "entry_id": fid})
        return web.json_response({"flow_id": fid, "handler": f["handler"], "type": "create_entry", "title": title})

    async def ws(self, msg):
        if msg["type"] == "config_entries/flow/progress":
            return [{"flow_id": k, "handler": v["handler"], "context": v["context"]} for k, v in self.flows.items()]
        if msg["type"] == "config_entries/get":
            return self.entries
        if msg["type"] == "frontend/get_translations":
            return {"resources": TRANSLATIONS}
        raise AssertionError(msg)


@pytest.fixture
def ha():
    fake = FakeHA()
    app = web.Application()
    app.router.add_post("/api/config/config_entries/flow", fake.start)
    app.router.add_route("*", "/api/config/config_entries/flow/{fid}", fake.flow)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    loop = asyncio.new_event_loop()
    runner = web.AppRunner(app)
    loop.run_until_complete(runner.setup())
    loop.run_until_complete(web.SockSite(runner, sock).start())
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()

    class Conn:
        config = {"url": f"http://127.0.0.1:{port}", "token": "t" * 30}

        def _session(self):
            import aiohttp
            return aiohttp.ClientSession()

        async def _call(self, msg):
            return await fake.ws(msg)
    yield fake, HaSetup(Conn())
    loop.call_soon_threadsafe(loop.stop)


def test_discovered_hue_is_continued_and_added(ha):
    fake, setup = ha
    step = asyncio.run(setup.start("hue"))
    assert step["flow_id"] == "disc0001hue" and step["discovered"] == 1 and step["title"] == "Link Hub"
    assert "Press the button" in step["description"] and step["fields"] == []
    done = asyncio.run(setup.submit("disc0001hue", {}))
    assert done["type"] == "create_entry" and "Hue Bridge" in done["description"]
    over = asyncio.run(setup.overview())
    assert over["hue"]["entries"] == [{"title": "Hue Bridge", "state": "loaded"}] and over["sonos"]["entries"] == []
    asyncio.run(setup.cancel("disc0001hue"))
    assert fake.deleted == []                       # never cancels a flow HA discovered


def test_rain_bird_form_errors_then_succeeds_and_password_is_never_echoed(ha):
    fake, setup = ha
    step = asyncio.run(setup.start("rainbird"))
    host, pw = step["fields"]
    assert (host["label"], host["default"], host["secret"]) == ("Host", "192.0.2.5", False)
    assert (pw["label"], pw["secret"], pw["default"]) == ("Password", True, None)
    again = asyncio.run(setup.submit(step["flow_id"], {"host": "192.0.2.5", "password": "wrong"}))
    assert again["errors"] == {"base": "Failed to connect"} and "wrong" not in str(again)
    done = asyncio.run(setup.submit(step["flow_id"], {"host": "192.0.2.5", "password": "right"}))
    assert done["type"] == "create_entry" and "right" not in str(done)
    assert fake.received[-1][1] == {"host": "192.0.2.5", "password": "right"}     # passed through to HA unchanged


def test_tuya_qr_code_is_shown_as_an_image(ha):
    _, setup = ha
    step = asyncio.run(setup.start("tuya"))
    assert step["images"] == [QR] and "Smart Life app" in step["description"] and "base64" not in step["description"]


def test_qr_selector_is_drawn_and_a_signed_out_brand_signs_in_again(ha):
    fake, setup = ha
    schema = [{"name": "QR", "optional": True, "selector": {"qr_code": {"data": "tuyaSmart--qrLogin?token=abc", "scale": 5, "error_correction_level": "quartile"}}}]
    step = asyncio.run(setup.describe({"flow_id": "f", "handler": "tuya", "type": "form", "step_id": "scan", "data_schema": schema}))
    assert step["fields"] == [] and step["ha_only"] and step["images"][0].startswith("data:image/png;base64,") and "abc" not in str(step["images"])
    fake.flows["reauth01tuya"] = {"handler": "tuya", "context": {"source": "reauth"}}
    assert asyncio.run(setup.overview())["tuya"]["sign_in"]
    assert asyncio.run(setup.start("tuya"))["flow_id"] == "reauth01tuya"


def test_hacs_integration_not_installed_says_so_and_user_flows_can_be_cancelled(ha):
    fake, setup = ha
    with pytest.raises(HubError) as exc:
        asyncio.run(setup.start("lennox"))
    assert "Marketplace" in exc.value.message
    step = asyncio.run(setup.start("rainbird"))
    asyncio.run(setup.cancel(step["flow_id"]))
    assert fake.deleted == [step["flow_id"]]
    with pytest.raises(HubError):
        asyncio.run(setup.submit("../../api/states", {}))


def test_schema_selectors_sections_and_text_cleanup():
    out = fields([
        {"name": "country", "required": True, "selector": {"country": {"countries": ["US", "GB"]}}},
        {"name": "region", "type": "select", "options": [["na", "North America"], ["eu", "Europe"]], "default": "na"},
        {"name": "username", "required": True, "type": "string"},
        {"name": "api_key", "type": "string"},
        {"name": "advanced", "type": "expandable", "schema": [{"name": "port", "type": "integer", "default": 80}]},
    ], lambda n, sec=None: n, lambda n, sec=None: "")
    by = {f["name"]: f for f in out}
    assert [o["value"] for o in by["country"]["options"]] == ["US", "GB"]
    assert by["region"]["options"][1] == {"value": "eu", "label": "Europe"} and by["region"]["default"] == "na"
    assert not by["username"]["secret"] and by["api_key"]["secret"]
    assert by["port"]["section"] == "advanced" and by["port"]["type"] == "number"
    assert clean_text("See [the docs](https://x.io)\n\n\n\n<b>now</b>") == "See the docs (https://x.io)\n\nnow"


def test_setup_routes_need_a_signed_in_person(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTHOME_HOME", str(tmp_path))
    from fastapi.testclient import TestClient
    from hub import app as appmod
    hub = appmod.Hub()
    appmod.app.state.hub = hub
    client = TestClient(appmod.app)
    token = {"Authorization": f"Bearer {hub.secrets.access_token()}"}
    for method, path in (("POST", "/api/ha/setup/hue"), ("POST", "/api/ha/flow/abcdefgh12"), ("DELETE", "/api/ha/flow/abcdefgh12")):
        assert client.request(method, path, headers=token, json={}).status_code in (401, 403)
