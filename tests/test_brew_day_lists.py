"""Brew Day's messages as lists, one item a line (core 4.7.7.post110, shortened in post113), as the screens draw them
in the title bar and LOG, each line a short sentence:

- MashIn's question for the malt: its Notification a sentence a line ("The mash tun is at temperature." / "Add the
  malt.", what an import gives it, and an older recipe's "Target temperature reached. Please add malt." split the same
  way); the recipe's mash additions joined into the malt's item ("Add the malt, 5.00 g Gypsum and 3.00 g Calcium
  Chloride."); asked again, unchanged ("If you haven't yet, add to the mash: ..."); and what NEXT does, naming the wort
  pump only where the step leaves it off (Stop_Pump_At_Strike Yes with a running kettle logic). Nothing of NEXT for a
  MashIn heating the strike water.
- The sparge water ready: the temperature, then the hoses and which pumps are off to start by hand, then what SPARGE
  STARTED does (HLT's AUTO off, and starting the sparge timer where the step has one). Nothing to heat the water and no
  timer: one line.
- Sparge started: "HLT is off." and "The sparge timer ends ~11:15 PM.", or "The sparge timer has started." where its
  end can't be worked out.
- The runoff over: "Sparge has ended." / "HLT pump is off." and the wort pump's line while it runs.
- Ready to boil?: its three items, naming both pumps, the wort pump, the HLT pump, or none; no Start on Brew Steps or
  CONFIRM_BEFORE_BOIL tip.
- The alarms for heating by hand, two lines naming the kettle, and logged on one line.
"""

import asyncio
import logging
import types

from cbpi.api.dataclasses import Props
from cbpi.extension import byhand
from cbpi.extension.hltpump import RECIPE_OFF_TEXT, RUNOFF_OFF_TEXT, RUNOFF_WORT_TEXT
from cbpi.extension.mashstep import (BoilStep, MashInStep, SpargeStep, SPARGE_HLT_OFF_TEXT, SPARGE_NOW_TEXT,
                                     SPARGE_PUMPS_OFF, SPARGE_READY_TEXT)


def server(steps=None):
    cbpi = types.SimpleNamespace(notes=[], kettle=object(), ws=types.SimpleNamespace(send=lambda *a, **k: None))
    cbpi.config = types.SimpleNamespace(get=lambda name, default=None: default, cache={})
    cbpi.notify = lambda title, message, type=None, action=None, **k: cbpi.notes.append((title, message))
    cbpi.step = steps or types.SimpleNamespace()
    return cbpi


def mashin(notification=None, stop_pump="Yes", held=True, wort=True, hlt_step=False, additions=None, salts=None):
    steps = types.SimpleNamespace(
        dough_in_additions=lambda step_id: list(salts) if salts is not None else [],
        dough_in_words=lambda step_id, again=False: (
            additions if additions is not None else (
                ("If you haven't yet, add to the mash: {}." if again else "Add to the mash: {}.").format(", ".join(salts))
                if salts else None)),
        holds_water_for_brewer=lambda step: hlt_step,
        pump_role=lambda actor: "wort" if wort else "hlt")
    props = {"Temp": 152, "Stop_Pump_At_Strike": stop_pump}
    if notification is not None:
        props["Notification"] = notification
    step = MashInStep(server(steps), "m1", "MashIn", Props(props), None)
    step.kettle = types.SimpleNamespace(agitator="pump1", instance=types.SimpleNamespace(state=held))
    return step


HELD = "NEXT starts the rest. The wort pump stays off until you start it."


def test_malt_question_from_an_import_is_a_list_with_the_pump_held():
    lines = mashin("The mash tun is at temperature. Add the malt.")._malt_question().split("\n")
    assert lines == ["The mash tun is at temperature.", "Add the malt.", HELD]


def test_malt_question_joins_salts_and_keeps_asked_again():
    one = mashin("The mash tun is at temperature. Add the malt.", salts=["5.00 g Gypsum"])
    assert one._malt_question().split("\n") == [
        "The mash tun is at temperature.", "Add the malt and 5.00 g Gypsum.", HELD]
    two = mashin("The mash tun is at temperature. Add the malt.",
                 salts=["5.00 g Gypsum", "3.00 g Calcium Chloride"])
    assert two._malt_question().split("\n") == [
        "The mash tun is at temperature.", "Add the malt, 5.00 g Gypsum and 3.00 g Calcium Chloride.", HELD]
    three = mashin("The mash tun is at temperature. Add the malt.",
                   salts=["5.00 g Gypsum", "3.00 g Calcium Chloride", "1.00 tsp Epsom Salt"])
    assert three._malt_question().split("\n") == [
        "The mash tun is at temperature.",
        "Add the malt, 5.00 g Gypsum, 3.00 g Calcium Chloride and 1.00 tsp Epsom Salt.", HELD]
    assert two._malt_question(again=True).split("\n") == [
        "The mash tun is at temperature.", "Add the malt.",
        "If you haven't yet, add to the mash: 5.00 g Gypsum, 3.00 g Calcium Chloride.", HELD]


def test_an_older_recipe_and_a_blank_notification():
    assert mashin("Target temperature reached. Please add malt.")._malt_question().split("\n")[:2] == [
        "Target temperature reached.", "Please add malt."]
    assert mashin("Target temperature reached. Please add malt.",
                  salts=["5.00 g Gypsum"])._malt_question().split("\n")[:3] == [
        "Target temperature reached.", "Please add malt.", "Add to the mash: 5.00 g Gypsum."]
    assert mashin("")._malt_question().split("\n")[:2] == ["The mash tun is at temperature.", "Add the malt."]


def test_the_pump_not_held_omits_the_pump_sentence():
    want = ["NEXT starts the rest."]
    assert mashin("Add the malt.", stop_pump="No")._malt_question().split("\n")[1:] == want
    # held by the setting, but no kettle logic running to hold it
    assert mashin("Add the malt.", held=False)._malt_question().split("\n")[1:] == want


def test_no_wort_pump_and_the_strike_water_step():
    assert mashin("Add the malt.", wort=False)._malt_question().split("\n") == [
        "Add the malt.", "NEXT starts the rest."]
    assert mashin("Add the malt.", hlt_step=True)._malt_question() == "Add the malt."


def sparge_ask(heated=True, off=("hlt", "wort"), has_timer=False, notification=""):
    async def run():
        cbpi = server()
        cbpi.config = types.SimpleNamespace(get=lambda name, default=None: "F" if name == "TEMP_UNIT" else default,
                                            cache={})
        props = {"Temp": 168 if heated else "", "Timer": 15 if has_timer else 0}
        if notification:
            props["Notification"] = notification
        step = SpargeStep(cbpi, "s1", "Sparge", Props(props), None)
        step.kettle = None
        step.temp = 168.0 if heated else 0.0
        step.timer = types.SimpleNamespace() if has_timer else None
        step._hose_off = lambda *a, **k: asyncio.sleep(0)
        step._pumps_off = lambda: off
        await step._ask_ready(heated=heated)
        return cbpi.notes[-1][1]
    return asyncio.run(run())


def test_sparge_ready_and_now_as_lists():
    assert sparge_ask(heated=True, off=("hlt", "wort"), has_timer=False).split("\n") == [
        "The sparge water is at 168 °F.",
        "Set the hoses or valves, then start both pumps by hand.",
        "SPARGE STARTED turns the HLT's AUTO off."]
    assert sparge_ask(heated=True, off=("hlt", "wort"), has_timer=True).split("\n") == [
        "The sparge water is at 168 °F.",
        "Set the hoses or valves, then start both pumps by hand.",
        "SPARGE STARTED turns the HLT's AUTO off and starts the sparge timer."]
    assert sparge_ask(heated=True, off=("hlt",)).split("\n")[1] == (
        "Set the hoses or valves, then start the HLT pump by hand.")
    assert sparge_ask(heated=True, off=("wort",)).split("\n")[1] == (
        "Set the hoses or valves, then start the wort pump by hand.")
    assert sparge_ask(heated=True, off=()).split("\n")[1] == (
        "Set the hoses or valves, then start the pumps by hand.")
    assert sparge_ask(heated=False, off=("hlt", "wort"), has_timer=False) == (
        "Set the hoses or valves, then start both pumps by hand.")
    assert sparge_ask(heated=False, off=("hlt", "wort"), has_timer=True).split("\n") == [
        "Set the hoses or valves, then start both pumps by hand.",
        "SPARGE STARTED starts the sparge timer."]
    assert sparge_ask(heated=True, off=("hlt", "wort"), notification="Water ready.") == (
        "Water ready. Both pumps are off.")
    assert SPARGE_READY_TEXT.format(temp="168 °F", pumps=SPARGE_PUMPS_OFF[("hlt", "wort")], timer="").startswith(
        "The sparge water is at 168 °F.\n")
    assert SPARGE_NOW_TEXT.format(pumps="the pumps") == "Set the hoses or valves, then start the pumps by hand."
    assert SPARGE_HLT_OFF_TEXT == "HLT is off."


def sparge_started(ends):
    async def run():
        step = SpargeStep(server(), "s1", "Sparge", Props({"Timer": 30}), None)
        step._heats = True
        step.record = lambda *a, **k: asyncio.sleep(0)
        step._hlt_auto = lambda on: asyncio.sleep(0)
        step.push_update = lambda *a, **k: asyncio.sleep(0)
        step.timer = types.SimpleNamespace(start=lambda: None, is_running=False)
        import cbpi.extension.mashstep as mashstep
        real = mashstep._completion_time
        mashstep._completion_time = lambda timer, source=None: ends
        try:
            await step._start_sparge()
        finally:
            mashstep._completion_time = real
        return step.cbpi.notes
    return asyncio.run(run())


def test_sparge_started_names_its_end():
    assert sparge_started("3:45 PM") == [("Sparge", "HLT is off. The sparge timer ends ~3:45 PM.")]
    assert sparge_started("unknown") == [("Sparge", "HLT is off. The sparge timer has started.")]


def test_runoff_ended_as_a_list():
    assert (RUNOFF_OFF_TEXT.format("Sparge") + "\n" + RUNOFF_WORT_TEXT).split("\n") == [
        "Sparge has ended.", "HLT pump is off.", "Wort pump keeps running to drain the mash tun."]
    assert RECIPE_OFF_TEXT.split("\n") == ["The recipe has ended.", "HLT pump is off."]


def boil(pumps=("wort", "hlt"), first=None):
    step = BoilStep(server(), "b1", "Boil", Props({"Temp": 210, "Timer": 60}), None)
    step.get_config_value = lambda name, default=None: "Yes" if name == "CONFIRM_BEFORE_BOIL" else default
    step.first_wort_due = lambda: first
    step._runoff_pumps = lambda: pumps
    return step.wait_for_brewer()


def test_ready_to_boil_as_a_list():
    text, button = boil()
    assert button == "Start the boil"
    assert text.split("\n") == [
        "Ready to boil?", "Move the wort to the boil kettle first.",
        "START THE BOIL heats the kettle and switches off both pumps."]
    assert boil(pumps=("wort",))[0].split("\n")[2] == (
        "START THE BOIL heats the kettle and switches off the wort pump.")
    assert boil(pumps=("hlt",))[0].split("\n")[2] == (
        "START THE BOIL heats the kettle and switches off the HLT pump.")
    assert boil(pumps=())[0].split("\n")[2] == "START THE BOIL heats the kettle."
    assert "Start on Brew Steps" not in text and "CONFIRM_BEFORE_BOIL" not in text
    assert boil(first="1.00 oz Magnum")[0].split("\n")[1] == \
        "Add 1.00 oz Magnum to the boil kettle for first wort, then move the wort into it."


def test_heating_by_hand_names_the_kettle_and_logs_one_line(caplog):
    cbpi = server()
    watch = byhand.HeatingByHand(cbpi, watch=False)
    caplog.set_level(logging.INFO, logger=byhand.logger.name)
    watch._raise({"kettle": types.SimpleNamespace(name="HLT"), "over": "target", "target": 150.0}, "F")
    watch._raise({"kettle": types.SimpleNamespace(name="Boil Kettle"), "over": "boil", "target": 170.0}, "F")
    assert [m.split("\n") for _, m in cbpi.notes] == [
        ["HLT is past its 150 °F target and still heating.",
         "HLT is in MANUAL, so nothing stops it. Turn the element off, or set AUTO to hold 150 °F."],
        ["Boil Kettle is near the boil and still heating.",
         "Boil Kettle is in MANUAL, so nothing stops it boiling. Turn the element off."]]
    assert all("\n" not in r.getMessage() for r in caplog.records)
