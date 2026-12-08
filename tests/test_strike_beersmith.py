"""BeerSmith's strike temperature drives BrewStart and MashIn.

BeerSmith's strike already pays for warming a cold tun's steel ("Adjust Temp for Equip"). BrewStart heats the HLT to
it, and the recipe's dough-in MashIn on the mash tun then heats the moved water only to that strike less BeerSmith's
allowance for the steel the water warms (cbpi.api.strike.dough_in_temperature: the part of the steel BeerSmith counted
that the water wets) and asks for the malt once the probe reads it, to a probe's step, so that steel isn't paid for
twice. The strike water helper says which strike is in use and where it came from (the state's strike), takes the
brewer's own (set) and BeerSmith's again (beersmith) until the malt is asked for, moving only MashIn's pre-heat once
the water has moved, and gives CraftBeerPi's forecast as a check (the state's check) that says so only more than 2 F
off the rest and never blocks anything. An UPDATE import moves a BrewStart's Ready_Temp that still holds BeerSmith's
old strike, and only that. The LOG says a mash water or grain weight changed in the strike water card's words,
wherever it was changed. Each test fails on 4.7.7.post94; those of the pre-heat's figure, the malt question, the
check's 2 F and its planner short of the rest on post95 too. The check on the grain (the state's grain_check) is
BeerSmith's own strike sum with the grain at the boil kettle's probe: it says so only where the grain puts the mash
more than 2 F under the rest or 0.5 F over it (the HERMS heats and never cools), offers the strike for this grain
(ADJUST STRIKE TO, do "adjust", tagged "adjusted" with the grain it was for) before the water moves, and takes no notice
of the forecast; those tests fail on post97, and those of the 0.5 F over on post98.
"""

import asyncio
import json
import math
import sys
import types
import xml.etree.ElementTree as ET
from unittest import mock

import pytest
import yaml

from cbpi.api import strike as bs
from cbpi.api.dataclasses import Props, Step, StepState
from cbpi.controller.recipe_controller import RecipeController
from cbpi.controller.strike_controller import StrikeController, StrikeRefused
from cbpi.controller.upload_controller import UploadController
from cbpi.extension.mashstep import MashInStep
from cbpi.strike import model

# Test Recipe v6c and v6 as BeerSmith exports them: 20 lb of grain at 72 F, a 33 lb stainless tun at 72 F, the 152 F
# rest; v6c with 78.04 qt of mash water (157.7 F), v6 with 28.04 qt (165.3 F).
V6C = {"grain_kg": 9.07184, "grain_temp_c": 22.2222, "infuse_l": 73.853384, "for_grain_l": 70.97688,
       "infuse_temp_c": 69.8333, "tun_cal_g_c": 0.12, "tun_kg": 14.968536, "tun_temp_c": 22.2222, "rest_c": 66.6667,
       "equip_adjust": True, "lacks": []}
V6 = dict(V6C, infuse_l=26.535737, for_grain_l=23.65896, infuse_temp_c=74.0556)


def beerxml(infuse_temp="157.7 F", step_temp="66.6666667", shown="78.04 qt", amount="70.9768800", adjust="TRUE"):
    return ET.fromstring("""<RECIPES><RECIPE><NAME>Craftbeerpi Test Recipe v6c</NAME>
<FERMENTABLES><FERMENTABLE><NAME>Pale</NAME><TYPE>Grain</TYPE><AMOUNT>9.0718474</AMOUNT></FERMENTABLE></FERMENTABLES>
<MASH><NAME>Single Infusion</NAME><GRAIN_TEMP>22.2222222</GRAIN_TEMP><TUN_TEMP>22.2222222</TUN_TEMP>
<EQUIP_ADJUST>{adjust}</EQUIP_ADJUST><TUN_WEIGHT>528.0</TUN_WEIGHT><TUN_SPECIFIC_HEAT>0.12</TUN_SPECIFIC_HEAT>
<DISPLAY_TUN_WEIGHT>33 lbs</DISPLAY_TUN_WEIGHT><MASH_STEPS>
<MASH_STEP><NAME>Saccharification</NAME><TYPE>Infusion</TYPE><STEP_TEMP>{step_temp}</STEP_TEMP>
<INFUSE_TEMP>{infuse_temp}</INFUSE_TEMP><INFUSE_AMOUNT>{amount}</INFUSE_AMOUNT>
<DISPLAY_INFUSE_AMT>{shown}</DISPLAY_INFUSE_AMT></MASH_STEP>
<MASH_STEP><NAME>Mash Out</NAME><TYPE>Temperature</TYPE><STEP_TEMP>75.5555556</STEP_TEMP>
<INFUSE_AMOUNT>0.0</INFUSE_AMOUNT></MASH_STEP></MASH_STEPS></MASH></RECIPE></RECIPES>""".format(
        infuse_temp=infuse_temp, step_temp=step_temp, shown=shown, amount=amount, adjust=adjust)).find("RECIPE")


# ------------------------------------------------------------------------------------------------- the import

def test_the_import_keeps_the_first_rest_and_adjust_temp_for_equip():
    upload = UploadController.__new__(UploadController)
    found = upload.getMashNumbers(beerxml())
    assert found["rest_c"] == pytest.approx(66.6667, abs=1e-4) and found["equip_adjust"] is True
    assert round(found["infuse_temp_c"] * 1.8 + 32, 1) == 157.7
    v6 = upload.getMashNumbers(beerxml(infuse_temp="165.3 F", shown="28.04 qt", amount="23.65896", adjust="FALSE"))
    assert v6["rest_c"] == pytest.approx(66.6667, abs=1e-4) and v6["equip_adjust"] is False


# ------------------------------------------------------------------------------------------- what MashIn heats to

# Craftbeerpi Goldilocks Pale Ale: 21 lb of grain, 8.64 gal of mash water (34.54 qt, the HERMS loop's 0.76 gal
# included), BeerSmith's 163.7 F for the 152 F rest, the same tun.
GOLDILOCKS = dict(V6C, grain_kg=9.525432, infuse_l=32.687031, for_grain_l=29.8102896, infuse_temp_c=73.1667)


@pytest.mark.parametrize("numbers, rest, unit, strike, expected", [
    (V6C, 152.0, "F", 157.7, 155.8),
    (V6, 152.0, "F", 165.3, 162.9),
    (GOLDILOCKS, 152.0, "F", 163.7, 161.3),
    (V6C, 66.6667, "C", 69.8, 68.7),
], ids=["v6c", "v6", "goldilocks", "v6c-celsius"])
def test_mashin_heats_to_beersmiths_strike_less_its_allowance_for_the_steel_the_water_warms(numbers, rest, unit, strike,
                                                                                          expected):
    assert bs.dough_in_temperature(strike, numbers, unit, rest) == expected


def grain_only(numbers):
    """BeerSmith's own sum for the water and the grain, without its tun: R + c G (R - Tg) / W, for the 152 F rest."""
    return 152.0 + bs.BEERSMITH_MALT_HEAT * numbers["grain_kg"] * (152.0 - 72.0) / numbers["infuse_l"]


def test_where_beersmith_counted_the_whole_tun_the_pre_heat_is_its_own_sum_without_its_tun():
    # v6c's 19.5 gal fills the tun: BeerSmith counted all of it, and the moved water warms all of it. To the 0.1 F
    # BeerSmith shows its strike to, and MashIn's own rounding to 0.1.
    assert bs.dough_in_temperature(157.7, V6C, "F", 152.0) == pytest.approx(grain_only(V6C), abs=0.1)


@pytest.mark.parametrize("numbers, strike", [(V6, 165.3), (GOLDILOCKS, 163.7)], ids=["v6", "goldilocks"])
def test_a_part_filled_tun_keeps_the_allowance_for_the_band_the_grain_lifts_the_mash_over(numbers, strike):
    # BeerSmith's own fill of the 20 gal (2560 fl oz) tun: the mash fills 1.25 (W + 0.625 G) / V of it, the water alone
    # 1.25 W / V (W in fl oz, G in oz). The pre-heat is the grain's sum and the allowance for the steel in between,
    # which the moved water hasn't warmed.
    w_floz, g_oz = numbers["infuse_l"] / 0.0295735295625, numbers["grain_kg"] / 0.028349523125
    mash, water = 1.25 * (w_floz + 0.625 * g_oz) / 2560, 1.25 * w_floz / 2560
    band = (mash - water) * numbers["tun_kg"] * numbers["tun_cal_g_c"] * (152.0 - 72.0) / numbers["infuse_l"]
    assert bs.dough_in_temperature(strike, numbers, "F", 152.0) == pytest.approx(grain_only(numbers) + band, abs=0.1)
    assert grain_only(numbers) + 0.3 < bs.dough_in_temperature(strike, numbers, "F", 152.0) < strike - 2.0


def test_the_steel_counted_is_worked_out_from_beersmiths_figures_not_the_whole_tun():
    whole = V6C["tun_kg"] * V6C["tun_cal_g_c"]
    assert bs.steel_counted(V6C) == pytest.approx(whole, abs=1e-6)       # 19.5 gal fills the tun: all of it
    assert bs.steel_counted(V6) == pytest.approx(0.964, abs=0.002)       # 7 gal: 54 % of it
    assert bs.dough_in_temperature(165.3, V6, "F", 152.0) > 165.3 - whole * 80.0 / 26.535737


def test_with_adjust_temp_for_equip_off_mashin_heats_to_the_strike():
    off = dict(V6C, equip_adjust=False)
    assert bs.steel_counted(off) == 0.0
    assert bs.dough_in_temperature(157.7, off, "F", 152.0) == 157.7


def test_a_degree_on_the_strike_moves_the_pre_heat_a_degree():
    moved = bs.dough_in_temperature(167.7, V6C, "F", 152.0) - bs.dough_in_temperature(157.7, V6C, "F", 152.0)
    assert moved == pytest.approx(10.0, abs=0.1)


def test_the_brewers_changed_mash_water_keeps_beersmiths_own_for_the_steel():
    typed = dict(V6C, infuse_l=60.0, typed=["water"], beersmith={"infuse_l": V6C["infuse_l"]})
    assert bs.steel_counted(typed) == pytest.approx(bs.steel_counted(V6C))
    assert bs.dough_in_temperature(157.7, typed, "F", 152.0) == round(157.7 - bs.steel_counted(V6C) * 80.0 / 60, 1)


@pytest.mark.parametrize("strike, rest, unit, expected", [
    (140.0, 152.0, "F", 152.0),          # never under the rest
    (200.0, 140.0, "F", 167.0),          # at most 27 F over it
    (200.0, 160.0, "F", 179.6),          # never over 179.6 F
    (95.0, 60.0, "C", 75.0),             # 15 C over the rest
    (95.0, 70.0, "C", 82.0),             # 82 C
])
def test_the_pre_heat_keeps_within_mashins_limits(strike, rest, unit, expected):
    numbers = dict(V6C, equip_adjust=False)
    assert bs.dough_in_temperature(strike, numbers, unit, rest) == expected


@pytest.mark.parametrize("numbers, strike, rest, water, tun", [
    ({k: v for k, v in V6C.items() if k != "rest_c"}, 157.7, 152.0, None, None),    # imported before rest_c
    ({k: v for k, v in V6C.items() if k != "grain_temp_c"}, 157.7, 152.0, None, None),
    ({k: v for k, v in V6C.items() if k != "infuse_l"}, 157.7, 152.0, None, None),
    (V6C, None, 152.0, None, None),
    (V6C, 157.7, None, None, None),
    ({"grain_kg": 9.07, "infuse_l": 30.0}, 140.0, 126.0, None, None),             # no BeerSmith strike, no tun
], ids=["no-rest_c", "no-grain-temp", "no-water", "no-strike", "no-rest", "no-tun"])
def test_a_figure_missing_gives_no_pre_heat(numbers, strike, rest, water, tun):
    assert bs.dough_in_temperature(strike, numbers, "F", rest, water_l=water, tun=tun) is None


def test_without_beersmiths_strike_a_typed_one_less_the_whole_tuns_allowance():
    numbers = {"grain_kg": 9.07, "infuse_l": 30.0, "lacks": ["infuse_temp"]}
    assert bs.dough_in_temperature(140.0, numbers, "F", 126.0, tun=(1.8, 68.0)) == round(140 - 1.8 * (126 - 68) / 30, 1)
    assert bs.dough_in_temperature(140.0, numbers, "F", 126.0, tun=(1.8, 130.0)) == 140.0    # a tun over the rest


# ------------------------------------------------------------------------------------------------ the dough-in MashIn

class FakeKettle:
    def __init__(self):
        self.id, self.name, self.target_temp, self.instance = "mt", "Mash Tun", 0, None


class FakeTimer:
    is_running = False

    async def stop(self):
        pass


def mashin(props, preheat=None, unit="F", grain_temp=60.0):
    step = object.__new__(MashInStep)
    kettle = FakeKettle()
    notes = []
    step.cbpi = types.SimpleNamespace(
        notify=lambda title, message, type=None, action=None: notes.append(message),
        kettle=types.SimpleNamespace(find_by_id=lambda _id: kettle, set_target_temp=mock.AsyncMock()),
        step=types.SimpleNamespace(save=mock.AsyncMock()),
        config=types.SimpleNamespace(get=lambda key, default=None: unit if key == "TEMP_UNIT" else default))
    if preheat is not None:
        step.cbpi.strike = types.SimpleNamespace(preheat_for=mock.Mock(return_value=preheat))
    step.id, step.name, step.props = "mi", "MashIn", dict(props)
    step.notes = notes
    step.get_sensor_value = lambda _id: {"value": grain_temp}
    step.get_config_value = lambda key, default: unit if key == "TEMP_UNIT" else default
    step.timer = FakeTimer()
    step.summary, step.running = "", True
    step._stall_prompt, step._stall_anchor_value, step._stall_anchor_at, step._stall_reported = None, None, 0.0, False
    step.setAutoMode = mock.AsyncMock()
    step.push_update = mock.AsyncMock()
    return step


MASHIN = {"Temp": 152, "Kettle": "mt", "Sensor": "mt-probe", "AutoMode": "Yes"}


def test_with_beersmiths_figures_mashin_heats_to_its_pre_heat_then_the_rest_once_it_asks():
    step = mashin(MASHIN, preheat=155.7)
    asyncio.run(step.on_start())
    assert step.kettle.target_temp == 155.7 and step.strike_temp == 155.7
    step.cbpi.strike.preheat_for.assert_called_with("mi")
    asyncio.run(step.on_timer_done(step.timer))
    assert step.kettle.target_temp == 152


def test_without_a_pre_heat_mashin_heats_to_its_temp():
    step = mashin(MASHIN)
    asyncio.run(step.on_start())
    assert step.kettle.target_temp == 152


def test_a_mashin_on_the_hlt_as_the_strike_water_step_heats_to_the_strike_less_the_cut():
    hlt = dict(MASHIN, Temp=163.7, Kettle="hlt")
    step = mashin(hlt)
    cut = {"step": "mi", "value": 3.6, "heat_to": 160.1}
    step.cbpi.strike = types.SimpleNamespace(preheat_for=mock.Mock(return_value=None), cut=mock.Mock(return_value=cut))
    asyncio.run(step.on_start())
    assert step.kettle.target_temp == 160.1 and step.strike_temp == 160.1 and step.rest_temp == 163.7
    assert step._water_ready(159.7, step.strike_temp) is True and step._water_ready(159.5, step.strike_temp) is False
    # USE on it: its Temp is the new strike, and it heats to that less its cut.
    cut.update(value=4.7, heat_to=162.5)
    asyncio.run(step.change_target(167.2))
    assert step.props["Temp"] == 167.2 and step.strike_temp == 162.5
    step.cbpi.kettle.set_target_temp.assert_awaited_with(step.kettle.id, 162.5)
    # Another step's cut, or none, leaves it at its Temp.
    for other in ({"step": "bs", "heat_to": 160.1}, None):
        step = mashin(hlt)
        step.cbpi.strike = types.SimpleNamespace(preheat_for=mock.Mock(return_value=None),
                                                 cut=mock.Mock(return_value=other))
        asyncio.run(step.on_start())
        assert step.kettle.target_temp == 163.7


def test_with_beersmiths_figures_the_grain_sensor_adds_no_second_rise():
    own = dict(MASHIN, Grain_Kg=9.07, Mash_Water=73.85, Grain_Sensor="room")
    alone = mashin(own)
    asyncio.run(alone.on_start())
    assert alone.kettle.target_temp > 152.5 and alone.notes        # its own strike, as before
    step = mashin(own, preheat=155.7)
    asyncio.run(step.on_start())
    assert step.kettle.target_temp == 155.7 and not step.notes


def test_a_pre_heat_past_mashins_limits_is_held_to_them():
    step = mashin(MASHIN, preheat=200.0)
    asyncio.run(step.on_start())
    assert step.kettle.target_temp == 179.0


@pytest.mark.parametrize("unit, rest, preheat, reading, ready", [
    ("F", 152, 160.9, 160.4, False),         # CraftBeerPi's usual 0.5 F under: not for a pre-heat
    ("F", 152, 160.9, 160.79, True),         # one DS18B20 step under it
    ("F", 152, 160.9, 160.78, False),
    ("C", 66.7, 71.6, 71.54, True),
    ("C", 66.7, 71.6, 71.53, False),
    ("F", 152, None, 151.6, True),           # heating to the rest: within 0.5 F, as before
    ("F", 152, 152.0, 151.6, True),          # a pre-heat held at the rest is the rest
], ids=["f-half-under", "f-one-step", "f-under-a-step", "c-one-step", "c-under-a-step", "rest", "pre-heat-at-rest"])
def test_mashin_asks_for_the_malt_once_the_probe_reads_its_pre_heat(unit, rest, preheat, reading, ready):
    step = mashin(dict(MASHIN, Temp=rest), preheat=preheat, unit=unit)
    asyncio.run(step.on_start())
    assert step._water_ready(reading, step.strike_temp) is ready


def test_set_preheat_while_heating_moves_only_the_target():
    step = mashin(MASHIN, preheat=155.7)
    asyncio.run(step.on_start())
    assert asyncio.run(step.set_preheat(156.6)) is True
    assert step.strike_temp == 156.6 and step.props["Temp"] == 152 and step.rest_temp == 152
    step.cbpi.kettle.set_target_temp.assert_awaited_with("mt", 156.6)
    step.setAutoMode.assert_awaited_once_with(True)            # switched on at the start, by on_start only


def test_set_preheat_does_nothing_once_the_malt_is_asked_for():
    step = mashin(MASHIN, preheat=155.7)
    asyncio.run(step.on_start())
    asyncio.run(step.on_timer_done(step.timer))
    assert asyncio.run(step.set_preheat(158.0)) is False
    assert step.kettle.target_temp == 152


def test_ending_the_pre_heat_where_the_water_is_asks_for_the_malt_at_the_next_reading():
    # ADD THE MALT NOW: set_preheat(None) puts the target at the rest, which water 0.4 F short of 155.7 F is over.
    step = mashin(MASHIN, preheat=155.7)
    asyncio.run(step.on_start())
    assert step._water_ready(155.3, step.strike_temp) is False
    assert asyncio.run(step.set_preheat(None)) is True
    assert step.strike_temp == 152 and step._preheating is False
    step.cbpi.kettle.set_target_temp.assert_awaited_with("mt", 152)
    assert step._water_ready(155.3, step.strike_temp) is True


def test_a_pre_heat_stalled_short_says_so_and_switches_nothing(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("cbpi.extension.mashstep.clock.now", lambda: now[0])
    step = mashin(MASHIN, preheat=155.7)
    asyncio.run(step.on_start())
    calls = (step.cbpi.kettle.set_target_temp.await_count, step.setAutoMode.await_count)
    for minute in range(11):
        now[0] = 1000.0 + 60 * minute
        step._watch_preheat(155.3 + 0.001 * minute, 155.7)
    assert step.preheat_stall == {"short": 0.4, "min": 10}
    assert (step.cbpi.kettle.set_target_temp.await_count, step.setAutoMode.await_count) == calls
    assert step.kettle.target_temp == 155.7 and not step.notes
    step._watch_preheat(155.5, 155.7)                          # climbing again
    assert step.preheat_stall is None
    step._watch_preheat(153.0, 155.7)                          # further off: the stall watch's, not this
    assert step.preheat_stall is None


# --------------------------------------------------------------------------------------------- the strike in use

class Folder:
    def __init__(self, root):
        self.root = root

    def get_file_path(self, name):
        return str(self.root / name)

    def get_recipe_file_by_id(self, name):
        return str(self.root / "recipes" / "{}.yaml".format(name))


class Herms:
    OUTER_LOOP_RATIO = 4

    @staticmethod
    def blank_defaults(unit):
        return {}


HERMS_MODULE = types.ModuleType("strike_bs_test_pid_herms")
HERMS_MODULE.PIDArduino = object
Herms.__module__ = HERMS_MODULE.__name__


class BrewStart:
    HEATING_PROP = "_brewstart_heating"

    def __init__(self, props):
        self.props, self.heating, self.calls = props, False, []

    async def change_target(self, temp):
        self.calls.append(temp)
        self.props["Ready_Temp"] = temp
        return False

    def forget_wait(self):
        return False


def kettle(kettle_id, name, logic, sensor, heater, props=None):
    return types.SimpleNamespace(id=kettle_id, name=name, type=logic, sensor=sensor, heater=heater, agitator=None,
                                 props=Props(props or {}), target_temp=0, instance=None)


def brew(tmp_path, monkeypatch, numbers=V6C, ready=157.7, bs_status=StepState.ACTIVE, mi_status=StepState.INITIAL,
         mi_props=None, room=None):
    """v6c's brew steps on a HERMS: BrewStart on the HLT, MashIn on the mash tun, the rest. With `room`, the boil
    kettle's probe reads it, so the forecast has every number (the worker is a stand-in that is never sent to)."""
    monkeypatch.setitem(sys.modules, HERMS_MODULE.__name__, HERMS_MODULE)
    kettles = [kettle("hlt", "HLT", "Hysteresis", "hlt-probe", "hlt-heater"),
               kettle("mt", "Mash Tun", "PID_HERMS", "mt-probe", "hlt-heater", {"HLT_Kettle": "hlt"}),
               kettle("bk", "Boil Kettle", "BoilPower", "bk-probe" if room else None, "bk-heater")]
    probe = types.SimpleNamespace(instance=object(), props=Props({}))
    props = Props({"Timing": "Start at", "Heat_Kettle": "hlt", "Ready_Temp": ready, "Volume": 22})
    start = Step("bs", "BrewStart", type="BrewStart", status=bs_status, props=props)
    start.instance = BrewStart(props)
    mi = Step("mi", "MashIn", type="MashInStep", status=mi_status,
              props=Props(dict({"Kettle": "mt", "Temp": 152}, **(mi_props or {}))))
    mi.instance = types.SimpleNamespace(set_preheat=mock.AsyncMock(return_value=True), _waiting_for_malt=False,
                                        preheat_stall=None)
    rest = Step("r1", "Saccharification", type="MashStep", status=StepState.INITIAL,
                props=Props({"Kettle": "mt", "Temp": 152}))
    cbpi = types.SimpleNamespace(
        config=types.SimpleNamespace(get=lambda key, default=None: {"TEMP_UNIT": "F"}.get(key, default)),
        config_folder=Folder(tmp_path),
        step=types.SimpleNamespace(profile=[start, mi, rest], save=mock.AsyncMock(),
                                   basic_data={"name": "Craftbeerpi Test Recipe v6c", "mash_numbers": dict(numbers)}),
        kettle=types.SimpleNamespace(data=kettles, set_target_temp=mock.AsyncMock(),
                                     types={"PID_HERMS": {"class": Herms, "properties": [{"label": "HLT_Sensor"}]}}),
        sensor=types.SimpleNamespace(
            find_by_id=lambda sensor_id: probe if room and sensor_id == "bk-probe" else None,
            get_sensor_value=lambda sensor_id: {"value": room, "age": 1.0, "max_age": 60.0} if room else None))
    helper = StrikeController(cbpi, watch=False)
    helper.client, helper.fitter = mock.Mock(), mock.Mock()
    return helper


def strike_of(helper):
    return helper.get_state(helper.update())["strike"]


def send(helper, **body):
    return asyncio.run(helper.strike(dict(body, steps=["bs", "mi", "r1"])))


def refused(helper, **body):
    with pytest.raises(StrikeRefused) as caught:
        send(helper, **body)
    return caught.value


def test_the_strike_in_use_is_beersmiths_and_mashin_heats_to_less(tmp_path, monkeypatch):
    # MashIn's pre-heat is BeerSmith's strike less its allowance for the steel, 155.8 F, less the cut (0.5 F).
    found = strike_of(brew(tmp_path, monkeypatch))
    assert (found["value"], found["from"], found["beersmith"], found["mashin"]) == (157.7, "beersmith", 157.7, 155.3)
    assert found["asked"] is False and found["stall"] is None and found["stale"] is False
    assert found["range"] == [152.0, 179.0]
    assert found["balance"]["steel"] == pytest.approx(1.796, abs=0.001) and found["balance"]["tun"] == 72.0
    assert found["balance"]["preheat"] == "allowance"
    helper = brew(tmp_path, monkeypatch)
    assert helper.strike_in_use() == {"value": 157.7, "from": "beersmith"}
    assert helper.preheat_for("mi") == 155.3 and helper.preheat_for("r1") is None


@pytest.mark.parametrize("numbers, left, sparge", [(V6, 14.99, 11.99), (V6C, 2.49, -0.51)], ids=["v6", "v6c-none"])
def test_the_sparge_water_is_what_the_mash_water_leaves_less_the_hlts_least(tmp_path, monkeypatch, numbers, left,
                                                                            sparge):
    # BrewStart's 22 gal; the HLT has no figures of its own, so it keeps a cautious 3 gal. left stays the water the
    # HLT holds after the move; sparge is what the sparge can use, under 0 none.
    inputs = brew(tmp_path, monkeypatch, numbers=numbers).get_state()["inputs"]
    assert (inputs["vol"], inputs["left"], inputs["least"], inputs["sparge"]) == (22.0, left, 3.0, sparge)

@pytest.mark.parametrize("numbers, ready, label", [
    (V6C, 159.0, "yours"),
    ({"grain_kg": 9.07, "infuse_l": 30.0, "lacks": ["infuse_temp"]}, 152.0, "rest"),
    ({"grain_kg": 9.07, "infuse_l": 30.0, "lacks": ["infuse_temp"]}, 156.0, "yours"),
    (V6C, 152.0, "yours"),                                    # an old book BrewStart at the rest
], ids=["yours", "rest", "yours-without-beersmith", "rest-with-beersmith"])
def test_where_the_strike_comes_from(tmp_path, monkeypatch, numbers, ready, label):
    assert strike_of(brew(tmp_path, monkeypatch, numbers=numbers, ready=ready))["from"] == label


def test_without_beersmiths_figures_mashin_heats_to_its_temp(tmp_path, monkeypatch):
    found = strike_of(brew(tmp_path, monkeypatch, numbers={"grain_kg": 9.07, "infuse_l": 30.0, "lacks": []},
                           ready=152.0))
    assert found["mashin"] is None and found["beersmith"] is None


def test_use_written_is_the_checks(tmp_path, monkeypatch):
    helper = brew(tmp_path, monkeypatch)
    look = helper.update()
    asyncio.run(helper._apply_strike(look, "use", 159.4))
    assert strike_of(helper)["from"] == "check"
    send(helper, do="set", temp=159.4)
    assert strike_of(helper)["from"] == "yours"


def test_set_and_beersmith_write_brewstarts_ready_temp_before_the_move(tmp_path, monkeypatch):
    helper = brew(tmp_path, monkeypatch)
    out = send(helper, do="set", temp=159.0)
    start = helper.cbpi.step.profile[0]
    assert start.props["Ready_Temp"] == 159.0 and start.instance.calls == [159.0]
    assert out["applied"]["to"] == 159.0 and out["applied"]["from"] == 157.7
    assert out["applied"]["mashin"] == out["strike"]["strike"]["mashin"] > 155.8
    assert out["strike"]["strike"]["from"] == "yours"
    out = send(helper, do="beersmith")
    assert start.props["Ready_Temp"] == 157.7 and out["strike"]["strike"]["from"] == "beersmith"
    assert out["applied"]["mashin"] == 155.3


def test_set_outside_the_range_is_refused_and_changes_nothing(tmp_path, monkeypatch):
    helper = brew(tmp_path, monkeypatch)
    for temp in (150.0, 181.0):
        out = refused(helper, do="set", temp=temp)
        assert (out.status, out.error, out.more.get("low"), out.more.get("high")) == (400, "out_of_range", 152.0,
                                                                                       179.0)
    assert helper.cbpi.step.profile[0].props["Ready_Temp"] == 157.7


def test_after_the_move_a_new_strike_moves_only_mashins_pre_heat(tmp_path, monkeypatch):
    helper = brew(tmp_path, monkeypatch, bs_status=StepState.DONE, mi_status=StepState.ACTIVE)
    out = send(helper, do="set", temp=160.0)
    start, mi = helper.cbpi.step.profile[0], helper.cbpi.step.profile[1]
    assert start.props["Ready_Temp"] == 157.7 and start.instance.calls == []
    helper.cbpi.kettle.set_target_temp.assert_not_awaited()
    # 160 F less its cut, 0.65 x 8 x 2.49 / 22 = 0.59, up to 0.6.
    pre = bs.dough_in_temperature(159.4, V6C, "F", 152.0)
    mi.instance.set_preheat.assert_awaited_once_with(pre)
    assert out["applied"]["changed"] == ["mashin"] and out["applied"]["mashin"] == pre
    assert out["strike"]["strike"]["value"] == 160.0 and out["strike"]["strike"]["from"] == "yours"
    assert helper.preheat_for("mi") == pre
    send(helper, do="beersmith")
    mi.instance.set_preheat.assert_awaited_with(155.3)
    assert strike_of(helper)["from"] == "beersmith"


def test_once_the_malt_is_asked_for_the_strike_is_refused(tmp_path, monkeypatch):
    helper = brew(tmp_path, monkeypatch, bs_status=StepState.DONE, mi_status=StepState.ACTIVE,
                  mi_props={"_waiting_for_malt": True})
    assert strike_of(helper)["asked"] is True
    for body in (dict(do="set", temp=160.0), dict(do="beersmith")):
        out = refused(helper, **body)
        assert (out.status, out.error) == (409, "asked") and out.more["strike"]["strike"]["asked"] is True
    helper.cbpi.step.profile[1].instance.set_preheat.assert_not_awaited()


def test_a_stalled_pre_heat_is_in_the_state(tmp_path, monkeypatch):
    helper = brew(tmp_path, monkeypatch, bs_status=StepState.DONE, mi_status=StepState.ACTIVE)
    helper.cbpi.step.profile[1].instance.preheat_stall = {"short": 0.4, "min": 12}
    assert strike_of(helper)["stall"] == {"short": 0.4, "min": 12}


def test_the_log_says_the_mash_water_and_grain_weight_in_the_cards_words(tmp_path, monkeypatch, caplog):
    # Brew Day's card changes BeerSmith's figures with edit, as the recipe editor does: the LOG line says what changed,
    # never "in the recipe editor".
    helper = brew(tmp_path, monkeypatch)
    ids = ["bs", "mi", "r1"]
    with caplog.at_level("INFO", logger="cbpi.controller.strike_controller"):
        asyncio.run(helper.set_recipe({"strike_vol": 7.0, "edit": True, "steps": ids}))
        asyncio.run(helper.set_recipe({"back": ["strike_vol"], "steps": ids}))
        asyncio.run(helper.set_recipe({"grain": 18.0, "edit": True, "steps": ids}))
    said = [r.getMessage() for r in caplog.records if r.getMessage().startswith(("Mash water", "Grain weight"))]
    assert said == ["Mash water set to 7.00 gal, was 19.51 gal", "Mash water back to BeerSmith's 19.51 gal",
                    "Grain weight set to 18.0 lb, was 20.0 lb"]


def answered(helper, level, lands, strike="157.7"):
    """The worker's answer for the numbers now, as the helper keeps it: USE 156.1 F, the check's strike `level`, and
    the central case landing at `lands` with the strike in use."""
    look = helper.update()
    forecast = {"strike": float(strike), "searched": False, "peak": 152.1, "reads": 156.0, "lo": [], "hi": [],
                "lands": lands}
    helper.job = None
    helper.answer = dict(plan="p1", at=0.0, took=1.0, runs=10, rule="no worse", use=156.1, use_f=156.1, far=False,
                         rest_peak=None, forecasts={strike: forecast}, levers=None, levers_status="ready", unit="F",
                         level=level, numbers=dict(look.numbers, key=look.key), _job={}, _cases={})
    return helper


@pytest.mark.parametrize("lands, note, use", [(149.9, True, 159.4), (150.4, False, None), (153.2, False, None),
                                              (154.1, True, 159.4)], ids=["low", "within-low", "within-high", "high"])
def test_the_check_says_so_only_over_two_degrees(tmp_path, monkeypatch, lands, note, use):
    helper = answered(brew(tmp_path, monkeypatch, room=72.0), 159.4, lands)
    check = helper.get_state(helper.update())["check"]
    assert check == {"landing": lands, "note": note, "within": 2.0, "use": use}


def test_the_checks_strike_is_taken_by_use_and_tagged_check(tmp_path, monkeypatch):
    helper = answered(brew(tmp_path, monkeypatch, room=72.0), 159.4, 149.6)
    out = send(helper, do="use", temp=159.4, plan="p1")
    assert helper.cbpi.step.profile[0].props["Ready_Temp"] == 159.4 and out["strike"]["strike"]["from"] == "check"


def test_the_check_offers_nothing_after_the_move(tmp_path, monkeypatch):
    helper = brew(tmp_path, monkeypatch, bs_status=StepState.DONE, mi_status=StepState.ACTIVE, room=72.0)
    check = answered(helper, 159.4, 149.6).get_state(helper.update())["check"]
    assert check["note"] is True and check["use"] is None


def goldilocks(tmp_path, monkeypatch, garage, ready=163.7, **kw):
    """Craftbeerpi Goldilocks Pale Ale (21 lb at 72 F, 8.64 gal, BeerSmith's 163.7 F) with the boil kettle's probe,
    the grain's, at `garage`."""
    return brew(tmp_path, monkeypatch, numbers=GOLDILOCKS, ready=ready, room=garage, **kw)


def test_the_strike_for_the_grain_is_beersmiths_sum_with_the_probes_grain():
    # BeerSmith's own sum, the grain at 40 F in place of its 72 F: 163.7 + 0.38 x 9.525 kg / 32.687 L x 32 F. In
    # qt/lb that is 0.182 / r, r 1.65.
    g = bs.grain_sum(GOLDILOCKS, "F", 152.0)
    assert g.strike(72.0) == pytest.approx(163.7, abs=0.01) and g.grain_for(163.7) == pytest.approx(72.0, abs=0.1)
    assert g.strike(40.0) == pytest.approx(163.7 + 0.38 * 9.525432 / 32.687031 * 32, abs=0.01)
    assert g.per * (32.687031 / 0.946352946) / (9.525432 / 0.45359237) == pytest.approx(0.182, abs=0.001)
    c = bs.grain_sum(GOLDILOCKS, "C", 66.6667)
    assert c.strike(22.2222) == pytest.approx(73.1667, abs=0.01) and c.per == pytest.approx(g.per)
    # BeerSmith's balance lands the mash c G (Tg - Tg_s) / (W + c G + Cs) off the rest: 3.1 F under at 40 F.
    assert g.miss(163.7, 40.0) == pytest.approx(-3.09, abs=0.01)


@pytest.mark.parametrize("garage, note, use, landing, way", [(72.0, False, None, 152.0, None),
                                                            (60.0, False, None, 150.8, "under"),
                                                            (40.0, True, 167.2, 148.9, "under"),
                                                            (77.0, False, None, 152.5, "over"),
                                                            (78.0, True, 163.0, 152.6, "over"),
                                                            (96.0, True, 161.0, 154.3, "over")],
                         ids=["as-beersmith", "cool", "cold", "warm-within", "warm", "hot"])
def test_the_grain_check_says_so_only_over_two_degrees(tmp_path, monkeypatch, garage, note, use, landing, way):
    check = goldilocks(tmp_path, monkeypatch, garage).get_state()["grain_check"]
    # 2 F under, but only 0.5 F over: the HERMS heats and never cools, so a mash over its rest stays there. 78 F grain
    # lands the mash 0.6 F over, far less than 60 F grain lands it under, and only it is said.
    assert {k: v for k, v in check.items() if k != "heated_landing"} == dict(
                         by="grain", misses=[], grain=garage, recipe_grain=72.0, allows=72.0, way=way,
                         against="recipe", landing=landing, miss=round(landing - 152.0, 1), note=note,
                         within={"under": 2.0, "over": 0.5}, adjust=use, adjusted_for=None)


def test_the_forecast_never_moves_the_grain_check(tmp_path, monkeypatch):
    # The rig's mash probe at the coil's outlet once had the forecast's landing 2.4 F low for Goldilocks: the check is
    # BeerSmith's sum, whatever the forecast says.
    helper = answered(goldilocks(tmp_path, monkeypatch, 72.0), 166.0, 149.6, strike="163.7")
    check = helper.get_state(helper.update())["grain_check"]
    assert (check["landing"], check["note"], check["adjust"]) == (152.0, False, None)


def test_a_strike_typed_a_little_hot_is_said_once_the_mash_would_land_half_a_degree_over(tmp_path, monkeypatch):
    # 164.5 F typed allows for grain at 64.8 F: with 72 F grain the mash lands 0.7 F over, said with the strike for it,
    # BeerSmith's 163.7 F; 163.9 F lands it 0.2 F over, quiet.
    check = goldilocks(tmp_path, monkeypatch, 72.0, ready=164.5).get_state()["grain_check"]
    assert (check["way"], check["against"], check["miss"], check["note"], check["adjust"]) == (
        "over", "strike", 0.7, True, 163.7)
    check = goldilocks(tmp_path, monkeypatch, 72.0, ready=163.9).get_state()["grain_check"]
    assert (check["way"], check["miss"], check["note"], check["adjust"]) == ("over", 0.2, False, None)


def test_a_strike_not_beersmiths_is_checked_against_the_grain_it_allows_for(tmp_path, monkeypatch):
    # 170 F typed allows for grain at 15.1 F, so 60 F grain lands the mash 4.3 F over: warmer than the strike allows
    # for, and the strike for 60 F grain is BeerSmith's sum's, 165.0 F.
    check = goldilocks(tmp_path, monkeypatch, 60.0, ready=170.0).get_state()["grain_check"]
    assert (check["allows"], check["against"], check["miss"], check["note"], check["adjust"]) == (
        15.1, "strike", 4.3, True, 165.0)
    # Without BeerSmith's figures the strike at the rest allows for grain at the rest: 60 F grain is far colder.
    helper = brew(tmp_path, monkeypatch, numbers={"grain_kg": 9.07, "infuse_l": 30.0, "lacks": ["infuse_temp"]},
                  ready=152.0, room=60.0)
    check = helper.get_state()["grain_check"]
    assert (check["recipe_grain"], check["allows"], check["against"], check["note"], check["adjust"]) == (
        None, 152.0, "strike", True, 162.6)


def test_the_grain_check_says_what_it_lacks_in_order(tmp_path, monkeypatch):
    # Nothing but the steps: no rest, no mash water or grain weight, no strike, and no reading from the boil kettle.
    helper = brew(tmp_path, monkeypatch, numbers={"lacks": list(StrikeController.ALL_LACKS)}, ready="",
                  mi_props={"Temp": ""})
    check = helper.get_state()["grain_check"]
    assert check["misses"] == ["strike", "rest", "mash_water", "grain_weight", "probe"]
    assert (check["grain"], check["recipe_grain"], check["note"], check["adjust"], check["landing"], check["way"]) == (
        None, None, False, None, None, None)
    # Goldilocks with the boil kettle's probe reading what no room has, and with no reading at all.
    state = goldilocks(tmp_path, monkeypatch, 150.0).get_state()
    check = state["grain_check"]
    assert check["misses"] == ["room"] and "room" in state["misses"]
    assert (check["grain"], check["recipe_grain"], check["note"], check["adjust"]) == (None, 72.0, False, None)
    assert goldilocks(tmp_path, monkeypatch, None).get_state()["grain_check"]["misses"] == ["probe"]


def test_adjust_sets_the_strike_for_the_grain_tagged_adjusted_with_the_grain(tmp_path, monkeypatch, caplog):
    helper = goldilocks(tmp_path, monkeypatch, 40.0)
    with caplog.at_level("INFO", logger="cbpi.controller.strike_controller"):
        out = send(helper, do="adjust", temp=167.2, grain=40.0)
    start = helper.cbpi.step.profile[0]
    assert start.props["Ready_Temp"] == 167.2 and start.instance.calls == [167.2]
    assert out["applied"]["do"] == "adjust" and out["applied"]["to"] == 167.2 and out["applied"]["from"] == 163.7
    assert "Strike adjusted to 167.2 °F for 40.0 °F grain, was 163.7 °F" in [r.getMessage() for r in caplog.records]
    assert out["strike"]["strike"]["from"] == "adjusted"
    check = out["strike"]["grain_check"]
    assert (check["note"], check["adjust"], check["adjusted_for"], check["against"]) == (False, None, 40.0, "strike")
    # The grain warming since, the strike adjusted for 40 F grain still holds within 2 F.
    helper.cbpi.sensor.get_sensor_value = lambda sensor_id: {"value": 45.0, "age": 1.0, "max_age": 60.0}
    check = helper.get_state(helper.update())["grain_check"]
    assert (check["grain"], check["note"], check["adjusted_for"]) == (45.0, False, 40.0)
    # BACK TO and BeerSmith's again forget the grain it was for.
    send(helper, do="beersmith")
    check = helper.get_state(helper.update())["grain_check"]
    assert check["adjusted_for"] is None and strike_of(helper)["from"] == "beersmith"


def test_adjust_for_figures_that_moved_or_once_the_water_has_moved_is_refused(tmp_path, monkeypatch):
    helper = goldilocks(tmp_path, monkeypatch, 40.0)
    out = refused(helper, do="adjust", temp=166.0, grain=40.0)
    assert (out.status, out.error, out.more["to"]) == (409, "adjust_changed", 167.2)
    assert (refused(helper, do="adjust", temp=167.2).status, refused(helper, do="adjust", temp=167.2, grain=130.0)
            .status) == (400, 400)
    assert helper.cbpi.step.profile[0].props["Ready_Temp"] == 163.7
    helper = goldilocks(tmp_path, monkeypatch, 40.0, bs_status=StepState.DONE, mi_status=StepState.ACTIVE)
    assert (refused(helper, do="adjust", temp=167.2, grain=40.0).error) == "moved"


def test_the_grain_check_offers_nothing_after_the_move(tmp_path, monkeypatch):
    helper = goldilocks(tmp_path, monkeypatch, 40.0, bs_status=StepState.DONE, mi_status=StepState.ACTIVE)
    check = helper.get_state(helper.update())["grain_check"]
    assert check["note"] is True and check["adjust"] is None


def goldilocks_on_brew_day(tmp_path, monkeypatch, garage, hlt=17.7, mash_tun=None, **kw):
    """Goldilocks with 17.7 gal in the HLT, ADD BREWSTART's (12.21 gal before the boil, 2.52 gal the grain keeps and
    the HLT's 3 gal), and the mash tun's probe at `mash_tun`."""
    helper = goldilocks(tmp_path, monkeypatch, garage, **kw)
    helper.cbpi.step.profile[0].props["Volume"] = hlt
    readings = {"bk-probe": garage, "mt-probe": mash_tun}
    helper.cbpi.sensor.get_sensor_value = lambda sensor_id: None if readings.get(sensor_id) is None else {
        "value": readings[sensor_id], "age": 1.0, "max_age": 60.0}
    return helper


def test_the_strike_water_is_heated_under_the_strike_so_the_hlts_leftover_brings_the_mash_up_to_the_rest(
        tmp_path, monkeypatch):
    # 0.65 x (S - R) x (V - M) / V: 0.65 x (163.7 - 152) x (17.7 - 8.635) / 17.7 = 3.895, up to 3.9; heated to 159.8.
    helper = goldilocks_on_brew_day(tmp_path, monkeypatch, 60.0)
    state = helper.get_state()
    assert state["cut"] == dict(value=3.9, heat_to=159.8, unit="F", vol_unit="gal", hlt=17.7, mash=8.64, strike=163.7,
                                rest=152.0, share=0.512, per=0.3329, step="bs")
    assert helper.cut() == state["cut"]
    # The dough-in MashIn's pre-heat is worked out from the strike water as heated: 161.3 F less the cut.
    assert state["strike"]["mashin"] == 157.4 and helper.preheat_for("mi") == 157.4
    assert state["strike"]["balance"]["cut_per"] == 0.3329
    # The check on the grain and the strike in use stay on the strike.
    assert state["strike"]["value"] == 163.7 and state["grain_check"]["allows"] == 72.0
    # In a 40 F garage, with the strike adjusted for it: 0.65 x 15.2 x 0.5121 = 5.06, up to 5.1; heated to 162.1.
    cut = goldilocks_on_brew_day(tmp_path, monkeypatch, 40.0, ready=167.2).cut()
    assert (cut["value"], cut["heat_to"]) == (5.1, 162.1)


def test_the_cut_works_from_the_mash_water_unrounded(tmp_path, monkeypatch):
    # 11.93 gal: with the mash water's 8.63502 gal, 0.65 x 11.7 x 3.29498 / 11.93 = 2.1004, up to 2.2; the 8.64 the
    # state shows would give 2.097, up to 2.1.
    cut = goldilocks_on_brew_day(tmp_path, monkeypatch, 60.0, hlt=11.93).cut()
    assert (cut["value"], cut["heat_to"], cut["mash"]) == (2.2, 161.5, 8.64)


def test_a_thin_mash_using_most_of_the_hlt_is_cut_little(tmp_path, monkeypatch):
    # v6c: 19.51 gal of mash water from 22: 0.65 x 5.7 x 2.49 / 22 = 0.419, up to 0.5; MashIn's 155.8 F less it.
    state = brew(tmp_path, monkeypatch).get_state()
    assert (state["cut"]["value"], state["cut"]["heat_to"], state["strike"]["mashin"]) == (0.5, 157.2, 155.3)


def test_the_cut_needs_no_reading_of_the_grain(tmp_path, monkeypatch):
    for garage in (None, 150.0):
        helper = goldilocks_on_brew_day(tmp_path, monkeypatch, garage)
        assert helper.cut()["value"] == 3.9 and helper.get_state()["cut"]["heat_to"] == 159.8


def test_the_grain_check_says_where_the_water_as_heated_lands_the_mash(tmp_path, monkeypatch):
    # 60 F grain lands the mash 150.8 F with the 163.7 F strike; heated 3.9 F under it, to 159.8 F, BeerSmith's sum
    # lands it 3.9 x W / (W + c G + Cs) lower, where it is before the HLT's leftover heat brings it up to the rest.
    check = goldilocks_on_brew_day(tmp_path, monkeypatch, 60.0).get_state()["grain_check"]
    g = bs.grain_sum(GOLDILOCKS, "F", 152.0)
    assert check["landing"] == 150.8 and check["heated_landing"] == 147.44
    assert check["heated_landing"] == pytest.approx(152.0 + g.miss(159.8, 60.0), abs=0.01)
    # In a 40 F garage it lands lower still; with no cut, or no grain reading, there is none.
    assert goldilocks_on_brew_day(tmp_path, monkeypatch, 40.0).get_state()["grain_check"]["heated_landing"] == 145.51
    assert goldilocks_on_brew_day(tmp_path, monkeypatch, 60.0, hlt=8.0).get_state()["grain_check"]["heated_landing"] is None
    assert goldilocks_on_brew_day(tmp_path, monkeypatch, None).get_state()["grain_check"]["heated_landing"] is None


def test_the_answer_shows_where_the_water_as_heated_lands_the_mash(tmp_path, monkeypatch):
    helper = answered(goldilocks_on_brew_day(tmp_path, monkeypatch, 60.0), None, 152.0, strike="163.7")
    helper.answer["forecasts"]["159.8"] = dict(helper.answer["forecasts"]["163.7"], strike=159.8, lands=150.3)
    shown = {f["strike"]: f["for"] for f in helper.get_state(helper.update())["answer"]["forecasts"]}
    assert shown[159.8] == ["heat_to"] and "heat_to" not in shown[163.7]


@pytest.mark.parametrize("ready, hlt", [(152.0, 17.7), (163.7, 8.0), (163.7, 8.63), (163.7, None)],
                         ids=["strike-at-the-rest", "no-water-left", "less-than-the-mash-water", "no-hlt-water"])
def test_no_cut_without_a_strike_over_the_rest_or_water_left_in_the_hlt(tmp_path, monkeypatch, ready, hlt):
    helper = goldilocks_on_brew_day(tmp_path, monkeypatch, 60.0, ready=ready, hlt="" if hlt is None else hlt)
    state = helper.get_state()
    assert state["cut"] is None and helper.cut() is None
    if ready == 163.7:
        assert state["strike"]["mashin"] == 161.3


def test_no_cut_where_the_strike_water_is_heated_in_the_mash_tun(tmp_path, monkeypatch):
    helper = goldilocks_on_brew_day(tmp_path, monkeypatch, 60.0)
    helper.cbpi.step.profile[0].props["Heat_Kettle"] = "mt"
    # The HLT heated by hand, for the sparge, holds no strike water for a cut to leave under the strike.
    next(k for k in helper.cbpi.kettle.data if k.id == "hlt").target_temp = 163.7
    assert helper.get_state()["cut"] is None and helper.cut() is None


@pytest.mark.parametrize("placed, probe", [(None, "coil"), ("herms_outlet", "coil"), ("tun_outlet", "tun"),
                                           (" Tun-Outlet ", "tun"), ("somewhere", "coil")],
                         ids=["blank", "herms-outlet", "tun-outlet", "as-typed", "odd"])
def test_the_forecast_reads_where_the_mash_tuns_own_probe_sits(tmp_path, monkeypatch, placed, probe):
    helper = goldilocks_on_brew_day(tmp_path, monkeypatch, 60.0)
    helper.cbpi.kettle.data[1].probe_at = placed
    state = helper.get_state()
    assert state["inputs"]["probe"] == probe


def test_with_the_mash_tuns_probe_place_blank_the_plant_files_is_read(tmp_path, monkeypatch):
    (tmp_path / "strike_plant.json").write_text(json.dumps({"probe": "tun"}), encoding="utf-8")
    helper = goldilocks_on_brew_day(tmp_path, monkeypatch, 60.0)
    assert helper.get_state()["inputs"]["probe"] == "tun"
    helper.cbpi.kettle.data[1].probe_at = "herms_outlet"
    assert helper.get_state()["inputs"]["probe"] == "coil"


def test_a_mashin_on_the_hlt_heats_to_the_strike_less_the_cut_from_brewstarts_fill(tmp_path, monkeypatch):
    # The strike water step is a MashIn on the HLT; the HLT's water is still BrewStart's Volume, where the recipe has
    # a BrewStart, else what Brew Day was given: a MashIn on the HLT isn't taken as no fill.
    helper = goldilocks_on_brew_day(tmp_path, monkeypatch, 60.0)
    profile = helper.cbpi.step.profile
    profile[0].props["Heat_Kettle"] = "bk"
    si = Step("si", "Heat strike water", type="MashInStep", status=StepState.ACTIVE,
              props=Props({"Kettle": "hlt", "Temp": 163.7}))
    profile.insert(1, si)
    cut = helper.cut()
    assert (cut["step"], cut["value"], cut["heat_to"], cut["hlt"]) == ("si", 3.9, 159.8, 17.7)
    # With no BrewStart and nothing given on Brew Day, no fill: no cut.
    profile.pop(0)
    assert helper.cut() is None and helper.get_state()["inputs"]["vol"] is None


def stuck(tmp_path, monkeypatch, **instance):
    """Goldilocks moved, MashIn heating to its 161.3 F pre-heat, stuck at 160.9 F."""
    helper = goldilocks_on_brew_day(tmp_path, monkeypatch, 60.0, mash_tun=160.9, bs_status=StepState.DONE,
                                    mi_status=StepState.ACTIVE)
    mi = helper.cbpi.step.profile[1].instance
    mi._preheating, mi.strike_temp = True, 161.3
    for key, value in instance.items():
        setattr(mi, key, value)
    return helper, mi


def test_add_the_malt_now_ends_the_pre_heat_where_the_water_is(tmp_path, monkeypatch, caplog):
    helper, mi = stuck(tmp_path, monkeypatch)
    with caplog.at_level("INFO", logger="cbpi.controller.strike_controller"):
        out = asyncio.run(helper.malt_now({"steps": ["bs", "mi", "r1"]}))
    mi.set_preheat.assert_awaited_once_with(None)
    assert out["applied"] == dict(do="malt", at=160.9, preheat=161.3, short=0.4)
    assert "MashIn: pre-heat ended at 160.9 °F, 0.4 °F short" in [r.getMessage() for r in caplog.records]


@pytest.mark.parametrize("instance, error", [({"_waiting_for_malt": True}, "asked"),
                                             ({"_preheating": False}, "not_preheating")], ids=["asked", "at-the-rest"])
def test_add_the_malt_now_is_refused_once_the_malt_is_asked_for_or_with_no_pre_heat(tmp_path, monkeypatch, instance,
                                                                                    error):
    helper, mi = stuck(tmp_path, monkeypatch, **instance)
    with pytest.raises(StrikeRefused) as caught:
        asyncio.run(helper.malt_now({"steps": ["bs", "mi", "r1"]}))
    assert (caught.value.status, caught.value.error) == (409, error) and mi.set_preheat.await_count == 0
    with pytest.raises(StrikeRefused) as caught:
        asyncio.run(helper.malt_now({"steps": ["mi"]}))
    assert caught.value.error == "recipe_changed"


# ------------------------------------------------------------------------------------------------ UPDATE import

def test_update_moves_only_a_ready_temp_still_at_beersmiths_old_strike(tmp_path):
    (tmp_path / "recipes").mkdir()
    steps = [{"name": "BrewStart", "type": "BrewStart", "status": "I", "props": {"Ready_Temp": 157.7}},
             {"name": "Mine", "type": "BrewStart", "status": "I", "props": {"Ready_Temp": 159.0}},
             {"name": "MashIn", "type": "MashInStep", "status": "I", "props": {"Temp": 157.7}}]
    name = "Craftbeerpi Test Recipe v6c"
    (tmp_path / "recipes" / "mine.yaml").write_text(yaml.dump(
        {"basic": {"name": name, "mash_numbers": dict(V6C)}, "steps": steps}))
    cbpi = mock.Mock()
    cbpi.config_folder = Folder(tmp_path)
    cbpi.config.get = lambda key, default=None: "F" if key == "TEMP_UNIT" else default
    new = dict(V6C, infuse_temp_c=70.0)                       # 158.0 F
    asyncio.run(RecipeController(cbpi).update_from_import(
        "mine", {"basic": {"name": name, "mash_numbers": new}, "steps": []}, "BeerXML"))
    kept = yaml.safe_load((tmp_path / "recipes" / "mine.yaml").read_text())["steps"]
    assert [s["props"].get("Ready_Temp", s["props"].get("Temp")) for s in kept] == [158.0, 159.0, 157.7]


def test_update_moves_a_loaded_brewstart_not_yet_begun(tmp_path):
    book = RecipeController.__new__(RecipeController)
    book.cbpi = types.SimpleNamespace(config=types.SimpleNamespace(get=lambda key, default=None: "F"))
    waiting = Step("a", "BrewStart", type="BrewStart", status=StepState.INITIAL, props=Props({"Ready_Temp": 157.7}))
    heating = Step("b", "BrewStart", type="BrewStart", status=StepState.ACTIVE, props=Props({"Ready_Temp": 157.7}))
    assert book.strike_follows_update([waiting, heating], V6C, dict(V6C, infuse_temp_c=70.0)) == 1
    assert (waiting.props["Ready_Temp"], heating.props["Ready_Temp"]) == (158.0, 157.7)


# ------------------------------------------------------------------------------------------------------ the model

class PID:
    """A PI controller in PIDArduino's shape, enough for the replay's flow."""

    def __init__(self, sample, p, i, d, low, high, getTimeMs=None):
        self.p, self.i, self.high, self._iTerm = p, i, high, 0.0

    def calc(self, value, target):
        error = target - value
        self._iTerm = max(0.0, min(self.high, self._iTerm + self.i * error))
        return max(0.0, min(self.high, self.p * error + self._iTerm))

    def set_output_max(self, high):
        self.high = high


def rig(i=0.0):
    herms = model.Herms(pid=PID, sample_time=2, p=20.0, i=i, d=0.0, hlt_p=60.0, hlt_i=i, hlt_d=0.0, delta_f=8.0,
                        mashin_delta_f=8.0, integral_carry_s=-1)
    return model.Rig(plant=model.Plant(), herms=herms)


def v6c_brew(pre_heat=True, probe="coil"):
    return model.Brew(grain_kg=9.07184, strike_gal=73.853384 / model.L_PER_GAL, rest_f=152.0, hlt_total_gal=22.0,
                      tun_kg=14.968536, tun_cal_g_c=0.12, garage_f=72.0, probe=probe,
                      steel_counted_kg=bs.steel_counted(V6C) if pre_heat else None, steel_from_f=72.0)


def test_the_models_mashin_asks_for_the_malt_at_its_pre_heat():
    # The tun's probe, the whole tun's steel warmed and 2 F lost in the hoses: the water lands under the pre-heat,
    # and the HERMS brings it up. MashIn asks once the probe reads it to within a probe's step, not 0.5 F under.
    r = rig(i=0.02)
    box = model.ranges(v6c_brew(probe="tun"), r.plant)
    params = dict(model.central(box), tun_share=1.0, transfer_f=2.0)
    target = model.mashin_target_f(v6c_brew(), 157.7)
    assert target == pytest.approx(bs.dough_in_temperature(157.7, V6C, "F", 152.0), abs=0.05)
    assert model.ask_tolerance_f(v6c_brew(), r.herms, target) == pytest.approx(0.1125)
    assert model.ask_tolerance_f(v6c_brew(False), r.herms, 152.0) == 0.5
    at_rest = model.simulate(v6c_brew(False, probe="tun"), 157.7, params, r)
    pre_heat = model.simulate(v6c_brew(probe="tun"), 157.7, params, r)
    assert pre_heat.probe_doughin_max_f >= target - 0.1125 and target - 0.5 > at_rest.probe_doughin_max_f
    assert pre_heat.ask_s > at_rest.ask_s
    assert pre_heat.landing_f > at_rest.landing_f + 1.0


def test_the_checks_strike_lands_the_central_case_on_the_rest():
    brew_, r = v6c_brew(), rig()
    box = model.ranges(brew_, r.plant)
    level = model.level_strike(brew_, r, box)["strike_f"]
    assert 152.0 < level <= 179.0
    assert model.simulate(brew_, level, model.central(box), r).landing_f == pytest.approx(152.0, abs=0.15)
    fc = model.forecast(brew_, level, r, {"central": model.central(box)})
    assert fc.central_f == pytest.approx(152.0, abs=0.15)

def test_a_pre_heat_the_herms_cant_reach_is_left_out_not_a_failure():
    # The tun's probe, the whole tun warmed, 2 F lost in the hoses and a coil that passes next to nothing: MashIn
    # would wait for its pre-heat for ever in that case. A forecast leaves the case out, and the planner takes the
    # strike as past any line in it, rather than failing.
    brew_, r = v6c_brew(probe="tun"), rig()
    box = model.ranges(brew_, r.plant)
    stuck = dict(model.central(box), tun_share=1.0, transfer_f=2.0, coil_ua=1.0)
    with pytest.raises(model.NeverAsked):
        model.simulate(brew_, 157.7, stuck, r)
    fc = model.forecast(brew_, 157.7, r, {"central": model.central(box), "stuck": stuck})
    assert fc.sims == 1 and fc.central_f is not None
    judge = model.Judge(brew_, r)
    assert judge.run(157.7, stuck) == (None, math.inf) and not judge.passes(157.7, stuck)

def test_a_case_whose_herms_cant_bring_the_water_up_to_the_rest_goes_over_nothing_there():
    # The tun's probe, a coil that passes next to nothing, little steel warmed and nothing lost in the hoses: at
    # BeerSmith's strike the moved water is over the pre-heat at once and MashIn asks, but at the rest it lands under
    # it and MashIn would wait for ever. The planner takes that case as going over nothing at the rest, rather than
    # failing, so the check still has an answer.
    brew_, r = v6c_brew(probe="tun"), rig()
    box = model.ranges(brew_, r.plant)
    weak = dict(model.central(box), coil_ua=1.0, tun_share=0.45, transfer_f=0.0)
    with pytest.raises(model.NeverAsked):
        model.simulate(brew_, 152.0, weak, r)
    judge = model.Judge(brew_, r)
    assert judge.allowance(weak) == 0.0
    run, score = judge.run(157.7, weak)
    assert run is not None and score == run.peak_f


# --------------------------------------------------------------------------------- merge-only XML backfill & MashIn guard

def test_backfill_basic_mash_numbers_merges_only_missing_keys_from_sidecar_xml(tmp_path):
    from cbpi.controller import strike_water_step

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    xml_bytes = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n<RECIPES>\n'
        + ET.tostring(beerxml(infuse_temp="157.7 F", step_temp="66.6666667", adjust="TRUE"), encoding="utf-8")
        + b"\n</RECIPES>\n"
    )
    (recipes_dir / "rec1.xml").write_bytes(xml_bytes)

    cbpi = types.SimpleNamespace(
        config_folder=types.SimpleNamespace(get_file_path=lambda rel="": str(tmp_path / rel) if rel else str(tmp_path)),
        upload=UploadController.__new__(UploadController),
    )

    # Edited 8.0 gal mash water (30.2833 L), missing rest_c and equip_adjust
    edited_l = round(8.0 * 3.785411784, 6)
    legacy = {k: v for k, v in V6C.items() if k not in ("rest_c", "equip_adjust")}
    legacy.update(infuse_l=edited_l, typed=["water"], beersmith={"infuse_l": V6C["infuse_l"]})
    basic = {
        "name": "Craftbeerpi Test Recipe v6c",
        "source_xml": "recipes/rec1.xml",
        "source_xml_recipe": "Craftbeerpi Test Recipe v6c",
        "mash_numbers": legacy,
    }

    added = strike_water_step.backfill_basic_mash_numbers(cbpi, basic)
    assert set(added) == {"rest_c", "equip_adjust"}
    assert basic["mash_numbers"]["rest_c"] == pytest.approx(66.6667, abs=1e-4)
    assert basic["mash_numbers"]["equip_adjust"] is True
    # Brewer edits are never overwritten
    assert basic["mash_numbers"]["infuse_l"] == edited_l
    assert basic["mash_numbers"]["typed"] == ["water"]
    assert basic["mash_numbers"]["beersmith"] == {"infuse_l": V6C["infuse_l"]}
    # Idempotent: calling again adds nothing and does not overwrite an existing rest_c
    basic["mash_numbers"]["rest_c"] = 65.0
    assert strike_water_step.backfill_basic_mash_numbers(cbpi, basic) == []
    assert basic["mash_numbers"]["rest_c"] == 65.0


def test_fix_book_mash_numbers_runs_once_and_backs_up_only_when_changed(tmp_path):
    from cbpi.controller import strike_water_step

    recipes_dir = tmp_path / "recipes"
    recipes_dir.mkdir()
    xml_bytes = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n<RECIPES>\n'
        + ET.tostring(beerxml(infuse_temp="157.7 F", step_temp="66.6666667", adjust="TRUE"), encoding="utf-8")
        + b"\n</RECIPES>\n"
    )
    (recipes_dir / "rec1.xml").write_bytes(xml_bytes)

    edited_l = round(8.0 * 3.785411784, 6)
    legacy = {k: v for k, v in V6C.items() if k not in ("rest_c", "equip_adjust")}
    legacy.update(infuse_l=edited_l, typed=["water"], beersmith={"infuse_l": V6C["infuse_l"]})
    entry = {
        "basic": {
            "name": "Craftbeerpi Test Recipe v6c",
            "source_xml": "recipes/rec1.xml",
            "source_xml_recipe": "Craftbeerpi Test Recipe v6c",
            "mash_numbers": legacy,
        },
        "steps": [
            {"name": "BrewStart", "type": "BrewStart", "status": "I", "props": {"Ready_Temp": 166.4, "Volume": 17.6}},
        ],
    }
    (recipes_dir / "rec1.yaml").write_text(yaml.dump(entry, indent=4, sort_keys=True), encoding="utf-8")
    # A second recipe with no sidecar XML is untouched
    plain = {"basic": {"name": "Hand Recipe"}, "steps": []}
    (recipes_dir / "plain.yaml").write_text(yaml.dump(plain, indent=4, sort_keys=True), encoding="utf-8")

    cbpi = types.SimpleNamespace(
        config_folder=types.SimpleNamespace(get_file_path=lambda rel="": str(tmp_path / rel) if rel else str(tmp_path)),
        upload=UploadController.__new__(UploadController),
    )

    rec = strike_water_step.fix_book_mash_numbers(cbpi)
    assert rec is not None and len(rec["updated"]) == 1 and rec["backup"] is not None
    assert (tmp_path / rec["backup"]).is_dir()
    saved = yaml.load((recipes_dir / "rec1.yaml").read_text(encoding="utf-8"), Loader=yaml.FullLoader)
    assert saved["basic"]["mash_numbers"]["rest_c"] == pytest.approx(66.6667, abs=1e-4)
    assert saved["basic"]["mash_numbers"]["equip_adjust"] is True
    assert saved["basic"]["mash_numbers"]["infuse_l"] == edited_l
    assert saved["steps"][0]["props"]["Ready_Temp"] == 166.4
    # Second run is a no-op
    assert strike_water_step.fix_book_mash_numbers(cbpi) is None


def test_mashin_with_separate_strike_step_never_falls_back_to_uncut_grain_sensor():
    own = dict(MASHIN, Grain_Kg=9.07184, Mash_Water=30.2833, Grain_Sensor="room")
    # Standalone MashIn (no separate strike step): still uses Grain_Sensor strike formula
    alone = mashin(own, grain_temp=72.0)
    asyncio.run(alone.on_start())
    assert alone.kettle.target_temp > 160.0 and alone.notes

    # With a separate strike step (BrewStart on HLT) and no pre-heat: heats to rest_temp, NEVER uncut strike
    with_bs = mashin(own, grain_temp=72.0)
    with_bs.cbpi.strike = types.SimpleNamespace(
        preheat_for=mock.Mock(return_value=None),
        strike_step_for=mock.Mock(return_value="bs"),
        cut=mock.Mock(return_value={"step": "bs", "heat_to": 161.3}),
    )
    asyncio.run(with_bs.on_start())
    assert with_bs.kettle.target_temp == 152 and with_bs.strike_temp == 152 and not with_bs.notes


def test_mashin_after_brewstart_heated_skips_coil_reheat_and_asks_for_malt():
    own = dict(MASHIN, Grain_Kg=9.07184, Mash_Water=30.2833, Grain_Sensor="room")
    step = mashin(own, preheat=159.3, grain_temp=68.0)
    step.cbpi.kettle.find_by_id("mt").agitator = "wort-pump"
    stopped_pumps = []
    bs_step = Step("bs", "Heat strike water", type="BrewStart", status=StepState.DONE,
                   props=Props({"_brewstart_heating": True, "_brewstart_asked": True}))
    step.cbpi.step = types.SimpleNamespace(
        save=mock.AsyncMock(),
        find_by_id=lambda sid: bs_step if sid == "bs" else None,
        pump_stopped=lambda pid: stopped_pumps.append(pid),
        pump_role=lambda pid: "wort" if pid == "wort-pump" else None,
    )
    step.cbpi.strike = types.SimpleNamespace(
        preheat_for=mock.Mock(return_value=159.3),
        strike_step_for=mock.Mock(return_value="bs"),
        cut=mock.Mock(return_value={"step": "bs", "heat_to": 161.3}),
    )
    asyncio.run(step.on_start())
    assert step.kettle.target_temp == 152 and step.strike_temp == 152
    assert step._preheating is False and step._waiting_for_malt is True
    assert step.props.get(MashInStep.WAITING_FOR_MALT_PROP) is True
    assert step.props.get(MashInStep.MALT_ASKED_PROP) is True
    step.setAutoMode.assert_awaited_once_with(True, preset={"grain_present": True, "pump_hold": True})
    assert stopped_pumps == ["wort-pump"]
    assert any("malt" in n.lower() for n in step.notes)


def test_mashin_after_hlt_mashin_heated_skips_coil_reheat_and_asks_for_malt():
    step = mashin(MASHIN, preheat=155.8, grain_temp=68.0)
    hlt_step = Step("hlt9b", "HLT: hold for the strike water", type="MashInStep", status=StepState.DONE,
                    props=Props({"_waiting_for_malt": True, "_malt_asked": True}))
    step.cbpi.step = types.SimpleNamespace(
        save=mock.AsyncMock(),
        find_by_id=lambda sid: hlt_step if sid == "hlt9b" else None,
    )
    step.cbpi.strike = types.SimpleNamespace(
        preheat_for=mock.Mock(return_value=155.8),
        strike_step_for=mock.Mock(return_value="hlt9b"),
    )
    asyncio.run(step.on_start())
    assert step.kettle.target_temp == 152 and step._waiting_for_malt is True
    step.setAutoMode.assert_awaited_once_with(True, preset={"grain_present": True, "pump_hold": True})
    assert any("malt" in n.lower() for n in step.notes)


def test_mashin_after_brewstart_skipped_cold_heats_to_rest_not_malt_and_not_uncut():
    own = dict(MASHIN, Grain_Kg=9.07184, Mash_Water=30.2833, Grain_Sensor="room")
    step = mashin(own, preheat=163.5, grain_temp=68.0)
    bs_step = Step("bs", "Heat strike water", type="BrewStart", status=StepState.DONE, props=Props({}))
    step.cbpi.step = types.SimpleNamespace(
        save=mock.AsyncMock(),
        find_by_id=lambda sid: bs_step if sid == "bs" else None,
    )
    step.cbpi.strike = types.SimpleNamespace(
        preheat_for=mock.Mock(return_value=163.5),
        strike_step_for=mock.Mock(return_value="bs"),
        cut=mock.Mock(return_value={"step": "bs", "heat_to": 161.3}),
    )
    asyncio.run(step.on_start())
    # Skipped cold: must NOT ask to dump malt into 68 F water, and must heat to 152 F rest (never uncut 162.2 F)
    assert step._waiting_for_malt is False
    assert step.kettle.target_temp == 152 and step.strike_temp == 152
    assert step._preheating is False and not step.notes
    step.setAutoMode.assert_awaited_once_with(True)


def test_mashin_after_brewstart_skipped_with_warm_tun_asks_for_malt():
    step = mashin(MASHIN, preheat=155.8, grain_temp=148.0)
    bs_step = Step("bs", "Heat strike water", type="BrewStart", status=StepState.DONE, props=Props({}))
    step.cbpi.step = types.SimpleNamespace(
        save=mock.AsyncMock(),
        find_by_id=lambda sid: bs_step if sid == "bs" else None,
    )
    step.cbpi.strike = types.SimpleNamespace(
        preheat_for=mock.Mock(return_value=155.8),
        strike_step_for=mock.Mock(return_value="bs"),
    )
    asyncio.run(step.on_start())
    assert step._waiting_for_malt is True and step.kettle.target_temp == 152
    assert any("malt" in n.lower() for n in step.notes)


