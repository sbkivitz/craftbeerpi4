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
Where BrewStart heats without a time (1.3.0.post18), the import says the step heats when it starts; and once, every
BrewStart in the book has its time cleared and every MashIn still saying an old built-in malt question says today's,
after another dated copy, said once with how many recipes changed.
Nothing changes on a brewery that isn't a HERMS, with the setting No, or for a recipe that doesn't mash in the mash
tun.
"""

import asyncio
import datetime
import json
import os
import types
from unittest import mock

import pytest
import yaml

from cbpi.api.dataclasses import NotificationType, Props, Step, StepState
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


class NoTimeBrewStart(FakeBrewStart):
    """BrewStart 1.3.0.post18 on: with no time, it heats as soon as its step starts."""
    HEATS_WITHOUT_A_TIME = True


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
    """config, its kettles and steps, and a Recipe Book in `root`. `no_time`: BrewStart heats without a time, as from
    1.3.0.post18."""

    def __init__(self, root, kettles=None, logics=LOGICS, brewstart=FakeBrewStart, no_time=False, **settings):
        self.root = root
        (root / "recipes").mkdir(exist_ok=True)
        values = {"TEMP_UNIT": "F", "MASH_TUN": "mt", "BoilKettle": "bk", "GRAIN_ABSORPTION": 0.12,
                  "steps_mashin": "MashInStep", "steps_mash": "MashStep"}
        values.update(settings)
        self.values = values
        if no_time and brewstart is FakeBrewStart:
            brewstart = NoTimeBrewStart
        form = [{"label": "Timing", "options": ["Start at", "Ready by"]}]
        self.cbpi = types.SimpleNamespace(
            config=types.SimpleNamespace(get=lambda k, d=None: values.get(k, d)),
            config_folder=types.SimpleNamespace(get_file_path=lambda name: str(root / name),
                                                get_recipe_file_by_id=lambda f: str(root / "recipes" / (f + ".yaml"))),
            kettle=types.SimpleNamespace(data=kettles if kettles is not None else rig_kettles(), types=logics),
            step=types.SimpleNamespace(profile=[], load_recipe=mock.AsyncMock(),
                                       types={"BrewStart": {"class": brewstart, "properties": form}}
                                       if brewstart else {}),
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
    assert b.cbpi.notify.call_args[0][1] == (
        "Goldilocks. Kept in your Recipe Book. Added Mash Out (168 °F, 10 min). "
        "Added Sparge (168 °F, 40 min). It starts with Heat strike water, "
        "a BrewStart on the HLT: set its time on Brew Day."
    )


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


# ------------------------------------------------------------------------- no time (BrewStart 1.3.0.post18)

NO_TIME = {"Mode": "", "StartDate": "", "StartTime": ""}
NOW_WORDS = "It starts with Heat strike water, a BrewStart on the HLT that heats when the step starts."
NEW_MALT = "The mash tun is at temperature. Add the malt."


def imported(b):
    """Goldilocks imported from BeerXML: (its answer, the recipe kept in the book, the notice's words)."""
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
    assert ok
    return answer, b.cbpi.recipe.keep_import.call_args[0][0], b.cbpi.notify.call_args[0][1]


def test_an_import_says_the_step_heats_when_it_starts(tmp_path):
    answer, kept, words = imported(Brewery(tmp_path, no_time=True))
    assert {k: answer["strike_water"][k] for k in NO_TIME} == NO_TIME and answer["strike_water"]["Timing"] == "Ready by"
    assert kept["steps"][0]["props"] == answer["strike_water"] and kept["steps"][1]["name"] == "MashIn"
    assert words == (
        "Goldilocks. Kept in your Recipe Book. Added Mash Out (168 °F, 10 min). "
        "Added Sparge (168 °F, 40 min). " + NOW_WORDS
    )


def test_an_import_and_load_write_no_day_date_or_time(tmp_path):
    b = Brewery(tmp_path, no_time=True)
    step = sws.strike_step(b.cbpi, GOLDILOCKS, mash(), sws.herms(b.cbpi))
    assert {k: step["props"][k] for k in NO_TIME} == NO_TIME and step["props"]["Timing"] == "Ready by"
    path = b.book("plain", mash(), basic={"name": "Plain", "mash_numbers": dict(GOLDILOCKS)})
    asyncio.run(RecipeController(b.cbpi).brew("plain"))
    loaded = b.cbpi.step.load_recipe.call_args[0][0]["steps"]
    assert loaded[0]["name"] == "Heat strike water" and {k: loaded[0]["props"][k] for k in NO_TIME} == NO_TIME


def test_an_import_with_an_older_brewstart_still_says_to_set_its_time(tmp_path):
    answer, _, words = imported(Brewery(tmp_path))
    assert (answer["strike_water"]["Timing"], answer["strike_water"]["Mode"]) == ("Ready by", "Tomorrow")
    assert words.endswith("a BrewStart on the HLT: set its time on Brew Day.")


def malt(words, kettle_id="mt"):
    props = {"Temp": "152", "Notification": words}
    if kettle_id is not None:
        props["Kettle"] = kettle_id
    return {"name": "MashIn", "type": "MashInStep", "status": "I", "props": props}


OLD_MALT = "Target temperature reached. Please add malt."


def start_now_book(b):
    """a: a Ready by for 06:00 tomorrow, and the old words; b: no time already, the old words and the brewer's after
    them; c: an older recipe's MashIn on the HLT with the old words; d: a blank question; e: a MashIn with no vessel,
    the brewer's words around one old sentence; f: other words that merely start alike; a broken file."""
    rest = mash()[1:]
    timed = dict(BREWSTART, props=dict(BREWSTART["props"], Timing="Ready by"))
    on_now = dict(BREWSTART, props=dict(BREWSTART["props"], Timing="Start at", **NO_TIME))
    b.book("a", [timed, malt(OLD_MALT)] + rest, mtime=1000)
    b.book("b", [on_now, malt(OLD_MALT + " Stir in the salts.")] + rest, mtime=2000)
    b.book("c", [malt(OLD_MALT, "hlt"), malt("", "mt")] + rest, mtime=3000)
    b.book("d", [on_now, malt("")] + rest, mtime=4000)
    b.book("e", [malt("Please add malt and the salts. Target temperature reached.", None)] + rest, mtime=5000)
    b.book("f", [malt("Target Temp reached. Please add malt and click next to move on.")] + rest, mtime=6000)
    (b.root / "recipes" / "broken.yaml").write_text("{not: [yaml")


def book_bytes(tmp_path):
    return {p.stem: p.read_bytes() for p in (tmp_path / "recipes").glob("*.yaml")}


def test_maltins_new_words_are_the_ones_an_import_writes_sentence_for_sentence():
    from cbpi.extension.mashstep import MashInStep

    assert sws.malt_swaps(MashInStep.MALT_WORDS) == {"Target temperature reached.": "The mash tun is at temperature.",
                                                     "Please add malt.": "Add the malt."}
    assert sws.malt_words(OLD_MALT, sws.malt_swaps(MashInStep.MALT_WORDS)) == MashInStep.MALT_WORDS == NEW_MALT


@pytest.mark.parametrize("brewery", ["herms", "not a herms", "no BrewStart installed"])
def test_the_books_times_are_cleared_once_in_one_pass_one_copy_and_one_line(tmp_path, brewery):
    """On any brewery, with its own record: here the Heat strike water fix has run already (its record there)."""
    kettles = rig_kettles()
    if brewery == "not a herms":
        kettles[0].type, kettles[0].heater = "PIDBoil", "MT_HEAT"
    b = Brewery(tmp_path, kettles=kettles, no_time=True, brewstart=None if "no BrewStart" in brewery
                else FakeBrewStart)
    (tmp_path / sws.RECORD).write_text(json.dumps({"version": 1, "added": []}))
    earlier = ["recipes-before-" + datetime.date.today().isoformat(),
               "recipes-before-heat-strike-water-" + datetime.date.today().isoformat()]
    for name in earlier:
        (tmp_path / name).mkdir()
    start_now_book(b)
    before = book_bytes(tmp_path)
    record = sws.fix_book_start_now(b.cbpi)

    day = datetime.date.today().isoformat()
    assert record["backup"] == "recipes-before-" + day + "-2", "an earlier copy of that name is never overwritten"
    assert {f: (tmp_path / record["backup"] / (f + ".yaml")).read_bytes() for f in before} == before, \
        "the copy is the book as it was, with the old words"
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("recipes-")) == sorted(earlier + [record["backup"]])
    assert [r["file"] for r in record["start_now"]] == ["a"]
    assert [r["file"] for r in record["malt_words"]] == ["a", "b", "e"] and record["unreadable"] == ["broken.yaml"]
    a, b_, e = b.read("a"), b.read("b"), b.read("e")
    assert {k: a["steps"][0]["props"][k] for k in NO_TIME} == NO_TIME and a["steps"][0]["props"]["Timing"] == "Ready by"
    assert (a["steps"][0]["props"]["Heater_Watts"], a["steps"][0]["props"]["Ready_Temp"]) == (6500, 165)
    assert a["steps"][1]["props"]["Notification"] == NEW_MALT
    assert b_["steps"][1]["props"]["Notification"] == NEW_MALT + " Stir in the salts."
    assert e["steps"][0]["props"]["Notification"] == "Please add malt and the salts. The mash tun is at temperature."
    assert a["steps"][2:] == mash()[1:] and a["basic"] == {"name": "a"}
    after = book_bytes(tmp_path)
    assert {f: after[f] == before[f] for f in "cdf"} == {"c": True, "d": True, "f": True}, \
        "a MashIn on the HLT, a blank question and other words are left as they are"
    times = {f: os.path.getmtime(tmp_path / "recipes" / (f + ".yaml")) for f in "abcdef"}
    assert [times[f] for f in "abcdef"] == [pytest.approx(1000.002), pytest.approx(2000.002), 3000, 4000,
                                           pytest.approx(5000.002), 6000]
    assert json.loads((tmp_path / sws.RECORD_START_NOW).read_text())["backup"] == record["backup"]

    said = b.cbpi.notify.call_args_list
    assert len(said) == 1
    (title, words, kind), more = said[0][0][:3], said[0][1]
    assert (title, kind, more["keep"], [x.label for x in more["action"]]) == ("Recipe Book", NotificationType.INFO,
                                                                             True, ["OK"])
    assert words == ("3 recipes changed.\n"
                     "In 1, BrewStart heats as soon as its step starts.\n"
                     "In 3, MashIn now says \"The mash tun is at temperature. Add the malt.\"\n"
                     "The book as it was is saved as recipes-before-" + day + "-2.")

    assert sws.fix_book_start_now(b.cbpi) is None
    assert book_bytes(tmp_path) == after and len(b.cbpi.notify.call_args_list) == 1
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("recipes-")) == sorted(earlier + [record["backup"]])


def test_with_no_mash_tun_known_every_maltin_is_taken_to_be_on_it(tmp_path):
    b = Brewery(tmp_path, no_time=True, MASH_TUN=None)
    b.cbpi.kettle.data = []
    b.book("c", [malt(OLD_MALT, "hlt")] + mash()[1:])
    sws.fix_book_start_now(b.cbpi)
    assert b.read("c")["steps"][0]["props"]["Notification"] == NEW_MALT


def test_a_book_with_nothing_to_change_is_recorded_and_nothing_is_said(tmp_path):
    b = Brewery(tmp_path, no_time=True)
    b.book("d", [dict(BREWSTART, props=dict(BREWSTART["props"], **NO_TIME)), malt(NEW_MALT), malt("")])
    record = sws.fix_book_start_now(b.cbpi)
    assert (record["backup"], record["start_now"], record["malt_words"]) == (None, [], [])
    assert not b.cbpi.notify.called and (tmp_path / sws.RECORD_START_NOW).exists()
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith("recipes-")] == []


def test_with_a_brewstart_that_calls_a_blank_time_an_error_the_book_waits(tmp_path):
    b = Brewery(tmp_path)
    start_now_book(b)
    before = book_bytes(tmp_path)
    assert sws.fix_book_start_now(b.cbpi) is None
    assert book_bytes(tmp_path) == before
    assert not (tmp_path / sws.RECORD_START_NOW).exists() and not b.cbpi.notify.called


def test_a_copy_that_cant_be_made_changes_nothing(tmp_path):
    b = Brewery(tmp_path, no_time=True)
    start_now_book(b)
    before = book_bytes(tmp_path)
    with mock.patch.object(sws.shutil, "copytree", side_effect=OSError("disk full")):
        assert sws.fix_book_start_now(b.cbpi) is None
    assert book_bytes(tmp_path) == before
    assert not (tmp_path / sws.RECORD_START_NOW).exists() and not b.cbpi.notify.called


def test_one_recipe_changed_is_said_in_the_singular_and_a_line_with_none_is_left_out():
    record = {"start_now": [{"file": "a"}], "malt_words": [{"file": "a"}], "backup": "recipes-before-x"}
    words = "The mash tun is at temperature. Add the malt."
    assert sws.start_now_words(record, words).split("\n") == [
        "1 recipe changed.", "In 1, BrewStart heats as soon as its step starts.",
        'In 1, MashIn now says "The mash tun is at temperature. Add the malt."',
        "The book as it was is saved as recipes-before-x."]
    assert sws.start_now_words(dict(record, start_now=[]), words).split("\n") == [
        "1 recipe changed.", 'In 1, MashIn now says "The mash tun is at temperature. Add the malt."',
        "The book as it was is saved as recipes-before-x."]
    two = dict(record, start_now=[{"file": "a"}, {"file": "b"}], malt_words=[])
    assert sws.start_now_words(two, words).split("\n") == [
        "2 recipes changed.", "In 2, BrewStart heats as soon as its step starts.",
        "The book as it was is saved as recipes-before-x."]
    assert sws.start_now_words(dict(record, start_now=[], malt_words=[]), words) is None
