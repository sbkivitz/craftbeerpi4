"""Where a kettle's own probe sits, and an info-only probe beside it (cbpi.api.kettle_probes).

A kettle may say where its own probe sits (probe_at: herms_outlet, the default, or tun_outlet) and name a second probe
that is only shown (info_sensor): kept in kettle.json, served by GET /kettle and its websocket updates, saved by PUT
/kettle/{id} and, leaving AUTO running, by PUT /kettle/{id}/vessel. A kettle without them loads as it always did. A
request that makes the info-only probe the kettle's own, or gives a place that isn't one, is refused and nothing is
saved. Nothing in control reads either field.

Each test fails on a core before them.
"""

import asyncio
import pathlib
import re
import types
from unittest import mock

import pytest

import cbpi
from cbpi.api import kettle_probes
from cbpi.api.dataclasses import Kettle
from cbpi.controller.kettle_controller import KettleController
from tests.cbpi_config_fixture import CraftBeerPiTestCase

FIELDS = ("probe_at", "info_sensor")


def test_a_kettle_from_an_older_kettle_json_loads_as_it_did_with_one_probe_at_the_herms_outlet():
    older = {"id": "mt", "name": "Mash Tun", "type": "PID_HERMS", "props": {"P": 2}, "sensor": "s1", "heater": "h1",
             "agitator": "p1", "target_temp": 152, "props_by_type": {}}
    item = KettleController.__new__(KettleController).create(dict(older))
    seen = item.to_dict()
    assert {k: seen[k] for k in FIELDS} == dict.fromkeys(FIELDS)
    assert {k: seen[k] for k in older} == older
    assert (kettle_probes.place(item), kettle_probes.info_sensor(item)) == ("herms_outlet", None)


@pytest.mark.parametrize("field, given, kept", [
    ("probe_at", "tun_outlet", "tun_outlet"),
    ("probe_at", " Tun Outlet ", "tun_outlet"),
    ("probe_at", "herms-outlet", "herms_outlet"),
    ("probe_at", "  ", None),
    ("probe_at", "kettle", "kettle"),
    ("probe_at", 3, None),
    ("info_sensor", " s2 ", "s2"),
    ("info_sensor", "", None),
    ("info_sensor", None, None),
    ("info_sensor", ["s2"], None),
])
def test_each_is_kept_as_given_and_blank_for_anything_that_isnt_text(field, given, kept):
    assert kettle_probes.stored(field, given) == kept


def test_an_odd_place_or_an_info_probe_that_is_its_own_counts_as_none():
    assert [kettle_probes.place(Kettle("mt", "Mash Tun", probe_at=v)) for v in ("tun_outlet", "kettle", None, 7)] == \
        ["tun_outlet", "herms_outlet", "herms_outlet", "herms_outlet"]
    assert [kettle_probes.info_sensor(Kettle("mt", "Mash Tun", sensor="s1", info_sensor=v))
            for v in ("s2", "s1", "", None, 4)] == ["s2", None, None, None, None]
    # a hand-edited kettle.json naming its own probe as its info-only one loads with none
    item = KettleController.__new__(KettleController).create({"id": "mt", "name": "Mash Tun", "sensor": "s1",
                                                              "info_sensor": "s1", "probe_at": "tun_outlet"})
    assert (item.info_sensor, item.probe_at) == (None, "tun_outlet")


def test_what_a_request_cant_set_is_refused():
    assert kettle_probes.refused({"probe_at": "tun_outlet", "info_sensor": "s2"}, "s1") is None
    assert kettle_probes.refused({"probe_at": None, "info_sensor": ""}, "s1") is None
    assert kettle_probes.refused({"name": "Mash Tun"}, "s1") is None
    assert kettle_probes.refused({"info_sensor": "s1"}, None) is None
    assert kettle_probes.refused({"info_sensor": " s1 "}, "s1")["error"] == "info_sensor_is_control"
    assert kettle_probes.refused({"probe_at": "kettle"}, "s1")["error"] == "bad_probe_at"
    assert kettle_probes.refused({"info_sensor": 12}, "s1")["error"] == "bad_info_sensor"


def test_a_save_without_them_keeps_the_kettles_own_and_one_that_takes_its_info_probe_as_its_own_drops_it():
    kept = Kettle("mt", "Mash Tun", sensor="s1", probe_at="tun_outlet", info_sensor="s2")
    assert KettleController.probes({"name": "Mash Tun"}, kept=kept, sensor="s1") == \
        {"probe_at": "tun_outlet", "info_sensor": "s2"}
    assert KettleController.probes({"info_sensor": None}, kept=kept, sensor="s1") == \
        {"probe_at": "tun_outlet", "info_sensor": None}
    assert KettleController.probes({"name": "Mash Tun", "sensor": "s2"}, kept=kept, sensor="s2") == \
        {"probe_at": "tun_outlet", "info_sensor": None}
    assert KettleController.probes(None) == dict.fromkeys(FIELDS)


def test_saving_only_them_leaves_auto_heating():
    async def run():
        driven = []

        async def heating():
            while True:
                driven.append(1)
                await asyncio.sleep(0.01)

        controller = KettleController.__new__(KettleController)
        item = Kettle("mt", "Mash Tun", sensor="s1")
        item.instance = types.SimpleNamespace(state=True, running=True, task=asyncio.create_task(heating()))
        controller.data = [item]
        controller.save, controller.stop, controller.start = mock.AsyncMock(), mock.AsyncMock(), mock.AsyncMock()
        await asyncio.sleep(0.03)
        saved = await controller.save_measures("mt", {"probe_at": "tun_outlet", "info_sensor": "s2"})
        before = len(driven)
        await asyncio.sleep(0.03)
        try:
            assert saved is item and (item.probe_at, item.info_sensor, item.sensor) == ("tun_outlet", "s2", "s1")
            assert item.instance.state is True and not item.instance.task.done() and len(driven) > before
            controller.stop.assert_not_awaited()
            controller.start.assert_not_awaited()
            controller.save.assert_awaited_once()
        finally:
            item.instance.task.cancel()

    asyncio.run(run())


def test_nothing_in_control_reads_them():
    """No kettle logic, step, extension or controller reads the fields: only where they are kept, served and saved,
    and the strike water helper's forecast, which reads probe_at for where the model's mash probe sits and controls
    nothing."""
    root = pathlib.Path(cbpi.__file__).parent
    allowed = {pathlib.Path("api", "kettle_probes.py"), pathlib.Path("api", "dataclasses.py"),
               pathlib.Path("controller", "kettle_controller.py"), pathlib.Path("http_endpoints", "http_kettle.py"),
               pathlib.Path("controller", "strike_controller.py")}
    word = re.compile(r"\b(info_sensor|probe_at|kettle_probes)\b")
    readers = [str(p.relative_to(root)) for p in root.rglob("*.py")
               if p.relative_to(root) not in allowed and word.search(p.read_text(encoding="utf-8", errors="replace"))]
    assert readers == []


class KettleProbesHttpTestCase(CraftBeerPiTestCase):

    async def test_put_vessel_saves_them_and_refuses_the_kettles_own_probe(self):
        resp = await self.client.post(path="/kettle/", json={"name": "Probes", "type": "CustomKettleLogic",
                                                             "sensor": "s1", "props": {"P": 2}})
        made = await resp.json()
        kettle_id = made["id"]
        try:
            assert {k: made[k] for k in FIELDS} == dict.fromkeys(FIELDS)
            resp = await self.client.put(path="/kettle/%s/vessel" % kettle_id,
                                         json={"probe_at": "tun_outlet", "info_sensor": "s2"})
            assert resp.status == 200
            seen = await resp.json()
            assert (seen["probe_at"], seen["info_sensor"], seen["sensor"], seen["props"]) == \
                ("tun_outlet", "s2", "s1", {"P": 2})
            for body, error in (({"info_sensor": "s1"}, "info_sensor_is_control"),
                                ({"probe_at": "kettle", "capacity": 20}, "bad_probe_at"),
                                ({"info_sensor": 5}, "bad_info_sensor")):
                resp = await self.client.put(path="/kettle/%s/vessel" % kettle_id, json=body)
                assert resp.status == 400
                assert (await resp.json())["error"] == error
            listed = await (await self.client.get("/kettle/")).json()
            seen = next(k for k in listed["data"] if k["id"] == kettle_id)
            assert (seen["probe_at"], seen["info_sensor"], seen["capacity"]) == ("tun_outlet", "s2", None)
            resp = await self.client.put(path="/kettle/%s/vessel" % kettle_id, json={"probe_at": None,
                                                                                     "info_sensor": ""})
            seen = await resp.json()
            assert (seen["probe_at"], seen["info_sensor"]) == (None, None)
        finally:
            await self.client.delete(path="/kettle/%s" % kettle_id)

    async def test_put_kettle_swaps_the_probes_and_refuses_one_probe_as_both(self):
        resp = await self.client.post(path="/kettle/", json={"name": "Swap", "type": "CustomKettleLogic",
                                                             "sensor": "s1", "info_sensor": "s2"})
        made = await resp.json()
        kettle_id = made["id"]
        try:
            assert (made["sensor"], made["info_sensor"], made["probe_at"]) == ("s1", "s2", None)
            resp = await self.client.put(path="/kettle/%s" % kettle_id, json=dict(
                made, sensor="s2", info_sensor="s1", probe_at="tun_outlet"))
            assert resp.status == 200
            seen = await resp.json()
            assert (seen["sensor"], seen["info_sensor"], seen["probe_at"]) == ("s2", "s1", "tun_outlet")
            resp = await self.client.put(path="/kettle/%s" % kettle_id, json=dict(seen, info_sensor="s2"))
            assert resp.status == 400
            assert (await resp.json())["error"] == "info_sensor_is_control"
            # a page that doesn't know info_sensor, choosing the info-only probe as the kettle's own
            resp = await self.client.put(path="/kettle/%s" % kettle_id, json={"name": "Swap", "sensor": "s1",
                                                                              "props": {}})
            seen = await resp.json()
            assert (seen["sensor"], seen["info_sensor"], seen["probe_at"]) == ("s1", None, "tun_outlet")
            resp = await self.client.post(path="/kettle/", json={"name": "Both", "sensor": "s1", "info_sensor": "s1"})
            assert resp.status == 400
        finally:
            await self.client.delete(path="/kettle/%s" % kettle_id)
