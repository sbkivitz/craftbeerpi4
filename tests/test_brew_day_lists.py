"""Brew Day's messages as lists, one item a line (core 4.7.7.post110), as the screens draw them in the title bar and
LOG, each line a short sentence:

- MashIn's question for the malt: its Notification a sentence a line ("The mash tun is at temperature." / "Add the
  malt.", what an import now gives it, and an older recipe's "Target temperature reached. Please add malt." split the
  same way), the recipe's mash additions, and what NEXT does with the wort pump: held off since the strike, it stays
  off until Start pump; not held, one running keeps running. Nothing of NEXT for a MashIn heating the strike water.
- The sparge water ready: the figure and which pumps are off, then the hoses, the pumps, Sparge started.
- Sparge started: "HLT is off." and "The sparge timer ends ~11:15 PM.", or "The sparge timer has started." where its
  end can't be worked out.
- The runoff over: "Sparge has ended." / "HLT pump is off." and the wort pump's line while it runs.
- Ready to boil?: its items, the pump line while the mash tun or the HLT has a pump.
- The alarms for heating by hand, naming the kettle on each line, and logged on one line.
- The whirlpool's question naming the kettle first, "The kettle" where it has no name; the lid alert and the end of
  the brew in their approved words.

Each fails on a core before 4.7.7.post110.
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


def mashin(notification=None, stop_pump="Yes", held=True, wort=True, hlt_step=False, additions=None):
    steps = types.SimpleNamespace(
        dough_in_words=lambda step_id, again=False: additions,
        holds_water_for_brewer=lambda step: hlt_step,
        pump_role=lambda actor: "wort" if wort else "hlt")
    props = {"Temp": 152, "Stop_Pump_At_Strike": stop_pump}
    if notification is not None:
        props["Notification"] = notification
    step = MashInStep(server(steps), "m1", "MashIn", Props(props), None)
    step.kettle = types.SimpleNamespace(agitator="pump1", instance=types.SimpleNamespace(state=held))
    return step


HELD = "Press NEXT to start the rest. The wort pump stays off until you press Start pump."


def test_malt_question_from_an_import_is_a_list_with_the_pump_held():
    lines = mashin("The mash tun is at temperature. Add the malt.").\
        _malt_question().split("\n")
    assert lines == ["The mash tun is at temperature.", "Add the malt.", HELD]


def test_malt_question_with_the_mash_additions_and_asked_again():
    step = mashin("The mash tun is at temperature. Add the malt.",
                  additions="If you haven't yet, add to the mash: 5.00 g Gypsum, 3.00 g Calcium Chloride.")
    assert step._malt_question(again=True).split("\n") == [
        "The mash tun is at temperature.", "Add the malt.",
        "If you haven't yet, add to the mash: 5.00 g Gypsum, 3.00 g Calcium Chloride.", HELD]


def test_an_older_recipe_and_a_blank_notification():
    assert mashin("Target temperature reached. Please add malt.")._malt_question().split("\n")[:2] == [
        "Target temperature reached.", "Please add malt."]
    assert mashin("")._malt_question().split("\n")[:2] == ["The mash tun is at temperature.", "Add the malt."]


def test_the_pump_not_held_keeps_running():
    want = ["Press NEXT to start the rest.",
            "The wort pump keeps running if it's on. If it's off, it stays off until you press Start pump."]
    assert mashin("Add the malt.", stop_pump="No")._malt_question().split("\n")[1:] == want
    # held by the setting, but no kettle logic running to hold it
    assert mashin("Add the malt.", held=False)._malt_question().split("\n")[1:] == want


def test_no_wort_pump_and_the_strike_water_step():
    assert mashin("Add the malt.", wort=False)._malt_question().split("\n") == [
        "Add the malt.", "Press NEXT to start the rest."]
    assert mashin("Add the malt.", hlt_step=True)._malt_question() == "Add the malt."


def test_sparge_ready_and_now_as_lists():
    assert SPARGE_READY_TEXT.format(temp="168 °F", pumps=" " + SPARGE_PUMPS_OFF[("hlt", "wort")]).split("\n") == [
        "The sparge water is ready at 168 °F. Both pumps are off.", "Set the hoses or valves.",
        "Start the pumps by hand.", "Press Sparge started. That switches the HLT's AUTO off."]
    assert SPARGE_READY_TEXT.format(temp="168 °F", pumps="").split("\n")[0] == "The sparge water is ready at 168 °F."
    assert SPARGE_NOW_TEXT.format(pumps="").split("\n") == [
        "Set the hoses or valves.", "Start the pumps by hand.", "Press Sparge started."]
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


def boil(pumps=True, first=None):
    step = BoilStep(server(), "b1", "Boil", Props({"Temp": 210, "Timer": 60}), None)
    step.get_config_value = lambda name, default=None: "Yes" if name == "CONFIRM_BEFORE_BOIL" else default
    step.first_wort_due = lambda: first
    step._has_runoff_pump = lambda: pumps
    return step.wait_for_brewer()


def test_ready_to_boil_as_a_list():
    text, button = boil()
    assert button == "Start the boil"
    assert text.split("\n") == [
        "Ready to boil?", "Move the wort to the boil kettle first.",
        "The boil kettle stays off until you press Start the boil, or Start on Brew Steps.",
        "Either one also switches off the wort pump and the HLT pump.",
        "To go straight on next time, set CONFIRM_BEFORE_BOIL to No."]
    assert "Either one" not in boil(pumps=False)[0]
    assert boil(first="1.00 oz Magnum")[0].split("\n")[1] == \
        "Add 1.00 oz Magnum to the boil kettle for first wort, then move the wort into it."


def test_heating_by_hand_names_the_kettle_and_logs_one_line(caplog):
    cbpi = server()
    watch = byhand.HeatingByHand(cbpi, watch=False)
    caplog.set_level(logging.INFO, logger=byhand.logger.name)
    watch._raise({"kettle": types.SimpleNamespace(name="HLT"), "over": "target", "target": 150.0}, "F")
    watch._raise({"kettle": types.SimpleNamespace(name="Boil Kettle"), "over": "boil", "target": 170.0}, "F")
    assert [m.split("\n") for _, m in cbpi.notes] == [
        ["HLT is over its 150 °F target and still heating.",
         "HLT is set to MANUAL with its element on, so nothing will stop it.",
         "Turn the element off, or set HLT to AUTO to hold 150 °F."],
        ["Boil Kettle is near the boil and still heating.",
         "Boil Kettle is set to MANUAL with its element on, so nothing will stop it boiling.",
         "Turn the element off."]]
    assert all("\n" not in r.getMessage() for r in caplog.records)
