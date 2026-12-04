"""Whether the BrewScribe plugin loaded (PluginController.brewscribe), as GET /system/ and the websocket's
connection/success give it: the screens show BrewScribe's tab, ask it for readings and name it in their words only
where it did."""

from unittest import mock

from cbpi.api import CBPiExtension
from cbpi.controller.plugin_controller import PluginController
from tests.cbpi_config_fixture import CraftBeerPiTestCase


class Scribe(CBPiExtension):
    def __init__(self, cbpi):
        self.cbpi = cbpi


class Broken(CBPiExtension):
    def __init__(self, cbpi):
        raise RuntimeError("no database")


def controller():
    return PluginController(mock.Mock())


def test_unknown_until_the_plugins_are_loaded():
    plugins = controller()
    plugins.register("BrewScribe", Scribe)
    assert plugins.brewscribe is None


def test_loaded_once_its_extension_is_registered():
    plugins = controller()
    plugins.register("BrewScribe", Scribe)
    plugins.plugins_loaded = True
    assert plugins.brewscribe is True


def test_not_loaded_without_it_or_when_it_fails():
    plugins = controller()
    plugins.register("Other", Scribe)
    try:
        plugins.register("BrewScribe", Broken)
    except RuntimeError:
        pass
    plugins.plugins_loaded = True
    assert plugins.brewscribe is False


class SystemStateTestCase(CraftBeerPiTestCase):

    async def test_system_state_says_whether_brewscribe_loaded(self):
        resp = await self.client.get(path="/system/")
        assert resp.status == 200
        data = await resp.json()
        assert data["brewscribe"] is self.cbpi.plugin.brewscribe
        assert isinstance(data["brewscribe"], bool)

    async def test_connecting_says_whether_brewscribe_loaded(self):
        ws = await self.client.ws_connect("/ws")
        first = await ws.receive_json(timeout=5)
        await ws.close()
        assert first == {"topic": "connection/success", "brewscribe": self.cbpi.plugin.brewscribe}
