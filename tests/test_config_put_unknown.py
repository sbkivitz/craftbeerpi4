"""PUT /config/{name}/ on a setting CraftBeerPi hasn't got: 404, saying so in plain words, and nothing saved or sent.

Before, it answered 204 to any name and saved nothing, so a caller with a misspelt or removed setting was told it had
been saved. A setting CraftBeerPi has is saved and answered 204, as before. The 404 test fails on a core before
4.7.7.post96.
"""

import asyncio
import json
import types
from unittest import mock

from cbpi.api.config import ConfigType
from cbpi.api.dataclasses import Config
from cbpi.controller.config_controller import ConfigController
from cbpi.http_endpoints.http_config import ConfigHttpEndpoints


class Request:
    def __init__(self, name, body):
        self.match_info = {"name": name}
        self._body = body

    async def json(self):
        return self._body


def settings(tmp_path):
    """The endpoints on a ConfigController with one setting, BREWERY_NAME, kept in config.json under tmp_path."""
    path = tmp_path / "config.json"
    controller = ConfigController.__new__(ConfigController)
    controller.cache = {"BREWERY_NAME": Config("BREWERY_NAME", "Old Name", "The brewery's name", ConfigType.STRING,
                                               "craftbeerpi", None)}
    controller.logger = mock.Mock()
    controller.path = str(path)
    controller.cbpi = types.SimpleNamespace(ws=mock.Mock())
    path.write_text(json.dumps({"BREWERY_NAME": controller.cache["BREWERY_NAME"].to_dict()}, sort_keys=True))
    endpoints = ConfigHttpEndpoints.__new__(ConfigHttpEndpoints)
    endpoints.cbpi, endpoints.controller = controller.cbpi, controller
    return endpoints, controller, path


def test_a_setting_that_does_not_exist_answers_404_and_saves_nothing(tmp_path):
    endpoints, controller, path = settings(tmp_path)
    before = path.read_text()
    resp = asyncio.run(endpoints.http_put(Request("NO_SUCH_SETTING", {"value": "Yes"})))
    assert resp.status == 404
    assert json.loads(resp.body) == {"error": "unknown_setting", "name": "NO_SUCH_SETTING",
                                     "detail": "CraftBeerPi has no setting called NO_SUCH_SETTING, so nothing was saved."}
    assert list(controller.cache) == ["BREWERY_NAME"] and controller.cache["BREWERY_NAME"].value == "Old Name"
    assert path.read_text() == before, "config.json as it was"
    controller.cbpi.ws.send.assert_not_called()


def test_a_setting_that_exists_is_saved_and_answered_204(tmp_path):
    endpoints, controller, path = settings(tmp_path)
    resp = asyncio.run(endpoints.http_put(Request("BREWERY_NAME", {"value": "New Name"})))
    assert resp.status == 204
    assert controller.get("BREWERY_NAME") == "New Name"
    assert json.loads(path.read_text())["BREWERY_NAME"]["value"] == "New Name"
    controller.cbpi.ws.send.assert_called_once()
