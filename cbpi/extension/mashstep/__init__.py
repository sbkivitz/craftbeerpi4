import asyncio
import inspect
import logging
import math
import re
import time
import warnings
from datetime import datetime
from socket import timeout
from typing import KeysView

import numpy as np
from cbpi.api import *
from cbpi.api import Property, action, parameters
from cbpi.api import clock, timefmt
from cbpi.api import condenser, kettle_measures
from cbpi.api.base import CBPiBase
from cbpi.api.config import ConfigType
from cbpi.api.dataclasses import Kettle, NotificationAction, NotificationType, Props
from cbpi.api.strike import strike_temperature
from cbpi.api.step import CBPiStep, StepResult, StepState
from cbpi.api.timer import Timer
from voluptuous.schema_builder import message


def _completion_time(timer, source=None):
    """The time of day at which a timer that has just started reaches zero, on
    CraftBeerPi's clock (cbpi.api.clock), as `source`'s CLOCK_FORMAT shows it
    (cbpi.api.timefmt): "11:15 PM" or "23:15".

    From what the timer will actually run, not the step's configured length:
    a rest resumed after a power cut with forty minutes left ends in forty
    minutes. On CraftBeerPi's clock because that is the one every screen shows
    (Brew Day's title bar and LOG): on a simulator it runs SIM_TIME_SCALE times
    as fast, and the end is the time that clock will say. On a rig it is the
    computer's.

    Never raises. It runs inside the step's run() loop, just after the timer
    starts, and an exception here would end the step: an end past what the
    calendar holds raises OSError on Windows, and so does any timer without
    seconds_left(). A courtesy must not cost the rest.
    """
    try:
        return timefmt.time_of_day(clock.now() + timer.seconds_left(), source)
    except Exception as e:  # noqa: BLE001
        logging.warning("Could not work out when the step ends: %s", e)
        return "unknown"


@parameters(
    [
        Property.Text(
            label="Notification", configurable=True, description="Text for notification"
        ),
        Property.Select(
            label="AutoNext",
            options=["Yes", "No"],
            # Declared, so a step made in an editor saves what the step does
            # when it is missing: it pauses.
            default_value="No",
            description="Automatically move to next step (Yes) or pause after Notification (No)",
        ),
    ]
)
class NotificationStep(CBPiStep):

    _WHIRLPOOL_HOPS_NAME = re.compile(r"\bwhirlpool\b.*\bhops?\b", re.IGNORECASE)

    def _is_whirlpool_hops(self):
        name = str(getattr(self, "name", "") or "")
        return bool(self._WHIRLPOOL_HOPS_NAME.search(name)) and "cooldown" not in name.lower()

    async def NextStep(self, **kwargs):
        await self.next()

    async def on_timer_done(self, timer):
        self.summary = self.props.get("Notification", "")
        meta = dict(**_step_id(self.cbpi, getattr(self, "id", None)))
        if self._is_whirlpool_hops():
            meta.update(_kind(self.cbpi, "whirlpool-hops"))

        if self.AutoNext == True:
            self.cbpi.notify(
                self.name, self.props.get("Notification", ""), NotificationType.INFO,
                **meta,
            )
            await self.next()
        else:
            # Kept for a page opened later; taken down when the step is
            # paused or ends - its button acts on this step. Started again, it
            # asks again.
            _kept_for(self, self.cbpi.notify(
                self.name,
                self.props.get("Notification", ""),
                NotificationType.INFO,
                action=[NotificationAction("Next Step", self.NextStep)],
                **_keep(self.cbpi),
                **meta,
            ), "notification")
            await self.push_update()

    async def on_timer_update(self, timer, seconds):
        await self.push_update()

    async def on_start(self):
        self.summary = ""
        self.AutoNext = False if self.props.get("AutoNext", "No") == "No" else True
        if self.timer is None:
            self.timer = Timer(
                1, on_update=self.on_timer_update, on_done=self.on_timer_done
            )
        await self.push_update()

    async def on_stop(self):
        await self.timer.stop()
        self.summary = ""
        await self.push_update()

    async def run(self):
        while self.running == True:
            await asyncio.sleep(1)
            if self.timer.is_running is not True:
                self.timer.start()
                self.timer.is_running = True

        return StepResult.DONE


@parameters(
    [
        Property.Number(label="Temp", configurable=True),
        Property.Sensor(label="Sensor"),
        Property.Kettle(label="Kettle"),
        Property.Text(
            label="Notification",
            configurable=True,
            description="Text for notification when Temp is reached",
        ),
        Property.Select(
            label="AutoMode",
            options=["Yes", "No"],
            # Declared, so a step made in an editor switches its kettle on.
            # Missing reads as No, and a Mash In left that way heats nothing:
            # the brew stalls.
            default_value="Yes",
            description="Switch Kettlelogic automatically on and off -> Yes",
        ),
        Property.Number(
            label="Grain_Kg",
            configurable=True,
            description="Grain bill in kg, used only where the recipe has no grain weight of its own (BeerSmith's, or given on Brew Day or in the recipe editor), which is used where it has one. With a grain temperature and mash water volume, the step heats past Temp so the mash lands on it after doughing in. Leave blank to heat to Temp as before.",
        ),
        Property.Sensor(
            label="Grain_Sensor",
            description="Ambient sensor. Grain sits at room temperature, so this is its temperature. Required for strike calculation. Not used where the recipe's dough-in MashIn has a pre-heat from BeerSmith's strike temperature: it then heats the moved water to that strike less BeerSmith's allowance for warming the tun.",
        ),
        Property.Number(
            label="Mash_Water",
            configurable=True,
            description="Mash water in litres, the strike water to the mash tun, used only where the recipe has no mash water of its own, which is used where it has one. Required for strike calculation.",
        ),
        Property.Select(
            label="Stop_Pump_At_Strike",
            options=["Yes", "No"],
            # What the step does when it is missing; declared so an editor shows it.
            default_value="Yes",
            description="Stop the recirculation pump once strike temperature is reached, while you dough in. Grain should go into a still tun rather than be drawn into a HERMS coil that has no grain bed in front of it. It also bounds the overshoot from a fast mash-in ramp: the coil is the only path from the HLT to the mash, so stopping the pump cuts that path at once, where a heating element would coast. Measured on a 30 L rig driving the HLT flat out - overshoot +3.0 F with the pump running, -0.1 F with it stopped. Once you press Next, the first rest asks you to start the pump again. Set to No if you would rather keep circulating and hold temperature during dough-in.",
        ),
    ]
)
class MashInStep(CBPiStep):

    #: Most a strike temperature may exceed the rest temperature by. A mistyped
    #: grain bill would otherwise drive the water far past the target before
    #: anyone sees it, and the enzymes are what pay for that. In Celsius; scaled
    #: for Fahrenheit at use.
    MAX_STRIKE_RISE_C = 15.0

    #: And an absolute ceiling, safely below anything that would scald the first
    #: grain to touch the water.
    MAX_STRIKE_ABS_C = 82.0

    #: Kept with the step once the water reaches strike and it waits for the
    #: malt, like elapsed time, so Stop and Start - or a restart - come back to
    #: that wait: pump held, no second heat to strike.
    WAITING_FOR_MALT_PROP = "_waiting_for_malt"

    #: Kept with the step once it has asked for the malt. Asked again - after a
    #: Stop and Start, a restart, or a new strike temperature - the recipe's
    #: mash additions may be in already, so the question says "If you haven't
    #: yet, add to the mash: ..." (StepController.dough_in_words).
    MALT_ASKED_PROP = "_malt_asked"

    #: A pre-heat that stops this close under its figure, and climbs less than
    #: PREHEAT_STALL_RISE in PREHEAT_STALL_WINDOW seconds of brewing time, is
    #: said to have stalled (preheat_stall), by unit. Above the band the stall
    #: watch (note_heat_progress) looks after it; in the band it stays quiet,
    #: as a vessel held near its target isn't rising.
    PREHEAT_STALL_WITHIN = {"F": 1.0, "C": 0.5}
    PREHEAT_STALL_RISE = {"F": 0.1, "C": 0.05}
    PREHEAT_STALL_WINDOW = 600

    #: A pre-heat over the rest is reached once the probe reads it to within one step of a DS18B20 (0.0625 C), by
    #: unit, not CraftBeerPi's usual 0.5 F (target_reached): the malt goes in at the water's temperature then, so
    #: asking half a degree early lands the mash half a degree low. A pre-heat the HERMS can't quite reach is said on
    #: the row by the stall watch above (preheat_stall).
    PREHEAT_REACHED_WITHIN = {"F": 0.0625 * 1.8, "C": 0.0625}

    async def NextStep(self, **kwargs):
        step = self.cbpi.step.find_by_id(self.id)
        if (step is None or step.instance is not self
                or step.status != StepState.ACTIVE or not self.running):
            logging.info("Ignoring an old malt acknowledgement for %s", self.id)
            return
        await self.next()

    async def next(self):
        # The brewer confirming the malt is in starts the mash pH reminder, if a
        # plugin such as BrewScribe asked for it (StepController.
        # enable_mash_ph_reminder). Nothing about it may hold the mash up.
        confirmed = getattr(getattr(self.cbpi, "step", None), "_mash_in_confirmed", None)
        if confirmed is not None:
            try:
                await confirmed(self)
            except Exception as error:  # noqa: BLE001
                logging.warning("Could not save the mash pH reminder: %s", error)
                try:
                    self.cbpi.notify(
                        "Mash pH reminder",
                        "Could not save the reminder, so a restart would lose it. If "
                        "it has not appeared 15 minutes after mash-in, check the mash "
                        "pH anyway.",
                        NotificationType.WARNING,
                    )
                except Exception:  # noqa: BLE001
                    pass
        await super().next()

    async def on_timer_done(self, timer):
        # Deliberately does NOT clear the setpoint or switch AutoMode off.
        #
        # This fires the moment the water reaches strike temperature, and then
        # the step waits - indefinitely, and correctly - for the brewer to dough
        # in and press Next. Releasing the kettle here would mean nothing held
        # temperature during exactly the minutes a sack of room-temperature grain
        # is going in, which is the largest heat sink of the brew day. The mash
        # then lands below target and, on a HERMS, the correction has to come
        # back through the coil slowly with the grain already in.
        #
        # What it does do is drop the setpoint from strike to rest. The strike
        # temperature is a pre-heat: it exists to be given up to the grain, and
        # once the water is there the job is done. Leaving the setpoint high
        # would have the controller fight the dough-in drop it deliberately
        # planned for, and overshoot the rest temperature afterwards.
        #
        # on_stop still switches AutoMode off. That is where the step is
        # genuinely finished, and it is the right place for it.
        if self.kettle is not None:
            self.kettle.target_temp = getattr(self, "rest_temp", None) or self._float_prop(
                "Temp", 0
            )
        # The pre-heat is over: from here the target is the rest.
        self._preheating = False
        self._reset_preheat_stall()
        # Strike temperature is reached, so the brewer is about to dough in.
        # From here the tun must be assumed to contain grain - the flag goes
        # back before the first handful goes in, not after the step ends.
        self._set_grain_present(True)
        # And stop the recirculation, for two reasons at once. Grain should go
        # into a still tun rather than be drawn into a coil with no grain bed
        # in front of it; and because the coil is the only heat path on a
        # HERMS, stopping it is what bounds the overshoot from a fast ramp.
        if self.props.get("Stop_Pump_At_Strike", "Yes") != "No":
            self._set_pump_hold(True)
        # Remembered, so a Stop and Start does not forget that the malt may be
        # going in, restart the pump into the grain, and heat to strike again.
        self._waiting_for_malt = True
        # Asked before, at an earlier strike temperature (change_target)?
        again = bool(self.props.get(self.MALT_ASKED_PROP))
        self.props[self.MALT_ASKED_PROP] = True   # saved with the wait, below
        await self.record(self.WAITING_FOR_MALT_PROP, True)
        self.summary = ""
        await self.push_update()
        self._ask_for_malt(again)

    def _ask_for_malt(self, again=False):
        # Kept for a page opened later; taken down when the step is paused or
        # ends. Started again, it asks again (_resume_waiting_for_malt), with
        # `again` set.
        _kept_for(self, self.cbpi.notify(
            self.name,
            self._malt_question(again),
            **_step_id(self.cbpi, getattr(self, "id", None)),
            action=[NotificationAction("Next Step", self.NextStep)],
            **_keep(self.cbpi),
        ), "malt")

    #: The question for the malt where the step has no Notification of its own, and what an import gives it
    #: (upload_controller).
    MALT_WORDS = "The mash tun is at temperature. Add the malt."

    @staticmethod
    def _join_and(items):
        items = list(items)
        if len(items) < 3:
            return " and ".join(items)
        return ", ".join(items[:-1]) + " and " + items[-1]

    def _malt_question(self, again=False):
        """The question for the malt, one item a line, as the screens draw it as a list: the step's Notification, a
        sentence a line; the water salts and acids the recipe adds to the mash joined into "Add the malt, 5.00 g
        Gypsum and 3.00 g Calcium Chloride." when this is the dough-in and first asked (StepController.dough_in_additions)
        - with a custom Notification that has no "Add the malt.", or asked `again` when they may be in already, as their
        own line from dough_in_words ("If you haven't yet, add to the mash: ..."); then what NEXT does (_next_words).
        Said at the dough-in, where the brewer is, never by BrewStart, which runs while nobody is. The recipe keeps its
        Notification on one line, as the step editor's box is one line."""
        text = str(self.props.get("Notification", "") or "").strip() or self.MALT_WORDS
        lines = [s for s in re.split(r"(?<=[.!?])\s+", text) if s]
        stepper = getattr(self.cbpi, "step", None)
        joined = False
        if not again:
            additions = getattr(stepper, "dough_in_additions", None)
            if callable(additions):
                try:
                    salts = [s for s in (additions(self.id) or []) if s]
                except Exception as e:  # noqa: BLE001 - the question is asked all the same
                    logging.warning("Could not name the mash additions for %s: %s", self.name, e)
                    salts = []
                if salts and "Add the malt." in lines:
                    fresh = [s for s in salts if s not in text]
                    if fresh:
                        i = lines.index("Add the malt.")
                        lines[i] = "Add {}.".format(self._join_and(["the malt", *fresh]))
                    joined = True
        if not joined:
            words = None
            said = getattr(stepper, "dough_in_words", None)
            if callable(said):
                try:
                    words = said(self.id, again=again)
                except Exception as e:  # noqa: BLE001 - the question is asked all the same
                    logging.warning("Could not name the mash additions for %s: %s", self.name, e)
            if words and words not in text:
                lines.append(words)
        return "\n".join(lines + self._next_words())

    def _next_words(self):
        """What NEXT does, on the dough-in: it starts the rest, and where the step leaves the wort pump off
        (Stop_Pump_At_Strike Yes with a running kettle logic), says so. Nothing for a MashIn heating the strike water
        on another vessel (holds_water_for_brewer), whose NEXT starts no rest. Never raises."""
        try:
            stepper = getattr(self.cbpi, "step", None)
            holds = getattr(stepper, "holds_water_for_brewer", None)
            if callable(holds) and holds(self):
                return []
            pump = getattr(getattr(self, "kettle", None), "agitator", None)
            role = getattr(stepper, "pump_role", None)
            logic = getattr(getattr(self, "kettle", None), "instance", None)
            if (pump and callable(role) and role(pump) == "wort"
                    and self.props.get("Stop_Pump_At_Strike", "Yes") != "No"
                    and getattr(logic, "state", False) is True):
                return ["NEXT starts the rest. The wort pump stays off until you start it."]
            return ["NEXT starts the rest."]
        except Exception as e:  # noqa: BLE001 - the question is asked all the same
            logging.warning("Could not say what NEXT does for %s: %s", getattr(self, "name", "?"), e)
            return []

    async def change_target(self, temp):
        """Heat or hold to `temp` from now on, while the step runs.

        For the brew-day screen's USE and BACK TO on the strike water step, a
        MashInStep on the HLT (heating under `temp` by the strike water helper's
        cut, where it has one): its temperature changes after it has started,
        and a running step reads its target from what on_start worked out, not
        from Temp. If it had already reached the old temperature and asked its
        question (to move the strike water, or for the malt), that question is
        taken down from every page, the hold for the dough-in is let go, and the
        step asks again once its kettle reads the new temperature - at once if
        the water is already there, as the HLT can't cool it. Returns True when
        a question was taken down.
        """
        temp = float(temp)
        self.props["Temp"] = temp
        self.rest_temp = temp
        self.strike_temp = temp
        # The strike water step on the HLT heats under its strike where the strike water helper cuts it.
        cut = self._cut_heat_to()
        if cut is not None:
            self.strike_temp = cut
        self._preheating = False
        self._reset_preheat_stall()
        # The stall watch starts afresh from here. It doesn't look while the step waits for the water to be moved,
        # so what it saw last is as old as that wait, and its first look at a new, higher target would call the
        # whole wait a stall.
        self.reset_heat_watch()
        kettle = getattr(self, "kettle", None)
        if kettle is not None:
            try:
                await self.cbpi.kettle.set_target_temp(kettle.id, self.strike_temp)
            except Exception as e:  # noqa: BLE001 - the step's own target still moves
                logging.warning("Could not set %s's target: %s", kettle.name, e)
                kettle.target_temp = self.strike_temp
        asked = bool(getattr(self, "_waiting_for_malt", False))
        timer = getattr(self, "timer", None)
        if asked or (timer is not None and timer.is_running is True):
            if timer is not None:
                await timer.stop()
            self.timer = Timer(1, on_update=self.on_timer_update, on_done=self.on_timer_done)
        if asked:
            self._waiting_for_malt = False
            withdraw = getattr(getattr(self.cbpi, "step", None), "withdraw_step_prompt", None)
            if callable(withdraw):
                withdraw(self.id, "malt")
            self._set_pump_hold(False)
            self._set_grain_present(False)
            await self.record(self.WAITING_FOR_MALT_PROP, False)
            self.summary = "Waiting for Target Temp"
        await self.push_update()
        return asked

    def _cut_heat_to(self):
        """What this step heats its kettle to as the strike water step on the HLT, where the strike water helper heats
        the strike water under the strike in use (StrikeController.cut, the cut's step this one): its heat_to. None for
        any other MashIn, no cut, or no helper: the step heats to its own figure, as before."""
        strike = getattr(self.cbpi, "strike", None)
        find = getattr(strike, "cut", None)
        if not callable(find):
            return None
        try:
            found = find()
        except Exception as e:  # noqa: BLE001 - MashIn heats as before
            logging.warning("MashIn: no cut from the strike water: %s", e)
            return None
        if not isinstance(found, dict) or found.get("step") != self.id:
            return None
        try:
            value = float(found.get("heat_to"))
        except (TypeError, ValueError):
            return None
        return round(value, 1) if math.isfinite(value) else None

    def _limited(self, temp):
        """`temp` within MashIn's limits for water heated before the malt: never under the rest, at most
        MAX_STRIKE_RISE_C over it and never over MAX_STRIKE_ABS_C, in the brewery's unit. None for no number."""
        try:
            value = float(temp)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(value):
            return None
        fahrenheit = self.get_config_value("TEMP_UNIT", "C") != "C"
        rest = getattr(self, "rest_temp", None) or self._float_prop("Temp", 0)
        top = min(rest + self.MAX_STRIKE_RISE_C * (1.8 if fahrenheit else 1.0),
                  (self.MAX_STRIKE_ABS_C * 1.8 + 32) if fahrenheit else self.MAX_STRIKE_ABS_C)
        return round(max(rest, min(top, value)), 1)

    def _separate_strike_step_id(self):
        """ID of a separate strike water step on the HLT (BrewStart or an HLT MashIn) that heats the strike water
        before this dough-in MashInStep, or None."""
        strike = getattr(self.cbpi, "strike", None)
        if strike is None:
            return None
        find = getattr(strike, "strike_step_for", None)
        if callable(find):
            try:
                found = find(self.id)
                if found is not None and found != self.id:
                    return found
            except Exception as e:  # noqa: BLE001
                logging.warning("MashIn: could not check strike step: %s", e)
        cut_fn = getattr(strike, "cut", None)
        if callable(cut_fn):
            try:
                cut = cut_fn()
                if isinstance(cut, dict) and cut.get("step") not in (None, self.id):
                    return cut.get("step")
            except Exception as e:  # noqa: BLE001
                logging.warning("MashIn: could not check cut for separate strike step: %s", e)
        return None

    def _has_separate_strike_step(self):
        """Whether a separate strike water step on the HLT (BrewStart or an HLT MashIn) heats the strike water
        before this dough-in MashInStep. When True, MashInStep must never fall back to the uncut Grain_Sensor
        formula."""
        return self._separate_strike_step_id() is not None

    def _strike_step_heated_water(self):
        """Whether a separate strike water step on the HLT already completed and heated the strike water for this
        brew, so MashIn should enter the wait for malt directly instead of reheating through the HERMS coil.

        Returns False when there is no separate strike step, when that step has not finished (status != DONE), or
        when it was skipped completely cold (no heating/asked mark and Mash Tun sensor still cold, more than
        15 F / 8 C below rest_temp or unreadable) so MashIn never asks to add malt to cold water."""
        strike_id = self._separate_strike_step_id()
        if not strike_id:
            return False
        stepper = getattr(self.cbpi, "step", None)
        find = getattr(stepper, "find_by_id", None)
        if not callable(find):
            return False
        try:
            strike_step = find(strike_id)
        except Exception as e:  # noqa: BLE001
            logging.warning("MashIn: could not find strike step %s: %s", strike_id, e)
            return False
        if strike_step is None or getattr(strike_step, "status", None) != StepState.DONE:
            return False
        props = getattr(strike_step, "props", None)
        instance = getattr(strike_step, "instance", None)
        if props is not None:
            heated_keys = (
                getattr(type(instance), "HEATING_PROP", None) or "_brewstart_heating",
                getattr(type(instance), "ASKED_PROP", None) or "_brewstart_asked",
                "_heating",
                "_asked",
                self.WAITING_FOR_MALT_PROP,
                self.MALT_ASKED_PROP,
            )
            for key in heated_keys:
                try:
                    if props.get(key):
                        return True
                except Exception:  # noqa: BLE001
                    pass
        sensor_id = self.props.get("Sensor", None)
        if sensor_id:
            try:
                reading = self.get_sensor_value(sensor_id).get("value")
                value = float(reading)
            except Exception:  # noqa: BLE001
                value = float("nan")
            if math.isfinite(value):
                fahrenheit = self.get_config_value("TEMP_UNIT", "C") != "C"
                cold_margin = 15.0 if fahrenheit else 8.0
                if value >= self.rest_temp - cold_margin:
                    return True
        return False

    def _preheat(self):
        """The pre-heat for this step from the strike water helper (StrikeController.preheat_for), within MashIn's
        limits, or None: it isn't the recipe's dough-in MashIn on the mash tun, or the figures give none."""
        strike = getattr(self.cbpi, "strike", None)
        find = getattr(strike, "preheat_for", None)
        if not callable(find):
            return None
        try:
            found = find(self.id)
        except Exception as e:  # noqa: BLE001 - MashIn heats as before
            logging.warning("MashIn: no pre-heat from the strike water: %s", e)
            return None
        return None if found is None else self._limited(found)

    async def set_preheat(self, temp):
        """Move a running pre-heat to `temp` without touching Temp: for the strike changed once the water has moved
        (StrikeController), so only what MashIn heats the moved water to before the malt follows it. None: back to the
        rest. Within MashIn's limits. Does nothing once the malt has been asked for, as the target is the rest by
        then. Switches nothing: the kettle's target moves, and its logic, on or off, is left as it is. Returns True
        when the target moved."""
        if not self.running or getattr(self, "_waiting_for_malt", False):
            return False
        target = self._limited(temp if temp is not None else getattr(self, "rest_temp", None))
        if target is None:
            return False
        self.strike_temp = target
        self._preheating = temp is not None
        self.reset_heat_watch()
        self._reset_preheat_stall()
        # Its one-second timer, already counting for the old figure, waits for the new one instead.
        timer = getattr(self, "timer", None)
        if timer is not None and getattr(timer, "is_running", False) is True:
            await timer.stop()
            self.timer = Timer(1, on_update=self.on_timer_update, on_done=self.on_timer_done)
        kettle = getattr(self, "kettle", None)
        if kettle is not None:
            try:
                await self.cbpi.kettle.set_target_temp(kettle.id, target)
            except Exception as e:  # noqa: BLE001 - the step's own target still moves
                logging.warning("Could not set %s's target: %s", getattr(kettle, "name", "the kettle"), e)
                kettle.target_temp = target
        logging.info("MashIn: the pre-heat is now %s", target)
        await self.push_update()
        return True

    #: The pre-heat stopped short (_watch_preheat): {"short": degrees under its figure, "min": whole minutes it has
    #: not climbed}, or None. Read by the strike water helper for MashIn's row; it switches nothing.
    preheat_stall = None

    def _reset_preheat_stall(self):
        self.preheat_stall = None
        self._preheat_anchor = None

    def _watch_preheat(self, sensor_value, target):
        """Say so, on MashIn's row only (preheat_stall, and the log), when the pre-heat has stopped climbing within
        PREHEAT_STALL_WITHIN under its figure for PREHEAT_STALL_WINDOW: a HERMS that can only match the losses there
        would wait for the malt question for ever, as the stall watch is quiet so near the target. It switches
        nothing."""
        if not getattr(self, "_preheating", False):
            self._reset_preheat_stall()
            return
        try:
            value, goal = float(sensor_value), float(target)
        except (TypeError, ValueError):
            return
        if not (math.isfinite(value) and math.isfinite(goal)):
            return
        unit = "F" if self.get_config_value("TEMP_UNIT", "C") != "C" else "C"
        short = goal - value
        if short <= 0 or short > self.PREHEAT_STALL_WITHIN[unit]:
            self._reset_preheat_stall()
            return
        now = clock.now()
        anchor = getattr(self, "_preheat_anchor", None)
        if anchor is None or value >= anchor[0] + self.PREHEAT_STALL_RISE[unit]:
            self._preheat_anchor = (value, now)
            self.preheat_stall = None
            return
        waited = now - anchor[1]
        if waited < self.PREHEAT_STALL_WINDOW:
            return
        was = self.preheat_stall
        self.preheat_stall = {"short": round(short, 1), "min": int(waited // 60)}
        if was is None:
            logging.warning("MashIn: the pre-heat has stopped %.1f short of %s for %d minutes", short, goal,
                            int(waited // 60))

    def clock_moved(self, seconds):
        super().clock_moved(seconds)
        anchor = getattr(self, "_preheat_anchor", None)
        if anchor is not None:
            self._preheat_anchor = (anchor[0], anchor[1] + seconds)

    def _water_ready(self, sensor_value, target):
        """Has the water reached what MashIn heats it to before it asks for the malt? A pre-heat over the rest once
        the probe reads it to within PREHEAT_REACHED_WITHIN; the rest, or MashIn's own Grain_Sensor strike, within
        CraftBeerPi's usual tolerance (target_reached), as before."""
        rest = getattr(self, "rest_temp", None) or self._float_prop("Temp", 0)
        try:
            value, goal = float(sensor_value), float(target)
        except (TypeError, ValueError):
            return False
        if not (math.isfinite(value) and math.isfinite(goal)):
            return False
        if not getattr(self, "_preheating", False) or goal <= rest + 0.05:
            return self.target_reached(value, goal)
        unit = "F" if self.get_config_value("TEMP_UNIT", "C") != "C" else "C"
        return value >= goal - self.PREHEAT_REACHED_WITHIN[unit]

    async def on_timer_update(self, timer, seconds):
        await self.push_update()

    async def on_start(self):
        self.AutoMode = True if self.props.get("AutoMode", "No") == "Yes" else False
        self.kettle = self.get_kettle(self.props.get("Kettle", None))
        self.rest_temp = self._float_prop("Temp", 0)
        self._waiting_for_malt = bool(self.props.get(self.WAITING_FOR_MALT_PROP, False))
        self._reset_preheat_stall()
        if self._waiting_for_malt:
            await self._resume_waiting_for_malt()
            return
        # Once a separate strike water step on the HLT (BrewStart or an HLT MashIn) has heated and moved the strike
        # water, MashIn does not reheat it through the HERMS coil: it enters the wait for malt directly with the
        # wort pump held off, target at the rest, and lets the leftover strike-cut HLT water bring the mash up to
        # rest once the brewer starts the wort pump in the first rest.
        if self._strike_step_heated_water():
            logging.info("MashIn: strike water already heated by a separate strike water step; skipping coil "
                         "reheat and asking for malt at %s", self.rest_temp)
            again = bool(self.props.get(self.MALT_ASKED_PROP))
            await self._enter_waiting_for_malt(again=again)
            return
        # If a separate strike water step exists but did not heat the water (for example, skipped completely cold),
        # do not ask to add malt to cold water and never fall back to the uncut Grain_Sensor formula: heat to rest.
        if self._has_separate_strike_step():
            self._preheating = False
            self.strike_temp = self.rest_temp
            logging.info("MashIn: heating to the rest temperature %s (separate strike water step did not heat "
                         "the water; skipping uncut Grain_Sensor fallback)", self.rest_temp)
        else:
            preheat = self._preheat()
            self._preheating = preheat is not None
            if preheat is not None:
                self.strike_temp = preheat
                logging.info("MashIn: heating the strike water to %s before the malt, for the strike in use", preheat)
            else:
                cut = self._cut_heat_to()
                if cut is not None:
                    self.strike_temp = cut
                    logging.info("MashIn: heating the strike water to %s, under its %s strike, so the water left in the "
                                 "HLT brings the mash up to its rest rather than past it", cut, self.rest_temp)
                else:
                    self.strike_temp = self._strike_target(self.rest_temp)
        if self.kettle is not None:
            self.kettle.target_temp = self.strike_temp
        # Tell the kettle logic the tun holds only water.
        #
        # A HERMS band is a compromise between ramp rate and not cooking
        # enzymes in the coil, and until the grain goes in there are no enzymes
        # to cook - so that compromise is being paid for nothing, and it is
        # paid almost entirely on the final few degrees where the outer loop
        # eases the HLT back down. Measured on a 30 L / 6.5 kW rig: 13.6 of the
        # 64 minutes to reach a 163 F strike went on the last 5 F.
        #
        # Only a logic that understands the flag does anything with it, and the
        # flag says what is true rather than what to do, so a logic that has
        # never heard of it is unaffected.
        self._set_grain_present(False)
        if self.AutoMode == True:
            await self.setAutoMode(True)
            # Again, now that the logic is on. Switching it on builds a new
            # instance (BasicController.start), so the flag set above lands
            # on the old one, or on none, and the new one would start believing
            # the tun held grain - MashIn_Pump_Within and MashIn_DeltaTemp would
            # do nothing. The first call stays for a logic that was already
            # running, which setAutoMode leaves alone.
            self._set_grain_present(False)
        self.summary = "Waiting for Target Temp"
        if self.cbpi.kettle is not None and self.timer is None:
            self.timer = Timer(
                1, on_update=self.on_timer_update, on_done=self.on_timer_done
            )
        await self.push_update()

    async def _enter_waiting_for_malt(self, again=False):
        """Enter the wait for the malt cleanly: target at the rest temperature,
        grain_present True, wort pump held off (when Stop_Pump_At_Strike != No,
        handed to the kettle logic via preset before it starts and recorded with
        StepController so the first rest asks for the wort pump), persisted so a
        Stop/Start or restart resumes the wait, and ask for the malt."""
        self.strike_temp = self.rest_temp
        self._preheating = False
        self._reset_preheat_stall()
        if self.kettle is not None:
            self.kettle.target_temp = self.rest_temp
        hold = self.props.get("Stop_Pump_At_Strike", "Yes") != "No"
        flags = {"grain_present": True}
        if hold:
            flags["pump_hold"] = True
        # On a logic still running, now; on the one started below, from the
        # moment it exists.
        self._set_grain_present(True)
        if hold:
            self._set_pump_hold(True)
        if self.AutoMode == True:
            await self.setAutoMode(True, preset=flags)
        self._waiting_for_malt = True
        self.props[self.MALT_ASKED_PROP] = True
        await self.record(self.WAITING_FOR_MALT_PROP, True)
        self.summary = ""
        if self.cbpi.kettle is not None and self.timer is None:
            self.timer = Timer(
                1, on_update=self.on_timer_update, on_done=self.on_timer_done
            )
        await self.push_update()
        self._ask_for_malt(again=again)

    async def _resume_waiting_for_malt(self):
        """Back to the wait for the malt, as the step was when it stopped.

        The water had reached strike: the target is the rest temperature, the
        tun is taken to hold grain, and the pump is held if the step holds it at
        strike - handed to the kettle logic before it runs, because a logic
        that has been stopped starts as a new instance, and one told afterwards
        may already have switched the pump on. Then the prompt again: a restart,
        or another page, may not have it. It asked for the malt when the wait
        began, so the mash additions may be in already (_malt_question).
        """
        await self._enter_waiting_for_malt(again=True)

    def _float_prop(self, name, default):
        """A numeric property, without truncating the fraction away.

        Kept as a thin alias so MashInStep reads the same as it did; the real
        implementation is on CBPiStep, where every step can reach it.
        """
        return super()._float_prop(name, default)

    def _set_grain_present(self, present):
        """Tell the kettle logic whether the tun holds grain.

        Stated as a fact about the vessel rather than an instruction to the
        controller, so a logic that has never heard of it is unaffected and a
        logic that has can decide for itself what to do. Never raises: a step
        must not fail because a controller does not implement an optimisation.
        """
        self._tell_logic("grain_present", bool(present))

    def _set_pump_hold(self, hold):
        """Ask the kettle logic for no flow.

        Separate from grain_present because they are different facts: one is
        about what is in the vessel, the other is about what the step needs the
        rig to do right now. Held, the pump is the brewer's to start again
        once the grain is in: the next step that wants it asks him
        (StepController.pump_stopped).
        """
        self._tell_logic("pump_hold", bool(hold))
        if hold:
            stepper = getattr(self.cbpi, "step", None)
            stopped, role = getattr(stepper, "pump_stopped", None), getattr(stepper, "pump_role", None)
            pump = getattr(getattr(self, "kettle", None), "agitator", None)
            # The grain goes into the mash tun: its wort pump; not the HLT's, for a MashIn heating the strike water.
            if callable(stopped) and callable(role) and pump and role(pump) == "wort":
                stopped(pump)

    def _tell_logic(self, name, value):
        try:
            kettle = getattr(self, "kettle", None)
            instance = getattr(kettle, "instance", None) if kettle else None
            if instance is not None:
                setattr(instance, name, value)
        except Exception as e:  # noqa: BLE001
            logging.warning("Could not set %s: %s", name, e)

    def _grain_and_water(self):
        """(kg of grain, litres of mash water) the strike is worked out from: the recipe's own figures, its
        mash_numbers' grain_kg and infuse_l (BeerSmith's, or given on Brew Day or in the recipe editor), each where the
        recipe has it, so the step never works from a second copy that could disagree with it; its own Grain_Kg and
        Mash_Water only where the recipe has none (one built on Brew Steps, or imported without them). Raises
        ValueError for a figure of its own that isn't a number."""
        stepper = getattr(self.cbpi, "step", None)
        basic = getattr(stepper, "basic_data", None)
        numbers = basic.get("mash_numbers") if isinstance(basic, dict) else None
        numbers = numbers if isinstance(numbers, dict) else {}

        def figure(field, prop):
            try:
                value = float(numbers.get(field))
            except (TypeError, ValueError):
                value = None
            if value is not None and value > 0:
                return value
            return float(self.props.get(prop, 0) or 0)

        return figure("grain_kg", "Grain_Kg"), figure("infuse_l", "Mash_Water")

    def _strike_target(self, rest_temp):
        """Water temperature to heat to, so the mash lands on rest_temp.

        Doughing in drops the mash by several degrees and no feedback controller
        can prevent it - the heat is gone before the sensor reads it. The grain
        mass is in the recipe and the grain is at room temperature, so the drop
        is predictable and can be pre-empted. Measured on a simulated HERMS: an
        8.7 F drop becomes 1.1 F.

        Falls back to the rest temperature whenever anything needed is missing or
        implausible. That is the important half: a strike temperature computed
        from a mistyped grain bill would scald the enzymes before the grain ever
        went in, so this declines rather than guesses, and is clamped even when
        it does answer.
        """
        try:
            grain_kg, water_l = self._grain_and_water()
        except (TypeError, ValueError):
            return rest_temp
        if grain_kg <= 0 or water_l <= 0:
            return rest_temp

        sensor_id = self.props.get("Grain_Sensor", None)
        if not sensor_id:
            return rest_temp
        try:
            grain_temp = self.get_sensor_value(sensor_id).get("value")
        except Exception:
            return rest_temp
        if grain_temp is None:
            return rest_temp

        fahrenheit = self.get_config_value("TEMP_UNIT", "C") != "C"
        scale = 1.8 if fahrenheit else 1.0
        result = strike_temperature(
            rest_temp,
            grain_kg,
            grain_temp,
            water_l,
            max_rise=self.MAX_STRIKE_RISE_C * scale,
            absolute_max=(self.MAX_STRIKE_ABS_C * 1.8 + 32) if fahrenheit
            else self.MAX_STRIKE_ABS_C,
        )
        if not result.ok:
            logging.info(
                "MashIn: heating to the rest temperature, no strike calculation (%s)",
                result.reason,
            )
            return rest_temp

        strike = round(result.temperature, 1)
        self.cbpi.notify(
            self.name,
            "Heating to {}{} so the mash lands on {}{} after {} kg of grain at "
            "{}{} goes in.{}".format(
                strike, "F" if fahrenheit else "C",
                rest_temp, "F" if fahrenheit else "C",
                grain_kg, round(grain_temp, 1), "F" if fahrenheit else "C",
                " Clamped to the safety limit - check the grain bill."
                if result.clamped else "",
            ),
            NotificationType.WARNING if result.clamped else NotificationType.INFO,
        )
        return strike

    async def on_stop(self):
        await self.timer.stop()
        self.summary = ""
        # Hand the rig back exactly as it was found, whether this step finished
        # normally or was aborted. Leaving either flag set would silently give
        # the next rest a mash-in band or a stopped pump.
        self._set_grain_present(True)
        self._set_pump_hold(False)
        if self.AutoMode == True:
            await self.setAutoMode(False)
        await self.push_update()

    async def run(self):
        while self.running == True:
            await asyncio.sleep(1)
            # Waiting for the malt: strike was reached, and nothing more
            # happens here until the brewer presses Next.
            if getattr(self, "_waiting_for_malt", False):
                continue
            sensor_value = self.get_sensor_value(self.props.get("Sensor", None)).get(
                "value"
            )
            # The strike temperature, which equals the rest temperature whenever
            # there is no grain bill to compensate for.
            target = getattr(self, "strike_temp", None)
            if target is None:
                target = self._float_prop("Temp", 0)
            if self.timer.is_running is not True:
                self.note_heat_progress(sensor_value, target)
                self._watch_preheat(sensor_value, target)
            if self._water_ready(sensor_value, target) and self.timer.is_running is not True:
                self.timer.start()
                self.timer.is_running = True
        await self.push_update()
        return StepResult.DONE

    async def reset(self):
        self.timer = Timer(
            1, on_update=self.on_timer_update, on_done=self.on_timer_done
        )

    async def setAutoMode(self, auto_state, preset=None):
        """Switch the kettle logic on or off.

        `preset`: attributes a logic started here has before it runs - see
        KettleController.start. Used to resume a dough-in with the pump held.
        """
        try:
            if (
                self.kettle.instance is None or self.kettle.instance.state == False
            ) and (auto_state is True):
                if preset:
                    await self.cbpi.kettle.start(self.kettle.id, preset=preset)
                    await self.cbpi.kettle.push_udpate()
                else:
                    await self.cbpi.kettle.toggle(self.kettle.id)
            elif (
                self.kettle.instance is not None
                and self.kettle.instance.state == True
            ) and (auto_state is False):
                await self.cbpi.kettle.stop(self.kettle.id)
            await self.push_update()

        except Exception as e:
            logging.error(
                "Failed to switch on KettleLogic {} {}".format(self.kettle.id, e)
            )


@parameters(
    [
        Property.Number(
            label="Timer", description="Time in Minutes", configurable=True
        ),
        Property.Number(label="Temp", configurable=True),
        Property.Sensor(label="Sensor"),
        Property.Kettle(label="Kettle"),
        Property.Select(
            label="AutoMode",
            options=["Yes", "No"],
            # See MashInStep: a step made in an editor switches its kettle on.
            default_value="Yes",
            description="Switch Kettlelogic automatically on and off -> Yes",
        ),
    ]
)
class MashStep(CBPiStep):

    @action("Start Timer", [])
    async def start_timer(self):
        if self.timer.is_running is not True:
            self.cbpi.notify(self.name, "Timer started", NotificationType.INFO)
            self.timer.start()
            self.timer.is_running = True
        else:
            self.cbpi.notify(
                self.name, "Timer is already running", NotificationType.WARNING
            )

    @action("Add 5 Minutes to Timer", [])
    async def add_timer(self):
        if self.timer.is_running == True:
            self.cbpi.notify(self.name, "5 Minutes added", NotificationType.INFO)
            await self.timer.add(300)
        else:
            self.cbpi.notify(
                self.name, "Timer must be running to add time", NotificationType.WARNING
            )

    async def on_timer_done(self, timer):
        self.summary = ""
        # Guarded because get_kettle() returns None for a deleted or unset kettle -
        # every on_start in this file already checks, but the timer callbacks did
        # not. Raising here would skip both the notification and the next() call
        # below, wedging the profile on a step that has actually finished.
        if self.kettle is not None:
            self.kettle.target_temp = 0
        if self.AutoMode == True:
            await self.setAutoMode(False)
        self.cbpi.notify(self.name, "Step finished", NotificationType.SUCCESS)
        # The rest is over, so recorded progress must not survive into a later run
        # of the same step.
        self.clear_progress()

        await self.next()

    async def on_timer_update(self, timer, seconds):
        self.summary = Timer.format_time(seconds)
        await self.note_progress(seconds, self._int_prop("Timer", 0) * 60)
        await self.push_update()

    async def on_start(self):
        self.AutoMode = True if self.props.get("AutoMode", "No") == "Yes" else False
        self.kettle = self.get_kettle(self.props.Kettle)
        if self.kettle is not None:
            self.kettle.target_temp = self._float_prop("Temp", 0)
        if self.AutoMode == True:
            await self.setAutoMode(True)
        await self.push_update()

        if self.cbpi.kettle is not None and self.timer is None:
            self.timer = Timer(
                self.remaining_for(self._int_prop("Timer", 0) * 60),
                on_update=self.on_timer_update,
                on_done=self.on_timer_done,
            )
        elif self.cbpi.kettle is not None:
            try:
                if self.timer.is_running == True:
                    self.timer.start()
            except:
                pass

        self.summary = "Waiting for Target Temp"
        await self.push_update()

    async def on_stop(self):
        await self.timer.stop()
        self.summary = ""
        if self.AutoMode == True:
            await self.setAutoMode(False)
        await self.push_update()

    async def reset(self):
        self.timer = Timer(
            self._int_prop("Timer", 0) * 60,
            on_update=self.on_timer_update,
            on_done=self.on_timer_done,
        )

    async def run(self):
        while self.running == True:
            await asyncio.sleep(1)
            sensor_value = self.get_sensor_value(self.props.get("Sensor", None)).get(
                "value"
            )
            if self.timer.is_running is not True:
                self.note_heat_progress(sensor_value, self.props.get("Temp", 0))
            if (
                self.target_reached(sensor_value, self._float_prop("Temp", 0))
                and self.timer.is_running is not True
            ):
                self.timer.start()
                self.timer.is_running = True
                self.cbpi.notify(
                    self.name,
                    "Timer started. Estimated completion: {}".format(
                        _completion_time(self.timer, self.cbpi)
                    ),
                    NotificationType.INFO,
                )
        return StepResult.DONE

    async def setAutoMode(self, auto_state):
        try:
            if (
                self.kettle.instance is None or self.kettle.instance.state == False
            ) and (auto_state is True):
                await self.cbpi.kettle.toggle(self.kettle.id)
            elif (
                self.kettle.instance is not None
                and self.kettle.instance.state == True
            ) and (auto_state is False):
                await self.cbpi.kettle.stop(self.kettle.id)
            await self.push_update()

        except Exception as e:
            logging.error(
                "Failed to switch on KettleLogic {} {}".format(self.kettle.id, e)
            )


#: What a sparge step says once the sparge water is ready, when its
#: Notification is blank: one item a line, as the screens draw it as a list.
#: {temp} is the step's temperature with its unit, {pumps} names the pumps off
#: for the brewer's hoses ("both pumps", "the HLT pump", "the wort pump", or
#: "the pumps" when none are off), and {timer} adds " and starts the sparge
#: timer" when the step has a timer.
SPARGE_READY_TEXT = (
    "The sparge water is at {temp}.\n"
    "Set the hoses or valves, then start {pumps} by hand.\n"
    "SPARGE STARTED turns the HLT's AUTO off{timer}.")
#: And what it says at once when it heats nothing: no HLT, or no temperature.
#: Sparge started then leaves the HLT's AUTO alone.
SPARGE_NOW_TEXT = "Set the hoses or valves, then start {pumps} by hand."
#: Said as Sparge started switches the HLT's AUTO off.
SPARGE_HLT_OFF_TEXT = "HLT is off."
#: The pumps a sparge step finds off, as words for "start {pumps} by hand".
SPARGE_PUMPS_OFF = {
    ("hlt", "wort"): "both pumps",
    ("hlt",): "the HLT pump",
    ("wort",): "the wort pump",
}
#: Full-sentence form appended when a sparge step has its own Notification.
_SPARGE_PUMPS_OFF_SENTENCE = {
    ("hlt", "wort"): "Both pumps are off.",
    ("hlt",): "The HLT pump is off.",
    ("wort",): "The wort pump is off.",
}


@parameters(
    [
        Property.Number(
            label="Timer",
            description="Minutes, counted from when you press Sparge started. 0: until Next Step",
            configurable=True,
        ),
        Property.Number(
            label="Temp",
            description=("Sparge water temperature: the HLT heats to it and holds it until you press "
                         "Sparge started. Blank: the HLT is left alone"),
            configurable=True,
        ),
        Property.Kettle(label="Kettle", description="The hot liquor tank, which heats the sparge water"),
        Property.Sensor(label="Sensor", description="The HLT's sensor. Blank: its kettle's"),
        Property.Kettle(
            label="Mash_Tun",
            description="Its AUTO goes off as the step starts, and its pump with it, so its pump is yours",
        ),
        Property.Text(
            label="Notification",
            configurable=True,
            description="What to say when the sparge water is ready. Blank: set the hoses and start the pumps",
        ),
    ]
)
class SpargeStep(CBPiStep):
    """Heat the sparge water, then leave the sparge to the brewer.

    The sparge water has to reach temperature before wort goes over to the
    boil kettle, and the sparge may be a fly or a batch sparge, with the wort
    pump run by hand. As a MashStep on the mash tun, its HERMS would run on,
    the wort pump with it from the step's first second, and the wort would go
    over while the HLT was still on its way up from the mash.

    So, as this step starts:
    - the mash tun's AUTO goes off. Its HERMS stops, and the wort pump with it:
      from here both pumps are the brewer's, for a fly or a batch sparge;
    - the HLT heats on its own AUTO to the step's temperature, and holds it.
    When the HLT is there, a prompt titled with the step's name says the sparge
    water is ready, and waits on every page for Sparge started. Pressing it
    switches the HLT's AUTO off, so its element can't run as the HLT empties
    rather than holding the water at temperature through the sparge, and
    starts the step's timer; with no timer, the step runs until Next Step.
    From then on a Stop
    and Start, or Resume after a restart, doesn't heat the HLT again. As the
    step ends - its timer, Next Step or Stop - the HLT's AUTO goes off, even if
    the brewer switched it on again; the pumps are as below. With no HLT, or
    its temperature blank, the step leaves the HLT's heat alone and asks at
    once.

    The pumps are off whenever the brewer has hoses or valves to change. As
    the step starts, the wort pump - the mash tun's - is
    switched off too, should it run by hand rather than under the HERMS: its
    hoses go over from recirculating to the runoff. The HLT pump keeps the HLT
    stirred while it heats, and is switched off when the water is ready, or as
    the step asks at once: its hose goes over to the mash tun. Each once a run
    of the step (HOSES_PROP), so a Stop and Start never stops a pump the
    brewer has since started by hand. The prompt says which pumps are off.

    A mash out through the coil before the sparge is a Mash Out step: the mash
    tun's HERMS at about 168 F, which an import adds when the recipe has none
    (AddMashOutStep). Being a runoff step (StepController._collects_wort), this
    one asks for first-wort hops as it starts, makes the HLT pump the brewer's
    (cbpi/extension/hltpump), which switches it off as the step ends - its time
    up or Next Step - leaving the wort pump to finish the runoff.
    """

    #: Kept with the step once the brewer has pressed Sparge started, so a Stop
    #: and Start, or a restart, carries on with the sparge instead of asking
    #: again (record()).
    STARTED_PROP = "_sparge_started"
    #: The pumps already switched off this run of the step for the brewer's
    #: hoses: "wort" as it starts, "hlt" when the water is ready (record()).
    HOSES_PROP = "_hoses"

    async def SpargeStarted(self, **kwargs):
        step = self.cbpi.step.find_by_id(self.id)
        if (step is None or step.instance is not self
                or step.status != StepState.ACTIVE or not self.running):
            logging.info("Ignoring an old sparge acknowledgement for %s", self.id)
            return
        if not getattr(self, "_started", False):
            await self._start_sparge()

    async def on_start(self):
        self.kettle = self.get_kettle(self.props.get("Kettle", None))
        self.temp = self._float_prop("Temp", 0)
        # With no HLT or no temperature it heats nothing, and asks at once. A
        # target of 0 would also be the no-target warning (cbpi/extension/notarget).
        self._heats = self.kettle is not None and self.temp > 0
        self._asked = False
        self._started = bool(self.props.get(self.STARTED_PROP, False))
        # The mash tun's logic first: stopping PID_HERMS puts back the HLT
        # target it found, and the sparge temperature must come after that.
        await self._stop_mash_tun()
        if not self._started:
            # Its hoses go over from recirculating to the runoff.
            mt = self._mash_tun()
            await self._hose_off("wort", getattr(mt, "agitator", None) if mt is not None else None)
        # Once the sparge has started the HLT's heat is over: a Stop and Start,
        # or Resume after a restart, leaves it off.
        if self._heats and not self._started:
            self.kettle.target_temp = self.temp
            await self._hlt_auto(True)
        minutes = self._int_prop("Timer", 0)
        if self.timer is None and minutes > 0:
            self.timer = Timer(
                self.remaining_for(minutes * 60),
                on_update=self.on_timer_update,
                on_done=self.on_timer_done,
            )
        if self._started:
            await self._start_sparge(resumed=True)
        else:
            self.summary = "Waiting for Target Temp" if self._heats else ""
        await self.push_update()

    def _mash_tun(self):
        """The mash tun: Mash_Tun, else as the hltpump extension finds it; never the HLT."""
        mt_id = self.props.get("Mash_Tun", None)
        mt = self.get_kettle(mt_id) if mt_id else None
        if mt is None:
            try:
                from cbpi.extension.hltpump import kettle_roles

                mt = kettle_roles(self.cbpi)["mt"]
            except Exception:  # noqa: BLE001 - none then
                mt = None
        return None if mt is None or mt is self.kettle else mt

    async def _stop_mash_tun(self):
        """Switch the mash tun's AUTO off, so its HERMS stops and its pump is the brewer's."""
        mt = self._mash_tun()
        if mt is None:
            return
        instance = getattr(mt, "instance", None)
        if instance is None or getattr(instance, "state", False) is not True:
            return
        try:
            await self.cbpi.kettle.stop(mt.id)
            logging.info("Sparge: the mash tun's AUTO is off, so its pump is the brewer's")
        except Exception as e:  # noqa: BLE001
            logging.error("Sparge: could not switch the mash tun's AUTO off: %s", e)

    async def _hlt_auto(self, on):
        """The HLT's AUTO on or off - only when this step heats it."""
        kettle = self.kettle
        if kettle is None or not getattr(self, "_heats", False):
            return
        try:
            running = kettle.instance is not None and kettle.instance.state is True
            if on and not running:
                await self.cbpi.kettle.toggle(kettle.id)
            elif not on and running:
                await self.cbpi.kettle.stop(kettle.id)
        except Exception as e:  # noqa: BLE001
            logging.error("Sparge: could not switch the HLT's AUTO %s: %s", "on" if on else "off", e)

    def _degrees(self):
        unit = str(self.get_config_value("TEMP_UNIT", "C") or "C").upper()
        value = round(float(self.temp), 1)
        text = str(int(value)) if value == int(value) else "{:.1f}".format(value)
        return "{} °{}".format(text, "F" if unit.startswith("F") else "C")

    async def _ask_ready(self, heated=True):
        """The sparge water is ready - or nothing heats it: the HLT pump off for
        its hose, then ask, on every page, until Sparge started."""
        self._asked = True
        self.summary = ""
        await self._hose_off("hlt", self._hlt_pump_id())
        off = self._pumps_off()
        text = str(self.props.get("Notification", "") or "").strip()
        if text:
            sentence = _SPARGE_PUMPS_OFF_SENTENCE.get(off, "")
            text = "{} {}".format(text, sentence) if sentence else text
        else:
            pumps = SPARGE_PUMPS_OFF.get(off, "the pumps")
            if heated:
                timer = " and starts the sparge timer" if self.timer is not None else ""
                text = SPARGE_READY_TEXT.format(temp=self._degrees(), pumps=pumps, timer=timer)
            else:
                text = SPARGE_NOW_TEXT.format(pumps=pumps)
                if self.timer is not None:
                    text += "\nSPARGE STARTED starts the sparge timer."
        # Kept for a page opened later; taken down when the step is paused or
        # ends, and asked again when it starts again.
        _kept_for(self, self.cbpi.notify(
            self.name, text,
            action=[NotificationAction("Sparge started", self.SpargeStarted)],
            **_keep(self.cbpi),
            **_step_id(self.cbpi, getattr(self, "id", None)),
        ), "sparge")

    def _hlt_pump_id(self):
        """The HLT's pump: its kettle's agitator, else the HLT's as the hltpump extension finds it."""
        if self.kettle is not None:
            return getattr(self.kettle, "agitator", None) or None
        try:
            from cbpi.extension.hltpump import find_hlt

            hlt = find_hlt(self.cbpi)
        except Exception:  # noqa: BLE001 - none then
            return None
        return getattr(hlt, "agitator", None) or None if hlt is not None else None

    async def _hose_off(self, which, pump_id):
        """Switch a pump off for the brewer to move its hose: once a run of the
        step, whether or not it was running. True if it was switched off."""
        done = list(self.props.get(self.HOSES_PROP, None) or [])
        if which in done:
            return False
        await self.record(self.HOSES_PROP, done + [which])
        if not pump_id:
            return False
        try:
            from cbpi.extension.hltpump import pump_off

            switched = await pump_off(self.cbpi, pump_id)
        except Exception as e:  # noqa: BLE001 - the sparge goes on
            logging.error("Sparge: could not switch the %s pump off: %s", which, e)
            return False
        if switched:
            logging.info("Sparge: the %s pump is off, for the brewer to move its hose", which)
        return switched

    def _pumps_off(self):
        """Which of the HLT pump and the wort pump are off now, as a key of SPARGE_PUMPS_OFF."""
        mt = self._mash_tun()
        found = (("hlt", self._hlt_pump_id()), ("wort", getattr(mt, "agitator", None) if mt is not None else None))
        off = []
        for which, pump_id in found:
            pump = self.cbpi.actor.find_by_id(pump_id) if pump_id else None
            if pump is not None and getattr(getattr(pump, "instance", None), "state", False) is not True:
                off.append(which)
        if len(off) == 2 and found[0][1] == found[1][1]:
            return ("wort",)
        return tuple(off)

    async def _start_sparge(self, resumed=False):
        self._started = True
        if not resumed:
            await self.record(self.STARTED_PROP, True)
            # The element off once the sparge starts, so it
            # can't run as the HLT empties.
            await self._hlt_auto(False)
        if self.timer is not None:
            self.timer.start()
            self.timer.is_running = True
        else:
            self.summary = ""
        if not resumed:
            said = []
            if getattr(self, "_heats", False):
                said.append(SPARGE_HLT_OFF_TEXT)
            if self.timer is not None:
                # its end on CraftBeerPi's clock; where that can't be worked out, only that it has started
                ends = _completion_time(self.timer, self.cbpi)
                said.append("The sparge timer has started." if ends == "unknown" else "The sparge timer ends ~{}.".format(ends))
            if said:
                self.cbpi.notify(self.name, " ".join(said), NotificationType.INFO)
        await self.push_update()

    async def on_timer_update(self, timer, seconds):
        self.summary = Timer.format_time(seconds)
        await self.note_progress(seconds, self._int_prop("Timer", 0) * 60)
        await self.push_update()

    async def on_timer_done(self, timer):
        self.summary = ""
        await self._hlt_auto(False)
        if getattr(self, "_heats", False):
            self.kettle.target_temp = 0
        for prop in (self.STARTED_PROP, self.HOSES_PROP):
            if prop in self.props:
                try:
                    del self.props[prop]
                except Exception:  # noqa: BLE001
                    self.props[prop] = None
        self.cbpi.notify(self.name, "Step finished", NotificationType.SUCCESS)
        self.clear_progress()
        await self.next()

    async def on_stop(self):
        if self.timer is not None:
            await self.timer.stop()
        self.summary = ""
        await self._hlt_auto(False)
        await self.push_update()

    async def reset(self):
        minutes = self._int_prop("Timer", 0)
        self.timer = Timer(
            minutes * 60, on_update=self.on_timer_update, on_done=self.on_timer_done
        ) if minutes > 0 else None

    async def run(self):
        while self.running == True:
            # Brewing time, so a simulator at any speed finds the water ready
            # at the same brewing moment.
            await clock.sleep(1)
            if self._started or self._asked:
                continue
            sensor = self.props.get("Sensor", None) or getattr(self.kettle, "sensor", None)
            if not self._heats or not sensor:
                # Nothing heated, or nothing to read it with: the sparge is the
                # brewer's at once, with no word of a temperature.
                await self._ask_ready(heated=False)
                await self.push_update()
                continue
            value = self.get_sensor_value(sensor).get("value")
            self.note_heat_progress(value, self.temp)
            if self.target_reached(value, self.temp):
                await self._ask_ready()
                await self.push_update()
        return StepResult.DONE


@parameters(
    [Property.Number(label="Timer", description="Time in Minutes", configurable=True)]
)
class WaitStep(CBPiStep):

    async def on_timer_done(self, timer):
        self.summary = ""
        # Over: its time must not carry into a later run of it.
        self.clear_progress()
        await self.next()

    async def on_timer_update(self, timer, seconds):
        self.summary = Timer.format_time(seconds)
        # Kept, like a mash rest's, so a restart carries on with what is left
        # rather than running the whole stand again.
        await self.note_progress(seconds, self._int_prop("Timer", 0) * 60)
        await self.push_update()

    async def on_start(self):
        if self.timer is None:
            self.timer = Timer(
                self.remaining_for(self._int_prop("Timer", 0) * 60),
                on_update=self.on_timer_update,
                on_done=self.on_timer_done,
            )
        self.timer.start()

    async def on_stop(self):
        await self.timer.stop()
        self.summary = ""
        await self.push_update()

    async def reset(self):
        self.timer = Timer(
            self._int_prop("Timer", 0) * 60,
            on_update=self.on_timer_update,
            on_done=self.on_timer_done,
        )

    async def run(self):
        while self.running == True:
            await asyncio.sleep(1)
        return StepResult.DONE


def _fmt_temp(value):
    """170.0 -> "170", 170.5 -> "170.5"."""
    return ("%.1f" % value).rstrip("0").rstrip(".")


@parameters(
    [
        Property.Number(
            label="Timer", description="Minutes the stand lasts", configurable=True
        ),
        Property.Number(
            label="Temp",
            configurable=True,
            description="The whirlpool temperature. If the wort falls more than "
            "2 C / 3.6 F below it during the stand, you are asked whether to "
            "heat it back and hold it there until the stand ends. Blank: never "
            "asked.",
        ),
        Property.Kettle(
            label="Kettle",
            description="The kettle the wort stands in - the boil kettle.",
        ),
    ]
)
class WhirlpoolStep(WaitStep):
    """A whirlpool or hop stand: a timed wait in the boil kettle, kept warm on request.

    A stand that is only a timer lets the wort lose about 18 F over 20
    minutes with nothing watching it.

    So if the wort falls more than 2 C / 3.6 F below Temp, the brewer is
    asked, once a stand, in a prompt kept until it is answered: heat it back
    and hold it there until the stand ends? Heat and hold sets a hold on the
    kettle's logic - its Hold a temperature where the logic has one, else the
    kettle's target, as for BoilPower from 0.0.3.post7 - and then switches the
    logic on: in that order, so the logic never runs a moment without its hold,
    which would be a boil. When the stand ends, or is stopped or skipped, the
    logic is switched off and then the hold cleared - the target put back to
    the one the stand found - so the chill that follows starts with the
    element off, and the kettle switched on later boils. Stopped and started
    again, the stand holds again without asking.

    The stand's time runs on while the wort reheats: the stand lasts what the
    recipe says.
    """

    # How far below Temp counts as cooled too far: BoilPower's own band for
    # "meaningfully below" (its BOIL_EXIT_DROP_C), where its hold heats again.
    COOLED_C = 2.0

    # Per stand. Class defaults, so a step built without __init__ has them;
    # only immutable values.
    _asked = False  # the question is on show, or was answered
    _prompt_id = None
    _declined = False  # the brewer said No
    _hold_wanted = False  # the brewer said Heat and hold
    _holding = False  # this step set the hold and switched the logic on
    _held_by_action = False  # through the logic's Hold a temperature
    _target_before = None  # the kettle's target before the hold set it

    async def on_start(self):
        await super().on_start()
        if self._hold_wanted and not self._holding:
            # Stopped and started again: the brewer has already chosen.
            await self._start_hold()
        await self._check_wort()

    async def on_timer_update(self, timer, seconds):
        await super().on_timer_update(timer, seconds)
        await self._check_wort()

    async def on_stop(self):
        paused = self.cancel_reason == StepResult.STOP
        await self._end_hold(paused)
        # Not answered by now, the question no longer applies: taken down from
        # every page, and asked again if a paused stand is started again.
        self._retire_prompt()
        self._asked = False
        if not paused:
            # Finished or skipped: a later run of this step starts afresh.
            self._declined = False
            self._hold_wanted = False
        await super().on_stop()

    async def reset(self):
        await super().reset()
        self._retire_prompt()
        self._asked = self._declined = self._hold_wanted = False
        self._holding = self._held_by_action = False
        self._target_before = None

    def _whirlpool_temp(self):
        """Temp as a number, or None: blank, or unreadable."""
        raw = self.props.get("Temp", None)
        if raw in (None, ""):
            return None
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        return value if math.isfinite(value) else None

    def _kettle(self):
        kettle_id = self.props.get("Kettle", None)
        if not kettle_id:
            return None
        try:
            return self.get_kettle(kettle_id)
        except Exception:  # noqa: BLE001
            return None

    def _wort_temp(self, kettle):
        """The kettle's probe reading, or None if there is no usable one."""
        sensor = getattr(kettle, "sensor", None)
        if not sensor:
            return None
        try:
            reading = self.get_sensor_value(sensor)
            value = reading.get("value") if isinstance(reading, dict) else reading
        except Exception:  # noqa: BLE001
            return None
        return float(value) if self.reading_usable(value) else None

    def _unit(self):
        try:
            unit = str(self.get_config_value("TEMP_UNIT", "C")).upper()
        except Exception:  # noqa: BLE001
            unit = "C"
        return "F" if unit.startswith("F") else "C"

    async def _check_wort(self):
        """Ask, once a stand, if the wort has cooled too far."""
        if self._asked or self._declined or self._hold_wanted or not self.running:
            return
        target = self._whirlpool_temp()
        kettle = self._kettle()
        if target is None or kettle is None:
            return
        value = self._wort_temp(kettle)
        band = self.COOLED_C * (1.8 if self._unit() == "F" else 1.0)
        if value is None or value >= target - band:
            return
        self._ask(value, target, kettle)

    def _ask(self, value, target, kettle):
        self._asked = True
        unit = "\u00b0" + self._unit()
        try:
            minutes = int(round(self.timer.seconds_left() / 60.0))
            left = ", with {} minute{} left".format(
                minutes, "" if minutes == 1 else "s")
        except Exception:  # noqa: BLE001
            left = ""
        message = (
            "{kettle} has cooled to {value:.1f} {u}, below the "
            "{target} {u} whirlpool{left}. Heat it back to {target} {u} and hold "
            "it until the stand ends?".format(
                kettle=getattr(kettle, "name", None) or "The kettle", value=value,
                u=unit, target=_fmt_temp(target), left=left,
            )
        )
        logging.warning("%s: %s", self.name, message)
        try:
            self._prompt_id = _notify_kept(
                self.cbpi, self.name, message, NotificationType.WARNING,
                [NotificationAction("Heat and hold", self._accept),
                 NotificationAction("No", self._decline)],
                step_id=getattr(self, "id", None),
            )
        except Exception as e:  # noqa: BLE001
            logging.warning("%s: could not ask about the cooled wort: %s", self.name, e)

    async def _accept(self):
        self._prompt_id = None
        if not self.running:
            # A button from a stand that has ended - pressed on a page that
            # never heard the prompt was taken down. It must not switch a
            # kettle on during the chill.
            logging.info("%s: Heat and hold pressed after the stand ended; ignored", self.name)
            return
        self._hold_wanted = True
        await self._start_hold()

    async def _decline(self):
        self._prompt_id = None
        self._declined = True

    def _has_hold_action(self, kettle):
        """Whether the kettle's logic offers Hold a temperature (BoilPower)."""
        try:
            logic = (self.cbpi.kettle.types.get(kettle.type) or {}).get("class")
            return bool(getattr(getattr(logic, "set_hold_target", None), "action", False))
        except Exception:  # noqa: BLE001
            return False

    async def _start_hold(self):
        """Hold the whirlpool temperature, then switch the kettle's logic on."""
        kettle = self._kettle()
        target = self._whirlpool_temp()
        if kettle is None or target is None:
            return
        try:
            by_action = self._has_hold_action(kettle)
            if by_action:
                # Quiet: the logic's own message as it starts holding says what
                # it does; "switched on, it holds" before that is noise.
                held = await self.cbpi.kettle.call_action(
                    kettle.id, "set_hold_target", {"Hold_Target": target, "Quiet": True})
                if held is False:
                    raise RuntimeError("its logic refused the hold")
            else:
                # The hold is the kettle's target - BoilPower from 0.0.3.post7,
                # like PIDBoil and every other logic - so the target the stand
                # found is kept, to be put back when it ends (_end_hold).
                if not self._holding:
                    # No target at all goes back as 0, CraftBeerPi's own "no
                    # target". Kept as None, nothing would be put back, and the
                    # kettle would still aim at the hold.
                    self._target_before = getattr(kettle, "target_temp", None) or 0
                await self.cbpi.kettle.set_target_temp(kettle.id, target)
            self._held_by_action = by_action
            instance = getattr(kettle, "instance", None)
            if instance is None or not getattr(instance, "running", False):
                await self.cbpi.kettle.start(kettle.id)
            self._holding = True
            self.summary2 = "Holding {} \u00b0{}".format(_fmt_temp(target), self._unit())
            await self.push_update()
        except Exception as e:  # noqa: BLE001
            logging.warning("%s: could not hold %s: %s", self.name, target, e)
            try:
                self.cbpi.notify(
                    self.name,
                    "Could not hold {} at {} \u00b0{}: {}. Set it from the "
                    "dashboard if you still want it.".format(
                        getattr(kettle, "name", "the kettle"), _fmt_temp(target),
                        self._unit(), e),
                    NotificationType.WARNING,
                )
            except Exception:  # noqa: BLE001
                pass

    async def _end_hold(self, paused=False):
        """Undo what Heat and hold did: logic off first, then the hold cleared.

        Then say so, here, where it is known why. BoilPower is asked to clear
        the hold quietly: its own words, for a brewer clearing a hold from the
        dashboard, are "Hold cleared: Boil Kettle boils when it is switched
        on" - which at the end of a stand, as the chill starts, would read as
        if the kettle were about to boil.
        """
        if not self._holding:
            return
        self._holding = False
        self.summary2 = None
        kettle = self._kettle()
        if kettle is None:
            return
        switched_off = True
        try:
            await self.cbpi.kettle.stop(kettle.id)
        except Exception as e:  # noqa: BLE001
            logging.warning("%s: could not switch %s off: %s", self.name, kettle.id, e)
            switched_off = False
        if self._held_by_action:
            try:
                await self.cbpi.kettle.call_action(
                    kettle.id, "set_hold_target", {"Hold_Target": "", "Quiet": True})
            except Exception as e:  # noqa: BLE001
                logging.warning("%s: could not clear the hold: %s", self.name, e)
        else:
            # The hold was the kettle's target: put back the one the stand
            # found - the boil's, as a rule - after the logic is off, so the
            # element never heads for a boil on the way. Left at the hold, a
            # BoilPower kettle switched on later would hold it, perhaps on the
            # next brew day, instead of boiling.
            before, self._target_before = self._target_before, None
            if before is not None:
                try:
                    await self.cbpi.kettle.set_target_temp(kettle.id, before)
                except Exception as e:  # noqa: BLE001
                    logging.warning("%s: could not put the target back: %s", self.name, e)
        name = getattr(kettle, "name", None) or "The kettle"
        target = self._whirlpool_temp()
        held = ("{} \u00b0{}".format(_fmt_temp(target), self._unit())
                if target is not None else "the whirlpool temperature")
        if not switched_off:
            message = "Could not switch {} off. Switch it off from the dashboard.".format(name)
            level = NotificationType.WARNING
        elif paused:
            message = ("Stand paused: {} is off. It holds {} again when the "
                       "stand is started again.".format(name, held))
            level = NotificationType.INFO
        else:
            message = "Stand over: {} is off and no longer holding {}.".format(name, held)
            level = NotificationType.INFO
        try:
            self.cbpi.notify(self.name, message, level)
        except Exception as e:  # noqa: BLE001
            logging.debug("%s: could not say the hold ended: %s", self.name, e)

    def _retire_prompt(self):
        prompt, self._prompt_id = self._prompt_id, None
        if prompt is None:
            return
        retire = getattr(getattr(self.cbpi, "notification", None), "retire", None)
        if retire is None:
            return
        try:
            retire(prompt)
        except Exception as e:  # noqa: BLE001
            logging.debug("%s: could not take the question down: %s", self.name, e)


def _notify_kept(cbpi, title, message, type, action, step_id=None):
    """notify(..., keep=True) where CraftBeerPi can keep a prompt for every
    page; plain notify where it cannot. Returns the id, if any."""
    try:
        keeps = "keep" in inspect.signature(cbpi.notify).parameters
    except (TypeError, ValueError):
        keeps = False
    extra = _step_id(cbpi, step_id)
    if keeps and extra:
        return cbpi.notify(title, message, type, action=action, keep=True, **extra)
    if keeps:
        return cbpi.notify(title, message, type, action=action, keep=True)
    return cbpi.notify(title, message, type, action=action, **extra)


def _keep(cbpi):
    """keep=True for a step's prompt, where CraftBeerPi can keep it for every
    page; nothing where it cannot. Passed to notify() itself, so each prompt's
    call - and its button - stays where test_sticky_alerts.py reads it."""
    try:
        return {"keep": True} if "keep" in inspect.signature(cbpi.notify).parameters else {}
    except (TypeError, ValueError):
        return {}


def _kind(cbpi, kind):
    """kind=`kind` for a prompt a page tells by it (NotificationController.notify), where CraftBeerPi sends one;
    nothing where it cannot."""
    try:
        params = inspect.signature(cbpi.notify).parameters
        if "kind" in params or any(p.kind is p.VAR_KEYWORD for p in params.values()):
            return {"kind": kind}
    except (TypeError, ValueError):
        pass
    return {}


def _step_id(cbpi, step_id):
    """step_id=`step_id` for a step's prompt (NotificationController.notify), where CraftBeerPi sends one;
    nothing where it cannot or the step has no id."""
    if not isinstance(step_id, str) or not step_id.strip():
        return {}
    try:
        params = inspect.signature(cbpi.notify).parameters
        if "step_id" in params or any(p.kind is p.VAR_KEYWORD for p in params.values()):
            return {"step_id": step_id.strip()}
    except (TypeError, ValueError):
        pass
    return {}


def _kept_for(step, notification_id, kind, while_paused=False):
    """Hand a kept prompt to the step controller, which takes it down once it
    no longer applies (StepController.keep_step_prompt). Nothing to do where
    there is no controller to take it."""
    keep = getattr(getattr(getattr(step, "cbpi", None), "step", None), "keep_step_prompt", None)
    if notification_id is None or not callable(keep):
        return
    try:
        keep(getattr(step, "id", None), kind, notification_id, while_paused)
    except Exception as e:  # noqa: BLE001 - a reminder never stops the brew
        logging.debug("%s: could not keep the '%s' prompt: %s", getattr(step, "name", "?"), kind, e)


@parameters(
    [
        Property.Select(
            label="toggle_type",
            options=["On", "Off"],
            description="Choose if Actor should be switched on or off in this step",
        ),
        Property.Actor(
            label="Actor", description="Actor that should be toggled during this step"
        ),
    ]
)
class ToggleStep(CBPiStep):
    async def on_timer_done(self, timer):
        self.summary = ""
        await self.next()

    async def on_timer_update(self, timer, seconds):
        self.summary = Timer.format_time(seconds)
        await self.push_update()

    async def on_start(self):
        if self.timer is None:
            self.timer = Timer(
                1, on_update=self.on_timer_update, on_done=self.on_timer_done
            )
        self.timer.start()
        self.type = self.props.get("toggle_type", "Off")
        self.Actor = self.props.get("Actor", None)
        if self.Actor is not None and self.type == "On":
            await self.actor_on(self.Actor)
        if self.Actor is not None and self.type == "Off":
            await self.actor_off(self.Actor)

    async def on_stop(self):
        await self.timer.stop()
        self.summary = ""
        await self.push_update()

    async def reset(self):
        self.timer = Timer(
            1, on_update=self.on_timer_update, on_done=self.on_timer_done
        )

    async def run(self):
        while self.running == True:
            await asyncio.sleep(1)
        return StepResult.DONE


@parameters(
    [
        Property.Number(
            label="Timer", description="Time in Minutes", configurable=True
        ),
        Property.Actor(label="Actor"),
    ]
)
class ActorStep(CBPiStep):
    async def on_timer_done(self, timer):
        self.summary = ""
        await self.next()

    async def on_timer_update(self, timer, seconds):
        self.summary = Timer.format_time(seconds)
        await self.push_update()

    async def on_start(self):
        if self.timer is None:
            self.timer = Timer(
                self._int_prop("Timer", 0) * 60,
                on_update=self.on_timer_update,
                on_done=self.on_timer_done,
            )
        self.timer.start()
        await self.actor_on(self.props.Actor)

    async def on_stop(self):
        await self.actor_off(self.props.Actor)
        await self.timer.stop()
        self.summary = ""
        await self.push_update()

    async def reset(self):
        self.timer = Timer(
            self._int_prop("Timer", 0) * 60,
            on_update=self.on_timer_update,
            on_done=self.on_timer_done,
        )

    async def run(self):
        while self.running == True:
            await asyncio.sleep(1)
        return StepResult.DONE


@parameters(
    [
        Property.Number(
            label="Timer", description="Time in Minutes", configurable=True
        ),
        Property.Number(
            label="Temp", description="Boil temperature", configurable=True
        ),
        # Property.Number(label="DwellTime", description="Time in minutes (Recommended: 5). If temp is not changing significantly within this time, Timer will start. Defaul:0 disabled", configurable=True),
        Property.Sensor(label="Sensor"),
        Property.Kettle(label="Kettle"),
        Property.Select(
            label="LidAlert",
            options=["Yes", "No"],
            description="Remind you as the wort nears boiling (95 C / 203 F). What "
            "it says is the steps_boil_lid_alert setting: by default, to remove "
            "the lid; with a steam condenser, say to turn it on.",
        ),
        Property.Select(
            label="AutoMode",
            options=["Yes", "No"],
            # See MashInStep: a step made in an editor switches its kettle on.
            default_value="Yes",
            description="Switch Kettlelogic automatically on and off -> Yes",
        ),
        # Property.Select(label="AutoTimer",options=["Yes","No"], description="Start Timer automatically if Temp does not change for 5 Minutes and is above 95C/203F"),
        Property.Select(
            "First_Wort",
            options=["Yes", "No"],
            description="First Wort Hop alert if set to Yes",
        ),
        Property.Text(
            "First_Wort_text",
            configurable=True,
            description="First Wort Hop alert text",
        ),
        Property.Number(
            "Hop_1",
            configurable=True,
            description="First Hop alert (minutes before finish)",
        ),
        Property.Text(
            "Hop_1_text", configurable=True, description="First Hop alert text"
        ),
        Property.Number(
            "Hop_2",
            configurable=True,
            description="Second Hop alert (minutes before finish)",
        ),
        Property.Text(
            "Hop_2_text", configurable=True, description="Second Hop alert text"
        ),
        Property.Number(
            "Hop_3",
            configurable=True,
            description="Third Hop alert (minutes before finish)",
        ),
        Property.Text(
            "Hop_3_text", configurable=True, description="Third Hop alert text"
        ),
        Property.Number(
            "Hop_4",
            configurable=True,
            description="Fourth Hop alert (minutes before finish)",
        ),
        Property.Text(
            "Hop_4_text", configurable=True, description="Fourth Hop alert text"
        ),
        Property.Number(
            "Hop_5",
            configurable=True,
            description="Fifth Hop alert (minutes before finish)",
        ),
        Property.Text(
            "Hop_5_text", configurable=True, description="Fifth Hop alert text"
        ),
        Property.Number(
            "Hop_6",
            configurable=True,
            description="Sixth Hop alert (minutes before finish)",
        ),
        Property.Text(
            "Hop_6_text", configurable=True, description="Sixth Hop alert text"
        ),
    ]
)
class BoilStep(CBPiStep):

    #: What the lid alert says when the steps_boil_lid_alert setting is blank.
    DEFAULT_LID_ALERT = "Please remove lid!"

    #: The reminders already given, kept with the step like elapsed time, so
    #: Stop and Start - or a restart - do not give them again: a paused boil
    #: would otherwise say "Please add 6.00 oz Willamette" twice. A hop that
    #: fell due while the server was down was never given, so it still is,
    #: late.
    FIRST_WORT_DONE_PROP = "_first_wort_done"
    LID_ALERT_DONE_PROP = "_lid_alert_done"
    HOPS_DONE_PROP = "_hops_done"
    #: The hold before this step asked for the first-wort hops ("Ready to boil?
    #: Add ... for first wort"), so its start does not. A restart during the
    #: hold asks again, in the hold.
    FIRST_WORT_HELD_PROP = "_first_wort_held"
    #: The runoff's pumps were switched off as the brewer started the boil
    #: (_runoff_over), once a brew: a Stop and Start mid-boil leaves alone a
    #: pump the brewer has since started.
    RUNOFF_OFF_PROP = "_runoff_pumps_off"

    def _condenser_fitted(self):
        """Has the boil kettle a steam condenser fitted on its lid (cbpi.api.condenser)? Without one, the lid
        reminder and steps_boil_actor are as they always were."""
        return kettle_measures.condenser_fitted(getattr(self, "kettle", None))

    async def _lid_answered(self):
        """The lid reminder's Done, with a condenser fitted: its mister, set by hand, was asked on this brew, so it is
        to be turned off once the wort has cooled after the boil (cbpi.extension.condenser)."""
        await self.record(condenser.LID_ANSWERED_PROP, True)

    async def _after_boil(self):
        """The boil has ended as done: hand it to the condenser's watch (cbpi.extension.condenser). True if the watch
        keeps steps_boil_actor on, to switch it off once the wort has cooled; False - nothing fitted, or no watch -
        and the step switches it off as it always has."""
        after = getattr(getattr(self.cbpi, "condenser", None), "after_boil", None)
        if not callable(after):
            return False
        try:
            return await after(self) is True
        except Exception as e:  # noqa: BLE001 - the boil ends whatever this does
            logging.error("%s: could not hand the steam condenser over: %s", self.name, e)
            return False

    def _hops_done(self):
        done = self.props.get(self.HOPS_DONE_PROP, None) or []
        try:
            return sorted({int(n) for n in done})
        except (TypeError, ValueError):
            return []

    def clock_moved(self, seconds):
        """CBPiStep.clock_moved, and the times of the readings the boil's
        auto-timer judges a steady boil from."""
        super().clock_moved(seconds)
        times = getattr(self, "temptimes", None)
        if times is not None and getattr(times, "size", 0):
            self.temptimes = times + seconds

    def first_wort_due(self):
        """The first-wort hops still to ask for this brew, as the reminder names
        them ("1.00 oz Magnum", or "" if the recipe names none) - or None if it
        has none, or they have been asked for.

        Asked for before the wort reaches the boil kettle: as a step named for
        the runoff starts (StepController._first_wort_at_runoff), else in the
        hold before this step (wait_for_brewer), else as it starts (run).
        """
        if self.props.get("First_Wort", "No") != "Yes":
            return None
        if self.props.get(self.FIRST_WORT_DONE_PROP, False):
            return None
        return str(self.props.get("First_Wort_text", "") or "").strip()

    def first_wort_asked(self):
        """Asked for before the boil: not again this brew. The controller saves it."""
        self.props[self.FIRST_WORT_DONE_PROP] = True

    def held_for_brewer(self):
        """The profile now holds before this step: if its question asked for the
        first-wort hops, the boil's start does not ask again."""
        if self.first_wort_due() is not None:
            self.props[self.FIRST_WORT_HELD_PROP] = True

    @action("Start Timer", [])
    async def start_timer(self):
        if self.timer.is_running is not True:
            self.cbpi.notify(self.name, "Timer started", NotificationType.INFO)
            self.timer.start()
            self.timer.is_running = True
        else:
            self.cbpi.notify(
                self.name, "Timer is already running", NotificationType.WARNING
            )

    @action("Add 5 Minutes to Timer", [])
    async def add_timer(self):
        if self.timer.is_running == True:
            self.cbpi.notify(self.name, "5 Minutes added", NotificationType.INFO)
            await self.timer.add(300)
        else:
            self.cbpi.notify(
                self.name, "Timer must be running to add time", NotificationType.WARNING
            )

    async def on_timer_done(self, timer):
        self.summary = ""
        # See MashStep.on_timer_done: a missing kettle must not stop the profile
        # advancing off a boil that has genuinely finished.
        if self.kettle is not None:
            self.kettle.target_temp = 0
        if self.AutoMode == True:
            await self.setAutoMode(False)
        self.cbpi.notify(self.name, "Boiling completed", NotificationType.SUCCESS)
        self.clear_progress()
        await self.next()

    async def on_timer_update(self, timer, seconds):
        self.summary = Timer.format_time(seconds)
        self.remaining_seconds = seconds
        await self.note_progress(seconds, self._int_prop("Timer", 0) * 60)
        await self.push_update()

    @action("Wort transferred - start heating", [])
    async def confirm_transfer(self, **kwargs):
        """Arm the boil kettle once the brewer says the wort is in it.

        See _needs_transfer_confirmation. Nothing heats until this runs.

        Guarded against being run by a notification that is no longer current.
        A CraftBeerPi notification stays clickable after the step that raised it
        has stopped - the callback is held in NotificationController's cache,
        not by the step - so without these checks an old "Wort transferred"
        prompt could set a target and switch AutoMode on for a profile that had
        since been stopped, skipped or reset. That is precisely the thing this
        feature exists to prevent, arriving by a different route.
        """
        if getattr(self, "transfer_confirmed", False):
            return
        if not getattr(self, "running", False):
            logging.info(
                "%s: ignoring a transfer confirmation for a step that is no "
                "longer running", self.name
            )
            return
        self.transfer_confirmed = True
        await self._runoff_over()
        if self.kettle is not None:
            self.kettle.target_temp = float(self.props.get("Temp", 0))
        if self.AutoMode == True:
            await self.setAutoMode(True)
        self.summary = "Waiting for Target Temp"
        self.cbpi.notify(self.name, "Heating the boil kettle",
                         NotificationType.INFO)
        await self.push_update()

    def _needs_transfer_confirmation(self):
        """Should this step wait to be told the wort is actually in the kettle?

        A mash step advances the moment its timer expires - MashStep.
        on_timer_done ends in an unconditional next() - and this step's on_start
        then energizes the boil element. Between those two things is a sparge, a
        lauter and a transfer, none of which the software knows about and all of
        which take a brewer away from the rig.

        So a mash out finishing while nobody is present hands several kilowatts
        to an empty kettle. Nothing else catches it: a probe in an empty vessel
        reads air temperature, which is a perfectly plausible number, so every
        sensor check passes.

        Yes is the default deliberately: the cost of the prompt is one press,
        and the cost of getting it wrong is a fire. A rig that genuinely runs
        unattended sets CONFIRM_BEFORE_BOIL to No, which is the same decision
        made explicitly rather than by default.

        The profile itself stops before this step and waits for the brewer to
        start it (wait_for_brewer), so the brewer starting it is the
        confirmation. The question in on_start is asked only when the step
        starts some other way - carried on by itself after a restart.
        """
        return self.get_config_value("CONFIRM_BEFORE_BOIL", "Yes") != "No"

    #: The runoff pumps START THE BOIL switches off, by which vessels have one.
    BOIL_PUMPS = {
        ("wort", "hlt"): "both pumps",
        ("wort",): "the wort pump",
        ("hlt",): "the HLT pump",
    }

    def _runoff_pumps(self):
        """Which runoff pumps - the mash tun's wort pump and the HLT's - exist for starting the boil to switch off
        (_runoff_over), as a key of BOIL_PUMPS."""
        try:
            from cbpi.extension.hltpump import kettle_roles

            roles = kettle_roles(self.cbpi)
        except Exception:  # noqa: BLE001
            return ()
        mt_pump = getattr(roles.get("mt"), "agitator", None) if roles.get("mt") is not None else None
        hlt_pump = getattr(roles.get("hlt"), "agitator", None) if roles.get("hlt") is not None else None
        found = []
        if mt_pump:
            found.append("wort")
        if hlt_pump and hlt_pump != mt_pump:
            found.append("hlt")
        return tuple(found)

    def _has_runoff_pump(self):
        """Is there a pump - the mash tun's wort pump or the HLT's - for starting the boil to switch off
        (_runoff_over)?"""
        return bool(self._runoff_pumps())

    async def _runoff_over(self):
        """The brewer has said the wort is in the boil kettle - Start the boil,
        Start, or Wort transferred - so the runoff is over: the wort pump and
        the HLT pump go off, whichever run, once a brew. Their hoses can then
        be moved for the chill during the boil: a pump is off whenever its
        hoses or valves are to be changed.
        Never raises: the boil starts whatever this does."""
        if self.props.get(self.RUNOFF_OFF_PROP, False):
            return
        await self.record(self.RUNOFF_OFF_PROP, True)
        try:
            from cbpi.extension.hltpump import runoff_pumps_off

            done = await runoff_pumps_off(self.cbpi)
        except Exception as e:  # noqa: BLE001
            logging.warning("%s: could not switch the runoff's pumps off: %s", self.name, e)
            return
        if done:
            words = " and ".join(done)
            self.cbpi.notify(self.name, "{} {} off, so you can move {} hoses.".format(
                words[:1].upper() + words[1:], "are" if len(done) > 1 else "is",
                "their" if len(done) > 1 else "its"), NotificationType.INFO)

    def wait_for_brewer(self):
        """Why the profile should stop before this step until the brewer starts
        it, as (message, button) - or None to start it like any other step.

        Read by StepController before it moves on by itself: the boil then waits,
        with nothing active and the dashboard free for the pumps, until the
        brewer presses the button, Start or Next.
        """
        if not self._needs_transfer_confirmation():
            return None
        hops = self.first_wort_due()
        if hops is None:
            first = "Move the wort to the boil kettle first."
        else:
            # "for first wort": Brew Day marks the first-wort hops due by these words
            first = ("Add {} to the boil kettle for first wort, then move the wort "
                     "into it.".format(hops or "the first-wort hops"))
        pumps = self.BOIL_PUMPS.get(self._runoff_pumps())
        start = ("START THE BOIL heats the kettle and switches off {}.".format(pumps)
                 if pumps else "START THE BOIL heats the kettle.")
        # one item a line, as the screens draw it as a list
        lines = ["Ready to boil?", first, start]
        return ("\n".join(lines), "Start the boil")

    async def on_start(self):

        self.lid_temp = condenser.lid_temp(self.get_config_value("TEMP_UNIT", "C"))
        lid_on = self.props.get("LidAlert", "No") == "Yes"
        # The lid actor follows the setting, switched on once a run; the alert is given once a brew.
        self.lid_actor_flag = lid_on
        self.lid_actor_switched = False
        self.lid_flag = lid_on and not self.props.get(self.LID_ALERT_DONE_PROP, False)
        self.lid_actor = self.get_config_value("steps_boil_actor", None)
        # What the lid alert says. A rig with a steam condenser keeps the lid on
        # for the whole boil - a Steam Slayer, say - and needs
        # reminding to turn the condenser on instead.
        self.lid_alert_text = (
            str(self.get_config_value("steps_boil_lid_alert", "") or "").strip()
            or self.DEFAULT_LID_ALERT
        )
        self.AutoMode = True if self.props.get("AutoMode", "No") == "Yes" else False
        self.AutoTimer = (
            True if self.cbpi.config.get("BoilAutoTimer", "No") == "Yes" else False
        )
        self.first_wort_hop_flag = bool(self.props.get(self.FIRST_WORT_DONE_PROP, False))
        self.first_wort_hop = self.props.get("First_Wort", "No")
        self.first_wort_hop_text = self.props.get("First_Wort_text", None)
        done = self._hops_done()
        self.hops_added = [True if n in done else "" for n in range(1, 7)]
        self.remaining_seconds = None
        self.temparray = np.array([])
        self.temptimes = np.array([])
        # self.dwelltime=int(self.props.get("DwellTime", 0))*60
        self.dwelltime = (
            5 * 60
        )  # seconds of steady temperature before the boil timer may auto-start
        self.deviationlimit = 0.3  # derived from a test
        # logging.warning(self.AutoTimer)
        self.summary2 = None

        self.kettle = self.get_kettle(self.props.get("Kettle", None))
        # Started by the brewer - from a hold before the boil, or Start, or
        # Resume - is the confirmation: they know where the wort is.
        self.transfer_confirmed = (
            not self._needs_transfer_confirmation()
            or bool(getattr(self, "started_by_brewer", False))
        )
        if self.kettle is not None:
            # Left at zero until the transfer is confirmed, so nothing heats
            # even if a kettle logic is started by hand in the meantime.
            self.kettle.target_temp = (
                float(self.props.get("Temp", 0)) if self.transfer_confirmed else 0
            )

        if self.cbpi.kettle is not None and self.timer is None:
            self.timer = Timer(
                self.remaining_for(self._int_prop("Timer", 0) * 60),
                on_update=self.on_timer_update,
                on_done=self.on_timer_done,
            )

        elif self.cbpi.kettle is not None:
            try:
                if self.timer.is_running == True:
                    self.timer.start()
            except:
                pass

        if self.transfer_confirmed:
            self.summary = "Waiting for Target Temp"
            if self._needs_transfer_confirmation():
                # Started by the brewer, who has said where the wort is.
                await self._runoff_over()
            if self.AutoMode == True:
                await self.setAutoMode(True)
        else:
            # Stop here and ask. The action is what arms the element; until it
            # is pressed this step heats nothing and its timer cannot start.
            self.summary = "Waiting for wort transfer"
            _kept_for(self, self.cbpi.notify(
                self.name,
                "Is the wort in the boil kettle? Nothing will be heated until "
                "you confirm." + (" That also switches off the wort pump and the HLT pump."
                                  if self._has_runoff_pump() else "") +
                " (Set CONFIRM_BEFORE_BOIL to No to skip this.)",
                NotificationType.WARNING,
                action=[NotificationAction("Wort transferred",
                                           self.confirm_transfer)],
                **_keep(self.cbpi),
                **_step_id(self.cbpi, getattr(self, "id", None)),
            ), "transfer")
        await self.push_update()

    async def next_hop_timer(self):
        hop_timers = []
        # Hop_1..Hop_6 are declared as properties and hops_added is sized for six,
        # so the range must reach 7 or the sixth addition is never counted.
        for x in range(1, 7):
            try:
                hop = int(self.props.get("Hop_%s" % x, None)) * 60
            except:
                hop = None
            if hop is not None and self.remaining_seconds is not None:
                hop_left = self.remaining_seconds - hop
                if hop_left > 0:
                    hop_timers.append(hop_left)
        if hop_timers:
            next_hop_timer = time.strftime("%H:%M:%S", time.gmtime(min(hop_timers)))
        else:
            next_hop_timer = None
        return next_hop_timer

    async def check_hop_timer(self, number, value, text):
        if value is not None and self.hops_added[number - 1] is not True:
            if self.remaining_seconds != None and self.remaining_seconds <= (
                int(value) * 60 + 1
            ):
                self.hops_added[number - 1] = True
                await self.record(self.HOPS_DONE_PROP,
                                  sorted(set(self._hops_done()) | {number}))
                # An acknowledge action is what makes this stick. The UI arms a
                # five second auto-dismiss only when the action list is empty
                # (AlertProvider: `if (action?.length <= 0)`), and renders a
                # notification that has actions as a dialog that waits. Hands in
                # grain, or ten feet away with a pump running, a five second
                # toast for a 60/20/10/5/0 schedule is simply missed - and a
                # missed hop cannot be added late.
                #
                # Kept for a page opened later, and through a pause: the boil
                # does not give it again. Gone once answered, or the boil
                # is over or reset.
                #
                # The words name only the addition: its place in the boil's
                # list (Hop_1 to Hop_6) means nothing to the brewer. A page
                # tells the additions apart by the kind, "hop-3".
                if text is not None and text != "":
                    _kept_for(self, self.cbpi.notify(
                        "Hop Alert",
                        "Please add %s" % text,
                        NotificationType.WARNING,
                        action=[NotificationAction("Added")],
                        **_keep(self.cbpi),
                        **_kind(self.cbpi, "hop-%d" % number),
                        **_step_id(self.cbpi, getattr(self, "id", None)),
                    ), "hop-%d" % number, while_paused=True)
                else:
                    _kept_for(self, self.cbpi.notify(
                        "Hop Alert",
                        "Please add the next hop addition",
                        NotificationType.WARNING,
                        action=[NotificationAction("Added")],
                        **_keep(self.cbpi),
                        **_kind(self.cbpi, "hop-%d" % number),
                        **_step_id(self.cbpi, getattr(self, "id", None)),
                    ), "hop-%d" % number, while_paused=True)

    async def on_stop(self):
        await self.timer.stop()
        self.summary = ""
        self.summary2 = None
        # Stopping must always succeed. Raising here would leave the step running
        # with its heater still under AutoMode, which is the opposite of what
        # stopping is for.
        if self.kettle is not None:
            self.kettle.target_temp = 0
        if self.AutoMode == True:
            await self.setAutoMode(False)
        # Ended as done - its time up, or NEXT - the boil hands a steam condenser to its watch, which keeps a mister
        # CraftBeerPi switches on until the wort has cooled below the lid's temperature. Stopped (STOP, ALL OFF, the
        # server's end), or with no condenser fitted, steps_boil_actor goes off now, as it always has.
        kept = False
        if getattr(self, "cancel_reason", None) in (StepResult.NEXT, StepResult.DONE):
            kept = await self._after_boil()
        if self.lid_actor is not None and not kept:
            try:
                await self.actor_off(self.lid_actor) 
            except:
                pass
        # Disarm. A notification stays clickable after the step that raised it
        # has stopped, so leaving this set would let an old prompt re-arm a
        # stopped step - and a boil restarted by anything but the brewer must
        # ask again, because whatever stopped it may well have been the brewer
        # noticing the kettle was empty. (Restarted by the brewer - Start,
        # Resume - it does not ask: see on_start.)
        self.transfer_confirmed = False
        await self.push_update()

    async def reset(self):
        self.transfer_confirmed = False
        self.timer = Timer(
            self._int_prop("Timer", 0) * 60,
            on_update=self.on_timer_update,
            on_done=self.on_timer_done,
        )

    async def run(self):
        if self.first_wort_hop_flag == False and self.first_wort_hop == "Yes":
            self.first_wort_hop_flag = True
            await self.record(self.FIRST_WORT_DONE_PROP, True)
            # Sticky, like the other hop alerts: with an action the interface
            # holds it until answered instead of dismissing it after five
            # seconds - and it is raised alongside the wort-transfer prompt,
            # exactly when hands are busy. Not when the hold before the boil
            # asked for them: starting the boil, the wort is in the kettle.
            if self.props.get(self.FIRST_WORT_HELD_PROP, False):
                pass
            elif self.first_wort_hop_text is not None and self.first_wort_hop_text != "":
                _kept_for(self, self.cbpi.notify(
                    "First Wort Hop Addition!",
                    "Please add %s for first wort" % self.first_wort_hop_text,
                    NotificationType.WARNING,
                    action=[NotificationAction("Added")],
                    **_keep(self.cbpi),
                    **_kind(self.cbpi, "first-wort"),
                    **_step_id(self.cbpi, getattr(self, "id", None)),
                ), "first-wort", while_paused=True)
            else:
                _kept_for(self, self.cbpi.notify(
                    "First Wort Hop Addition!",
                    "Please add hops for first wort",
                    NotificationType.WARNING,
                    action=[NotificationAction("Added")],
                    **_keep(self.cbpi),
                    **_kind(self.cbpi, "first-wort"),
                    **_step_id(self.cbpi, getattr(self, "id", None)),
                ), "first-wort", while_paused=True)

        while self.running == True:
            # Brewing time, because this loop measures with its own cadence: the
            # dwell window below is built from these samples, so sampling on
            # wall time while the window is held in brewing time would make the
            # two disagree by exactly the time scale. Identical to
            # asyncio.sleep(1) on a real rig, where the two clocks are one.
            await clock.sleep(1)

            # Nothing happens until the brewer says the wort is in the kettle.
            # Held here as well as in on_start because this loop is what starts
            # the boil timer: a kettle left hot from a previous step would
            # otherwise satisfy the target check below and begin timing a boil
            # that is not happening.
            if not getattr(self, "transfer_confirmed", True):
                continue

            sensor_value = self.get_sensor_value(self.props.get("Sensor", None)).get(
                "value"
            )
            self.temparray = np.append(self.temparray, sensor_value)
            self.temptimes = np.append(self.temptimes, clock.now())

            # Keep the last dwelltime SECONDS, not the last dwelltime samples.
            #
            # This counted array entries and called them seconds, on the
            # assumption that the loop ticks once a second. It does not
            # reliably: the original comment here conceded "not exactly 5 min
            # due to accuracy of asyncio.sleep", and under a scaled clock the
            # gap is not small - a hundredth of the intended window, or a
            # hundred times it, depending on which way the scale runs. Holding
            # the window in time says what was meant and is right at any rate.
            window_start = clock.now() - self.dwelltime
            keep = self.temptimes >= window_start
            self.temparray = self.temparray[keep]
            self.temptimes = self.temptimes[keep]

            have_full_window = (
                self.temptimes.size > 1
                and (self.temptimes[-1] - self.temptimes[0]) >= self.dwelltime - 1
            )
            if have_full_window:
                deviation = np.std(self.temparray)
                if (
                    (sensor_value >= self.lid_temp)
                    and (deviation <= self.deviationlimit)
                    and (self.AutoTimer is True)
                    and (self.timer.is_running is not True)
                ):
                    self.timer.start()
                    self.timer.is_running = True
                    self.cbpi.notify(
                        self.name,
                        "Timer started automatically. Estimated completion: {}".format(
                            _completion_time(self.timer, self.cbpi)
                        ),
                        NotificationType.INFO,
                    )
                logging.info(
                    "Current: " + str(sensor_value) + " | Dev: " + str(deviation)
                )
            if self.lid_flag == True and sensor_value >= self.lid_temp:
                # Sticky for the same reason as the hop alert: this one is the
                # difference between lifting the lid and mopping a boilover off
                # the floor, and it fires exactly once. Its words are a setting
                # (steps_boil_lid_alert), so its button says only that it is done.
                # Kept like the hop alerts, through a pause: it is not given again.
                # With a steam condenser fitted it asks for its mister: its Done
                # is kept with the step, and a page tells it by its kind.
                fitted = self._condenser_fitted()
                _kept_for(self, self.cbpi.notify(
                    self.lid_alert_text,
                    "The wort is close to boiling.",
                    NotificationType.WARNING,
                    action=[NotificationAction("Done", self._lid_answered if fitted else None)],
                    **_keep(self.cbpi),
                    **(_kind(self.cbpi, condenser.KIND_ON) if fitted else {}),
                    **_step_id(self.cbpi, getattr(self, "id", None)),
                ), "lid", while_paused=True)
                self.lid_flag = False
                await self.record(self.LID_ALERT_DONE_PROP, True)

            if self.lid_actor is not None and sensor_value >= self.lid_temp and self.lid_actor_flag:
                # Switched on once a run, as the wort first reaches the lid's temperature, and then left to the
                # brewer: switched off by hand, it stays off, whatever the wort does after.
                if not getattr(self, "lid_actor_switched", False):
                    self.lid_actor_switched = True
                    if self.get_actor_state(self.lid_actor) is False:
                        await self.actor_on(self.lid_actor)
                # A condenser's mister on as the boil asks, this brew: switched off once the wort has cooled after
                # the boil, not as the boil ends (cbpi.extension.condenser).
                if (self._condenser_fitted() and not self.props.get(condenser.ACTOR_ON_PROP, False)
                        and self.get_actor_state(self.lid_actor) is True):
                    await self.record(condenser.ACTOR_ON_PROP, True)

            if self.timer.is_running is not True:
                self.note_heat_progress(sensor_value, self.props.get("Temp", 0))

            if (
                self.target_reached(sensor_value, float(self.props.get("Temp", 0)))
                and self.timer.is_running is not True
            ):
                self.timer.start()
                self.timer.is_running = True
                self.cbpi.notify(
                    self.name,
                    "Timer started. Estimated completion: {}".format(
                        _completion_time(self.timer, self.cbpi)
                    ),
                    NotificationType.INFO,
                )
            else:
                if self.timer.is_running:
                    try:
                        nexthoptimer = await self.next_hop_timer()
                        self.summary2 = (
                            "Add Hop in: %s" % nexthoptimer
                            if nexthoptimer is not None
                            else None
                        )
                    except:
                        self.summary2 = None
                for x in range(1, 7):
                    await self.check_hop_timer(
                        x,
                        self.props.get("Hop_%s" % x, None),
                        self.props.get("Hop_%s_text" % x, None),
                    )

        return StepResult.DONE

    async def setAutoMode(self, auto_state):
        try:
            if (
                self.kettle.instance is None or self.kettle.instance.state == False
            ) and (auto_state is True):
                await self.cbpi.kettle.toggle(self.kettle.id)
            elif (
                self.kettle.instance is not None
                and self.kettle.instance.state == True
            ) and (auto_state is False):
                await self.cbpi.kettle.stop(self.kettle.id)
            await self.push_update()

        except Exception as e:
            logging.error(
                "Failed to switch on KettleLogic {} {}".format(self.kettle.id, e)
            )


@parameters(
    [
        Property.Number(
            label="Temp",
            configurable=True,
            description="Target temperature for cooldown. Notification will be send when temp is reached and Actor can be triggered",
        ),
        Property.Sensor(
            label="Sensor", description="Sensor that is used during cooldown"
        ),
        Property.Actor(
            label="Actor",
            description="Actor can trigger a valve for the cooldwon to target temperature. A pump (a kettle's agitator) isn't started by the step: it asks you to start it",
        ),
        Property.Kettle(label="Kettle"),
    ]
)
class CooldownStep(CBPiStep):

    async def on_timer_done(self, timer):
        self.summary = ""
        if self.actor is not None:
            await self.actor_off(self.actor)
        self.cbpi.notify(
            "CoolDown",
            "Wort cooled down. Please transfer to Fermenter.",
            NotificationType.INFO,
        )
        await self.next()

    async def on_timer_update(self, timer, seconds):
        await self.push_update()

    async def on_start(self):
        try:
            warnings.simplefilter("ignore", np.exceptions.RankWarning)
        except Exception as e:
            logging.error(f"Numpy Error: {e}")
        self.temp_array = []
        self.time_array = []
        self.kettle = self.get_kettle(self.props.get("Kettle", None))
        self.actor = self.props.get("Actor", None)
        self.target_temp = self._float_prop("Temp", 0)
        self.Interval = (
            10  # Interval in minutes on how often cooldwon end time is calculated
        )

        self.cbpi.notify(
            self.name,
            "Cool down to {}°".format(self.target_temp),
            NotificationType.INFO,
        )
        if self.timer is None:
            self.timer = Timer(
                1, on_update=self.on_timer_update, on_done=self.on_timer_done
            )
        self.start_time = time.time()
        self.temp_array.append(
            self.get_sensor_value(self.props.get("Sensor", None)).get("value")
        )
        self.time_array.append(time.time())
        self.next_check = self.start_time + self.Interval * 60
        self.count = 0
        self.initial_date = None

    async def on_stop(self):
        await self.timer.stop()
        self.summary = ""
        if self.actor is not None:
            await self.actor_off(self.actor)
        await self.push_update()

    async def reset(self):
        self.timer = Timer(
            1, on_update=self.on_timer_update, on_done=self.on_timer_done
        )

    async def _start_actor(self):
        """Switch its actor on - a valve, say. A pump isn't started by a step: the brewer is asked to start it
        (StepController.may_start_pump), and the cool down runs meanwhile."""
        stepper = getattr(self.cbpi, "step", None)
        is_pump = getattr(stepper, "is_pump", None)
        may_start = getattr(stepper, "may_start_pump", None)
        if callable(is_pump) and is_pump(self.actor) and inspect.iscoroutinefunction(may_start):
            if await may_start(self.actor, purpose="cool the wort") is not True:
                return
        await self.actor_on(self.actor)

    async def run(self):
        timestring = datetime.fromtimestamp(self.start_time)
        if self.actor is not None:
            await self._start_actor()
        self.summary = "Started: {}".format(timefmt.time_of_day(timestring, self.cbpi))
        await self.push_update()
        while self.running == True:
            current_temp = self.get_sensor_value(self.props.get("Sensor", None)).get(
                "value"
            )
            if self.count == 3:
                self.temp_array.append(current_temp)
                current_time = time.time()
                if self.initial_date == None:
                    self.initial_date = current_time
                self.time_array.append(current_time)
                self.count = 0
            if time.time() >= self.next_check:
                self.next_check = time.time() + (self.Interval * 60)

                cooldown_model = np.polynomial.polynomial.Polynomial.fit(
                    self.temp_array, self.time_array, 2
                )
                target_time = cooldown_model(self.target_temp)
                target_timestring = datetime.fromtimestamp(target_time)
                self.summary = "ECT: {}".format(timefmt.time_of_day(target_timestring, self.cbpi))
                self.cbpi.notify(
                    "Cooldown Step",
                    "Current: {}°, reaching {}° at {}".format(
                        round(current_temp, 1),
                        self.target_temp,
                        timefmt.day_and_time(target_timestring, self.cbpi, day="%d.%m"),
                    ),
                    NotificationType.INFO,
                )
                self.temp_array = []
                self.time_array = []
                self.temp_array.append(
                    self.get_sensor_value(self.props.get("Sensor", None)).get("value")
                )
                self.time_array.append(time.time())
                await self.push_update()

            if current_temp <= self.target_temp and self.timer.is_running is not True:
                self.timer.start()
                self.timer.is_running = True

            self.count += 1
            await asyncio.sleep(1)

        return StepResult.DONE


def setup(cbpi):
    """
    This method is called by the server during startup
    Here you need to register your plugins at the server

    :param cbpi: the cbpi core
    :return:
    """

    cbpi.plugin.register("MashInStep", MashInStep)
    cbpi.plugin.register("MashStep", MashStep)
    cbpi.plugin.register("SpargeStep", SpargeStep)
    cbpi.plugin.register("BoilStep", BoilStep)
    cbpi.plugin.register("CooldownStep", CooldownStep)
    cbpi.plugin.register("WaitStep", WaitStep)
    cbpi.plugin.register("WhirlpoolStep", WhirlpoolStep)
    cbpi.plugin.register("ToggleStep", ToggleStep)
    cbpi.plugin.register("ActorStep", ActorStep)
    cbpi.plugin.register("NotificationStep", NotificationStep)
