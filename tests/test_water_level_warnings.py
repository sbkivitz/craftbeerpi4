"""WATER_LEVEL_WARNINGS: whether CraftBeerPi warns about liquid levels (cbpi.api.level_warnings).

- A configuration without it gets "Yes", a select of Yes and No; a saved "No" is kept on a new version, anything but
  Yes or No becomes Yes.
- Yes, the strike water helper warns of HLT water under its least (hlt_low) or under the mash water (hlt_under), in its
  state and in the answers of the commands that set the water; No, the same figures are kept with no warning at all.
- Yes, an import warns of a recipe needing more than the HLT, the mash tun or the boil kettle holds; No, the same
  recipe is imported with none of those warnings.
- Either way nothing is refused: the figures are kept and the recipe imported.

Each test of No fails on a core before the setting (4.7.7.post95).
"""

import asyncio
import types

from cbpi.api import level_warnings
from cbpi.strike import model
from tests.test_brewday_levels_setting import OPTIONS, configured
from tests.test_kettle_measures import V5, brewery
from tests.test_recipe_pages import uploader
from tests.test_strike_typed import BEERSMITH, Brewery

MASH = round(34.1 / model.L_PER_GAL, 2)


def warnings_set(strike, value):
    """The strike water helper's settings, TEMP_UNIT F with WATER_LEVEL_WARNINGS `value` (None: without it)."""
    values = {"TEMP_UNIT": "F"}
    if value is not None:
        values["WATER_LEVEL_WARNINGS"] = value
    strike.cbpi.config = types.SimpleNamespace(get=lambda key, default=None: values.get(key, default))


# ------------------------------------------------------------------ the setting

def test_a_configuration_without_it_gets_yes(tmp_path):
    added = configured(tmp_path, {"TEMP_UNIT": "F"}).added.get("WATER_LEVEL_WARNINGS")
    assert added is not None
    assert added["value"] == "Yes" and added["type"] == "select" and added["options"] == OPTIONS
    assert added["source"] == "craftbeerpi" and "liquid levels" in added["description"]


def test_a_saved_no_is_kept_on_a_new_version_and_anything_else_becomes_yes(tmp_path):
    kept = configured(tmp_path, {"TEMP_UNIT": "F", "WATER_LEVEL_WARNINGS": "No",
                                 "CONFIG_STATUS": "4.7.7.post1"}).added.get("WATER_LEVEL_WARNINGS")
    assert kept is not None and kept["value"] == "No" and kept["options"] == OPTIONS
    odd = configured(tmp_path, {"TEMP_UNIT": "F", "WATER_LEVEL_WARNINGS": "off",
                                "CONFIG_STATUS": "4.7.7.post1"}).added.get("WATER_LEVEL_WARNINGS")
    assert odd is not None and odd["value"] == "Yes"


def test_only_no_turns_them_off():
    def on(values):
        return level_warnings.on(types.SimpleNamespace(
            config=types.SimpleNamespace(get=lambda key, default=None: values.get(key, default))))

    assert on({}) and on({"WATER_LEVEL_WARNINGS": "Yes"}) and on({"WATER_LEVEL_WARNINGS": ""})
    assert not on({"WATER_LEVEL_WARNINGS": "No"})
    assert level_warnings.on(types.SimpleNamespace()), "no settings to read: they are said, as before the setting"


# ------------------------------------------------------------------ the strike water helper

def test_hlt_water_under_its_least_warns_with_yes_and_not_with_no(tmp_path, monkeypatch):
    b = Brewery(tmp_path, monkeypatch, numbers=BEERSMITH, hlt=dict(capacity=20.0))
    b.state()
    warnings_set(b.strike, "Yes")
    out = b.send("set_water", vol=11.0)
    assert (out["warning"]["what"], out["strike"]["warnings"]) == ("hlt_low", ["hlt_low"])
    assert out["warning"]["says"] == "Leaves %.1f gal in the HLT, under its 3.0 gal minimum." % (11.0 - MASH)
    warnings_set(b.strike, "No")
    out = b.send("set_water", vol=10.5)
    assert (out["applied"]["to"], b.profile[0].props["Volume"]) == (10.5, 10.5), "the figure is kept"
    assert (out["warning"], out["strike"]["warnings"]) == (None, [])
    assert b.state()["warnings"] == []
    warnings_set(b.strike, None)
    assert b.state()["warnings"] == ["hlt_low"], "a CraftBeerPi without the setting warns, as before it"


def test_hlt_water_under_the_mash_water_warns_with_yes_and_not_with_no(tmp_path, monkeypatch):
    b = Brewery(tmp_path, monkeypatch, numbers=BEERSMITH, hlt=dict(capacity=20.0))
    b.state()
    warnings_set(b.strike, "No")
    out = b.send("set_water", vol=8.5)
    assert out["applied"]["to"] == 8.5 and b.profile[0].props["Volume"] == 8.5, "the figure is kept"
    st = out["strike"]
    assert (out["warning"], st["warnings"], st["miss"]) == (None, [], "vol"), "nothing said; no forecast, as with Yes"
    warnings_set(b.strike, "Yes")
    out = b.send("set_water", vol=8.5)
    assert (out["warning"]["says"], out["strike"]["warnings"]) == ("Less than the 9.0 gal of mash water.", ["hlt_under"])


def test_mash_water_leaving_the_hlt_low_warns_with_yes_and_not_with_no(tmp_path, monkeypatch):
    b = Brewery(tmp_path, monkeypatch, step_kg=9.072, volume=20, hlt=dict(capacity=20.0))
    b.state()
    warnings_set(b.strike, "No")
    for water in (20.0, 21.0):
        out = b.send("set_recipe", strike_vol=water)
        assert (out["strike"]["recipe"]["strike_vol"], out["warning"], out["strike"]["warnings"]) == (water, None, [])
    warnings_set(b.strike, "Yes")
    out = b.send("set_recipe", strike_vol=20.0)
    assert (out["warning"]["what"], out["strike"]["warnings"]) == ("hlt_low", ["hlt_low"])


# ------------------------------------------------------------------ the import

def test_a_recipe_needing_more_than_each_vessel_holds_warns_with_yes_and_not_with_no():
    upload = brewery(mt=10, hlt=20, bk=20)
    values = {"TEMP_UNIT": "F", "GRAIN_ABSORPTION": 0.12, "MASH_TUN": "mt", "BoilKettle": "bk"}
    upload.cbpi.config = types.SimpleNamespace(get=lambda k, d=None: values.get(k, d))
    values["WATER_LEVEL_WARNINGS"] = "Yes"
    assert [title for title, _ in upload.too_full(V5)] == [
        "More than the HLT holds", "More than the Mash Tun holds", "More than the Boil Kettle holds"]
    values["WATER_LEVEL_WARNINGS"] = "No"
    assert upload.too_full(V5) == []


def test_with_no_the_import_keeps_the_recipe_without_those_warnings():
    upload, cbpi = uploader(held=())
    known = brewery(mt=10, hlt=20, bk=20)
    values = {"TEMP_UNIT": "F", "GRAIN_ABSORPTION": 0.12, "MASH_TUN": "mt", "BoilKettle": "bk",
              "WATER_LEVEL_WARNINGS": "No"}
    cbpi.config.get.side_effect = lambda k, d=None: values.get(k, d)
    cbpi.kettle = known.cbpi.kettle
    read = upload.xml_recipe_creation

    async def v5(recipe_id):
        await read(recipe_id)
        upload._staged["mash_numbers"] = dict(V5)

    upload.xml_recipe_creation = v5
    ok, answer = asyncio.run(upload.import_recipe("xml", "1"))
    assert ok is True and answer["file"] == "book-1", "imported all the same"
    assert answer["warnings"] == []
    assert not [c for c in cbpi.notify.call_args_list if str(c.args[0]).startswith("More than")]
