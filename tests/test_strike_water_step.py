"""Heat strike water: on a HERMS, a BrewStart first in every recipe (cbpi/controller/strike_water_step.py).

A recipe file never has a step that heats the strike water: BeerSmith's BeerXML, Kleiner Brauhelfer, MMuM and
Brewfather give only the mash steps, and the import makes the first one a MashIn on the mash tun. On a HERMS the mash
tun is heated through the HLT, so the strike water has to be heated in the HLT and moved first. So on a HERMS brewery
(the rig's: the Mash Tun PID_HERMS with its HLT_Sensor and the HLT's element, no HLT_Kettle), with AddStrikeWaterStep
not No:
- every import puts "Heat strike water", a BrewStart, first, filled in as the recipe pages fill a new one: the newest
  BrewStart's HLT, watts and Campden choice, BeerSmith's strike, the recipe's HLT water and the least the HLT keeps,
  no time; with no BrewStart's watts for the HLT, the HLT element's power in the strike water box's plant file
  (config/strike_plant.json), else none;
- LOAD puts one first in the brew steps of a recipe without one, and never a second: a BrewStart, or a MashIn on the
  HLT, is one; the book's copy is left as it is;
- once, the Recipe Book's recipes without one get one, after a dated copy of the book is kept beside it, recorded so
  it never runs twice.
Nothing changes on a brewery that isn't a HERMS, with the setting No, or for a recipe that doesn't mash in the mash
tun.
"""

import asyncio
import json
import os
import types
from unittest import mock

import pytest
import yaml

from cbpi.api.dataclasses import Props, Step, StepState
from cbpi.controller import strike_water_step as sws
from cbpi.controller.recipe_controller import RecipeController
from cbpi.controller.upload_controller import UploadController

GAL_L = 3.785411784
# Craftbeerpi Goldilocks Pale Ale's figures, as its BeerXML import keeps them.
GOLDILOCKS = {"grain_kg": 9.525432, "infuse_l": 32.687031, "boil_l": 46.213835, "top_up_kettle_l": 0.0,
              "lauter_dead_l": 0.0, "infuse_temp_c": 73.1667, "rest_c": 66.6667}


class FakeBrewStart:
    """BrewStart 1.3.0 on: it heats its kettle itself (change_target)."""

    async def change_target(self, **kwargs):
        pass


class OldBrewStart:
    """A BrewStart before 1.3.0, which only hands over at its time."""


def kettle(id, name, type, heater, sensor, props=None, **more):
    return types.SimpleNamespace(id=id, name=name, type=type, heater=heater, sensor=sensor, agitator=None,
                                 props=Props(props or {}), capacity=more.get("capacity"),
                                 min_water=more.get("min_water"))


def rig_kettles():
    """The rig's three kettles (rig/2026-10-10.md): the Mash Tun PID_HERMS with the HLT's probe as its HLT_Sensor and
    the HLT's element, no HLT_Kettle; the HLT PIDBoil, still holding PIDAutoTune's HLT_Sensor; the boil kettle."""
    return [kettle("mt", "Mash Tun", "PID_HERMS", "HLT_HEAT", "mt-probe", {"HLT_Sensor": "hlt-probe", "P": 2},
                   capacity=20),
            kettle("hlt", "HLT", "PIDBoil", "HLT_HEAT", "hlt-probe", {"HLT_Sensor": "hlt-probe", "P": 15},
                   capacity=20, min_water=2),
            kettle("bk", "Boil Kettle", "BoilPower", "BK_HEAT", "bk-probe", capacity=20)]


LOGICS = {"PID_HERMS": {"properties": [{"label": "HLT_Sensor"}, {"label": "P"}]},
          "PIDBoil": {"properties": [{"label": "P"}]}, "BoilPower": {"properties": []}}


class Brewery:
    """config, its kettles and steps, and a Recipe Book in `root`."""

    def __init__(self, root, kettles=None, logics=LOGICS, brewstart=FakeBrewStart, **settings):
        self.root = root
        (root / "recipes").mkdir(exist_ok=True)
        values = {"TEMP_UNIT": "F", "MASH_TUN": "mt", "BoilKettle": "bk", "GRAIN_ABSORPTION": 0.12,
                  "steps_mashin": "MashInStep", "steps_mash": "MashStep"}
        values.update(settings)
        self.values = values
        self.cbpi = types.SimpleNamespace(
            config=types.SimpleNamespace(get=lambda k, d=None: values.get(k, d)),
            config_folder=types.SimpleNamespace(get_file_path=lambda name: str(root / name),
                                                get_recipe_file_by_id=lambda f: str(root / "recipes" / (f + ".yaml"))),
            kettle=types.SimpleNamespace(data=kettles if kettles is not None else rig_kettles(), types=logics),
            step=types.SimpleNamespace(profile=[], load_recipe=mock.AsyncMock(),
                                       types={"BrewStart": {"class": brewstart}} if brewstart else {}),
            figures=None, notify=mock.Mock())

    def book(self, file_id, steps, basic=None, mtime=None):
        path = self.root / "recipes" / (file_id + ".yaml")
        path.write_text(yaml.dump({"basic": dict(basic or {"name": file_id}), "steps": steps}))
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def read(self, file_id):
        return yaml.safe_load((self.root / "recipes" / (file_id + ".yaml")).read_text())


def mash(kettle_id="mt"):
    return [{"name": "MashIn", "type": "MashInStep", "status": "I", "props": {"Kettle": kettle_id, "Temp": "152"}},
            {"name": "Saccharification", "type": "MashStep", "status": "I",
             "props": {"Kettle": kettle_id, "Temp": "152", "Timer": "60"}},
            {"name": "Boil", "type": "BoilStep", "status": "I", "props": {"Kettle": "bk", "Timer": "60"}}]


BREWSTART = {"name": "BrewStart", "type": "BrewStart", "status": "I",
             "props": {"Heat_Kettle": "hlt", "Heater_Watts": 6500, "Campden_Reminder": "Yes", "Ready_Temp": 165,
                       "Volume": 20, "StartTime": "06:00", "Mode": "Tomorrow"}}


# -------------------------------------------------------------------------------------------- the HERMS brewery

def test_the_rigs_configuration_is_a_herms_and_its_hlt_is_found(tmp_path):
    b = Brewery(tmp_path)
    mt, hlt = sws.herms(b.cbpi)
    assert (mt.id, hlt.id) == ("mt", "hlt")


def test_a_herms_logic_whose_plugin_isnt_loaded_is_known_by_its_name_or_the_shared_element(tmp_path):
    kettles = rig_kettles()
    kettles[0].heater = "COIL_SSR"
    assert sws.herms(Brewery(tmp_path, kettles=kettles, logics={}).cbpi) is not None
    kettles = rig_kettles()
    kettles[0].type = "MyMashLogic"
    assert sws.herms(Brewery(tmp_path, kettles=kettles, logics={}).cbpi) is not None


@pytest.mark.parametrize("change", ["own element", "no hlt"])
def test_a_mash_tun_that_heats_itself_or_no_hlt_is_not_a_herms(tmp_path, change):
    kettles = rig_kettles()
    if change == "own element":
        kettles[0].type, kettles[0].heater = "PIDBoil", "MT_HEAT"
    else:
        del kettles[1]
        kettles[0].props = Props({})
    assert sws.herms(Brewery(tmp_path, kettles=kettles).cbpi) is None


def test_a_brewery_it_cant_read_is_no_herms_and_nothing_raises(tmp_path):
    assert sws.herms(mock.Mock()) is None
    assert sws.needs_one(mock.Mock(), mash()) is None
    assert sws.for_brew(mock.Mock(), {"basic": {}, "steps": mash()}) is None


# --------------------------------------------------------------------------------------------- the step itself

def test_the_step_is_filled_in_as_a_new_brewstart_is(tmp_path):
    b = Brewery(tmp_path)
    b.book("older", [dict(BREWSTART)] + mash(), mtime=1000)
    step = sws.strike_step(b.cbpi, GOLDILOCKS, mash(), sws.herms(b.cbpi))
    # 12.21 gal before the boil, 21 lb x 0.12 gal/lb the grain keeps, the HLT's least water 2 gal
    water = 46.213835 / GAL_L + 9.525432 / 0.45359237 * 0.12 + 2
    assert step["name"] == "Heat strike water" and step["type"] == "BrewStart" and step["status"] == "I"
    assert step["props"] == {"Timing": "Ready by", "Mode": "Tomorrow", "StartDate": "", "StartTime": "",
                             "Heat_Kettle": "hlt", "Ready_Temp": 163.7, "Volume": round(water, 1),
                             "Volume_Unit": "gal", "Grain_Temp": "", "Heater_Watts": 6500.0,
                             "Campden_Reminder": "Yes", "NotifyBefore": ""}


def test_with_no_brewstart_anywhere_the_brewerys_hlt_no_watts_and_the_mashins_rest(tmp_path):
    b = Brewery(tmp_path)
    step = sws.strike_step(b.cbpi, None, mash(), sws.herms(b.cbpi))
    assert {k: step["props"][k] for k in ("Heat_Kettle", "Heater_Watts", "Campden_Reminder", "Ready_Temp", "Volume",
                                          "Volume_Unit")} == {"Heat_Kettle": "hlt", "Heater_Watts": "",
                                                              "Campden_Reminder": "No", "Ready_Temp": 152.0,
                                                              "Volume": "", "Volume_Unit": "gal"}


def test_without_the_recipes_water_the_newest_brewed_brews(tmp_path):
    b = Brewery(tmp_path)
    b.cbpi.figures = types.SimpleNamespace(known_brews=lambda: (
        [{"start": 100, "name": "Old", "cells": {"hlt": {"volume": 18.0}}},
         {"start": 300, "name": "No heating kept", "cells": {"hlt": {"none": "no_logs"}}},
         {"start": 200, "name": "Rye Pale Ale", "cells": {"hlt": {"volume": 21.26}}}], {"vol_unit": "gal"}))
    step = sws.strike_step(b.cbpi, {"infuse_temp_c": 73.1667}, mash(), sws.herms(b.cbpi))
    assert (step["props"]["Volume"], step["props"]["Volume_Unit"]) == (21.3, "gal")


def test_the_brew_steps_brewstart_is_newer_than_the_books_and_one_on_the_mash_tun_isnt_copied(tmp_path):
    b = Brewery(tmp_path)
    b.book("newest", [dict(BREWSTART)] + mash())
    b.cbpi.step.profile = [Step("x", "BrewStart", type="BrewStart", status=StepState.INITIAL,
                                props=Props({"Heat_Kettle": "mt", "Heater_Watts": 5500, "Campden_Reminder": "No"}))]
    step = sws.strike_step(b.cbpi, None, mash(), sws.herms(b.cbpi))
    assert (step["props"]["Heat_Kettle"], step["props"]["Heater_Watts"]) == ("hlt", "")


def plant(root, watts=5346.0):
    """The strike water box's plant file, as StrikeController writes it from the strike model's HLT."""
    (root / "strike_plant.json").write_text(json.dumps({"probe": "coil", "hlt": {"c": 1.0, "watts": watts}}))


@pytest.mark.parametrize("before", ["no BrewStart", "the HLT's, blank", "the HLT's, 0", "on the mash tun"])
def test_with_no_brewstarts_watts_for_the_hlt_its_element_from_the_strike_water_box(tmp_path, before):
    b = Brewery(tmp_path)
    plant(tmp_path)
    if before != "no BrewStart":
        b.book("older", [{"name": "BrewStart", "type": "BrewStart", "status": "I", "props": {
            "Heat_Kettle": "mt" if before == "on the mash tun" else "hlt",
            "Heater_Watts": "0" if before.endswith("0") else "", "Campden_Reminder": "Yes"}}] + mash())
    step = sws.strike_step(b.cbpi, None, mash(), sws.herms(b.cbpi))
    assert (step["props"]["Heat_Kettle"], step["props"]["Heater_Watts"]) == ("hlt", 5346.0)


@pytest.mark.parametrize("file", ["missing", "unreadable", "no hlt", "watts 0", "watts not a number"])
def test_without_the_strike_water_boxs_figure_the_watts_stay_blank(tmp_path, file):
    b = Brewery(tmp_path)
    if file == "unreadable":
        (tmp_path / "strike_plant.json").write_text("{not json")
    elif file == "no hlt":
        (tmp_path / "strike_plant.json").write_text(json.dumps({"probe": "coil"}))
    elif file != "missing":
        plant(tmp_path, 0 if file == "watts 0" else "lots")
    step = sws.strike_step(b.cbpi, None, mash(), sws.herms(b.cbpi))
    assert step["props"]["Heater_Watts"] == ""
    assert sorted(p.name for p in tmp_path.iterdir()) == ["recipes"] + (["strike_plant.json"] if file != "missing"
                                                                         else [])


def test_a_brewstarts_own_watts_and_another_kettles_brewstart_are_not_replaced(tmp_path):
    b = Brewery(tmp_path)
    plant(tmp_path)
    b.book("hlt-own", [dict(BREWSTART)] + mash(), mtime=1000)
    assert sws.strike_step(b.cbpi, None, mash(), sws.herms(b.cbpi))["props"]["Heater_Watts"] == 6500.0
    b.book("on-the-boil-kettle", [{"name": "BrewStart", "type": "BrewStart", "status": "I",
                                   "props": {"Heat_Kettle": "bk", "Heater_Watts": ""}}] + mash(), mtime=2000)
    step = sws.strike_step(b.cbpi, None, mash(), sws.herms(b.cbpi))
    assert (step["props"]["Heat_Kettle"], step["props"]["Heater_Watts"]) == ("bk", "")


@pytest.mark.parametrize("way", ["import", "LOAD", "the Recipe Book once"])
def test_every_way_the_step_is_added_takes_the_hlts_element_from_the_strike_water_box(tmp_path, way):
    b = Brewery(tmp_path)
    plant(tmp_path)
    if way == "import":
        steps, step = sws.for_import(b.cbpi, mash(), GOLDILOCKS, "Goldilocks")
        props = steps[0]["props"]
    elif way == "LOAD":
        b.book("plain", mash(), basic={"name": "Plain", "mash_numbers": dict(GOLDILOCKS)})
        asyncio.run(RecipeController(b.cbpi).brew("plain"))
        props = b.cbpi.step.load_recipe.call_args[0][0]["steps"][0]["props"]
    else:
        b.book("plain", mash(), basic={"name": "Plain", "mash_numbers": dict(GOLDILOCKS)})
        record = sws.fix_book(b.cbpi)
        props = b.read("plain")["steps"][0]["props"]
        assert record["added"][0]["props"]["Heater_Watts"] == 5346.0
    assert (props["Heat_Kettle"], props["Heater_Watts"], props["Ready_Temp"]) == ("hlt", 5346.0, 163.7)


# ------------------------------------------------------------------------------------------------------- import

def test_an_import_on_a_herms_starts_with_the_step_and_says_so(tmp_path):
    b = Brewery(tmp_path)
    upload = UploadController(b.cbpi)
    b.cbpi.upload = upload
    b.cbpi.recipe = types.SimpleNamespace(keep_import=mock.AsyncMock(return_value=("book-1", False)))
    upload.get_config_values = mock.Mock()
    upload._import_problem = mock.Mock(return_value=None)

    async def read(recipe_id):
        upload._staged = {"name": "Goldilocks", "steps": [dict(s, status_text="") for s in mash()],
                          "mash_numbers": dict(GOLDILOCKS)}

    upload.xml_recipe_creation = read
    ok, answer = asyncio.run(upload.import_recipe("xml", "1"))
    kept = b.cbpi.recipe.keep_import.call_args[0][0]
    assert ok and [s["name"] for s in kept["steps"]][:2] == ["Heat strike water", "MashIn"]
    assert kept["steps"][0] == {"name": "Heat strike water", "type": "BrewStart", "status": "I",
                                "props": answer["strike_water"]}
    assert b.cbpi.notify.call_args[0][1] == ("Goldilocks. Kept in your Recipe Book. It starts with Heat strike water, "
                                             "a BrewStart on the HLT: set its time on Brew Day.")


@pytest.mark.parametrize("why", ["not a herms", "setting No", "old BrewStart", "no BrewStart", "extract"])
def test_an_import_is_as_it_was_where_the_step_doesnt_belong(tmp_path, why):
    kettles = rig_kettles()
    if why == "not a herms":
        kettles[0].type, kettles[0].heater = "PIDBoil", "MT_HEAT"
    b = Brewery(tmp_path, kettles=kettles, brewstart={"old BrewStart": OldBrewStart, "no BrewStart": None}.get(
        why, FakeBrewStart), **({"AddStrikeWaterStep": "No"} if why == "setting No" else {}))
    steps = mash()[2:] if why == "extract" else mash()
    assert sws.for_import(b.cbpi, steps, GOLDILOCKS) == (steps, None)


# --------------------------------------------------------------------------------------------------------- LOAD

def test_load_puts_the_step_first_for_this_brew_and_leaves_the_book_as_it_is(tmp_path):
    b = Brewery(tmp_path)
    path = b.book("plain", mash(), basic={"name": "Plain", "mash_numbers": dict(GOLDILOCKS)})
    before = path.read_bytes()
    asyncio.run(RecipeController(b.cbpi).brew("plain"))
    loaded = b.cbpi.step.load_recipe.call_args[0][0]["steps"]
    assert [s["name"] for s in loaded] == ["Heat strike water", "MashIn", "Saccharification", "Boil"]
    assert loaded[0]["props"]["Mode"] in ("Today", "Tomorrow") and loaded[0]["props"]["StartTime"] == ""
    assert path.read_bytes() == before


@pytest.mark.parametrize("first", [BREWSTART, {"name": "Strike", "type": "MashInStep", "status": "I",
                                               "props": {"Kettle": "hlt", "Temp": 165}}],
                         ids=["a BrewStart", "a MashIn on the HLT"])
def test_load_never_adds_a_second(tmp_path, first):
    b = Brewery(tmp_path)
    b.book("has-one", [dict(first)] + mash())
    asyncio.run(RecipeController(b.cbpi).brew("has-one"))
    loaded = b.cbpi.step.load_recipe.call_args[0][0]["steps"]
    assert [s["name"] for s in loaded] == [first["name"], "MashIn", "Saccharification", "Boil"]


def test_load_of_another_brewerys_recipe_adds_nothing(tmp_path):
    b = Brewery(tmp_path)
    b.book("theirs", mash(kettle_id="someone-elses-tun"))
    asyncio.run(RecipeController(b.cbpi).brew("theirs"))
    assert [s["name"] for s in b.cbpi.step.load_recipe.call_args[0][0]["steps"]] == ["MashIn", "Saccharification",
                                                                                     "Boil"]


# ------------------------------------------------------------------------------------------- the Recipe Book, once

def test_the_book_gets_the_step_once_after_a_dated_copy_and_keeps_its_order(tmp_path):
    b = Brewery(tmp_path)
    b.book("a-old", mash(), basic={"name": "Old", "imported_from": "BeerXML"}, mtime=1000)
    b.book("b-has", [dict(BREWSTART)] + mash(), mtime=2000)
    b.book("c-extract", mash()[2:], mtime=3000)
    b.book("d-new", mash(), basic={"name": "New", "mash_numbers": dict(GOLDILOCKS)}, mtime=4000)
    (tmp_path / "recipes" / "broken.yaml").write_text("{not: [yaml")
    record = sws.fix_book(b.cbpi)

    backup = tmp_path / record["backup"]
    assert record["backup"].startswith("recipes-before-heat-strike-water-") and backup.is_dir()
    assert yaml.safe_load((backup / "a-old.yaml").read_text())["steps"] == mash()
    assert [a["file"] for a in record["added"]] == ["a-old", "d-new"]
    assert ([h["file"] for h in record["had_one"]], [n["file"] for n in record["no_mash_here"]],
            record["unreadable"]) == (["b-has"], ["c-extract"], ["broken.yaml"])
    old, new = b.read("a-old"), b.read("d-new")
    assert [s["name"] for s in old["steps"]] == ["Heat strike water", "MashIn", "Saccharification", "Boil"]
    assert old["basic"] == {"name": "Old", "imported_from": "BeerXML"}
    assert (new["steps"][0]["props"]["Heater_Watts"], new["steps"][0]["props"]["Ready_Temp"]) == (6500, 163.7)
    assert b.read("b-has")["steps"][0] == BREWSTART and b.read("c-extract")["steps"] == mash()[2:]
    times = {f: os.path.getmtime(tmp_path / "recipes" / (f + ".yaml")) for f in ("a-old", "b-has", "c-extract", "d-new")}
    assert times["a-old"] == pytest.approx(1000.002) and times["d-new"] == pytest.approx(4000.002)
    assert sorted(times, key=times.get) == ["a-old", "b-has", "c-extract", "d-new"]
    assert json.loads((tmp_path / sws.RECORD).read_text())["added"][0]["file"] == "a-old"

    again = (tmp_path / "recipes" / "a-old.yaml").read_bytes()
    assert sws.fix_book(b.cbpi) is None
    assert (tmp_path / "recipes" / "a-old.yaml").read_bytes() == again
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("recipes-")) == [record["backup"]]


def test_the_book_run_again_after_its_record_is_lost_adds_no_second_step(tmp_path):
    b = Brewery(tmp_path)
    b.book("a", mash())
    first = sws.fix_book(b.cbpi)
    os.remove(tmp_path / sws.RECORD)
    second = sws.fix_book(b.cbpi)
    assert [a["file"] for a in first["added"]] == ["a"] and second["added"] == [] and second["backup"] is None
    assert [s["name"] for s in b.read("a")["steps"]].count("Heat strike water") == 1


@pytest.mark.parametrize("why", ["not a herms", "setting No"])
def test_the_book_is_left_alone_and_nothing_recorded_where_the_step_doesnt_belong(tmp_path, why):
    kettles = rig_kettles()
    if why == "not a herms":
        kettles[0].type, kettles[0].heater = "PIDBoil", "MT_HEAT"
    b = Brewery(tmp_path, kettles=kettles, **({"AddStrikeWaterStep": "No"} if why == "setting No" else {}))
    b.book("a", mash())
    assert sws.fix_book(b.cbpi) is None
    assert b.read("a")["steps"] == mash() and not (tmp_path / sws.RECORD).exists()
    assert [p.name for p in tmp_path.iterdir()] == ["recipes"]


def test_a_copy_that_cant_be_made_changes_nothing(tmp_path):
    b = Brewery(tmp_path)
    b.book("a", mash())
    with mock.patch.object(sws.shutil, "copytree", side_effect=OSError("disk full")):
        assert sws.fix_book(b.cbpi) is None
    assert b.read("a")["steps"] == mash() and not (tmp_path / sws.RECORD).exists()
