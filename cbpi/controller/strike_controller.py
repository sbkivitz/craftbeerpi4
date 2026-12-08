"""The strike water helper on the server: USE for the loaded recipe, its forecasts, the check on the strike in use
for the grain as it is today, and the commands the brew-day screen sends (GET and POST /step2/strike, its water,
grain, recipe figure and room writes, and a forecast for any strike).

The check on the grain (the state's grain_check) is BeerSmith's own strike sum with the grain at the boil kettle's
probe less its offset in place of the recipe's (cbpi.api.strike.grain_sum): where the grain would put the mash more
than 2 F (1.1 C) off the rest, it says so and gives the strike for this grain, which ADJUST STRIKE TO (POST
/step2/strike, do "adjust") sets. The state's check is still the forecast's, for the brew-day screens that read it.

The strike water is heated a little under the strike in use (the state's cut, CUT_SHARE): the water left in the HLT
after the move is still at that temperature, and the coil passes its heat to the mash once the wort pump runs, so the
mash lands a few degrees low and that heat brings it up to the rest rather than past it. The strike water step (a
BrewStart or a MashIn on the HLT) heats to the cut's heat_to, and the dough-in MashIn's pre-heat is worked out from it;
the check on the grain, ADJUST STRIKE TO, USE and the forecasts stay on the strike in use.

The model (cbpi.strike.model) runs in a worker process of its own (cbpi.strike.worker), at low priority, never in the
control loop. This controller looks at the numbers about once a real second: the recipe's (kept by its import, in
the basic data's mash_numbers, or given on Brew Day where it kept none and named there in typed; a mash step's own
grain weight where neither is), BrewStart's water or the brew day's own, the boil kettle's probe for the room and the
grain (less its offset, and nothing given or typed in its place), the Mash Tun's PID_HERMS settings and the rig's
numbers (config/strike_plant.json). When they move past what the last answer allows, it sets the worker on them and
says so (working), keeping the last answer until the new one comes. It never changes the strike water by itself: only
USE and BACK TO do.

Every temperature the screen sees and sends is in the brewery's unit (TEMP_UNIT), volumes in BrewStart's
Volume_Unit, masses in lb or kg. The model works in F, gallons and kg; this controller converts at its edges.

The brew day's own figures (the HLT's water, the grain's temperature and the room's by hand, the strike water before
the first USE, and where each USE or ADJUST wrote its figure, with the grain ADJUST was for) and the last answer are kept in config/strike_day.json with the
recipe's step ids: loading a recipe, the same one included, starts a new brew day.

For the Figures page: as the malt goes in, the forecast for the strike in force is kept in
config/strike_landings.jsonl (S1), and a worker of its own fits the share of the tun's steel the strike water warms to
those landings (S2, cbpi.strike.landings), kept in config/strike_fit.json. The numbers the rig has measured are sent in
the state's `measured` (S3), and set_measured / clear_measured write them to the plant file.
"""

import asyncio
import base64
import dataclasses
import datetime
import decimal
import hashlib
import importlib
import json
import logging
import math
import os
import queue
import subprocess
import sys
import threading
import time
import types

import yaml

from cbpi.api import clock, kettle_probes, level_warnings, readings
from cbpi.api.persist import atomic_write_json
from cbpi.api.step import StepState
from cbpi.api.strike import (BEERSMITH_MALT_HEAT, beersmith_strike, dough_in_limits, dough_in_temperature,
                             grain_sum, steel_warmed)
from cbpi.controller.step_controller import StepController
from cbpi.extension.hltpump import kettle_roles
from cbpi.strike import landings, model, vessels
from cbpi.strike import suggest as suggestion

logger = logging.getLogger(__name__)

#: How each problem with a reading is named, as the pre-brew check names it.
PROBE_REASONS = {"silent": "unreadable", "unproven": "never", "stale": "stale", "value": "not_a_number",
                 "implausible": "out_of_range"}


def _number(value):
    """A finite float, or None for a value missing, blank or not a number."""
    if value is None or isinstance(value, bool) or (isinstance(value, str) and not value.strip()):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _prop(item, key):
    props = getattr(item, "props", None)
    try:
        return props.get(key) if props is not None else None
    except Exception:  # noqa: BLE001
        return None


def _id_list(steps):
    return isinstance(steps, list) and all(isinstance(s, str) for s in steps)


def _blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def _written(entry):
    """Whether `entry` is a USE's record of a figure it wrote: {"step", "prop", "value", "unit"}."""
    return (isinstance(entry, dict) and isinstance(entry.get("step"), str)
            and entry.get("prop") in ("Temp", "Ready_Temp") and _number(entry.get("value")) is not None
            and entry.get("unit") in ("F", "C"))


class StrikeRefused(Exception):
    """A command refused, and nothing changed: the HTTP status, the error's code, and what else the answer says."""

    def __init__(self, status, error, **more):
        super().__init__(error)
        self.status = status
        self.error = error
        self.more = more

    def body(self):
        return dict(error=self.error, **self.more)


def _figure(x, places):
    """x to `places` places, halves up, as the web UI shows it."""
    return str(decimal.Decimal(repr(float(x))).quantize(decimal.Decimal(1).scaleb(-places), decimal.ROUND_HALF_UP))


def _places(a, b):
    """One place, or two where one would show a and b the same."""
    return 1 if _figure(a, 1) != _figure(b, 1) else 2


def hlt_low_words(left, least, unit):
    """The warning hlt_low in the strike water box's words: "Leaves 0.5 gal in the HLT, under its 3.0 gal minimum."
    Figures to one place, or to two where one place would show them the same."""
    places = _places(left, least)
    return "Leaves %s %s in the HLT, under its %s %s minimum." % (_figure(left, places), unit, _figure(least, places), unit)


def hlt_under_words(hlt, mash, unit):
    """The warning hlt_under in the strike water box's words: "Less than the 19.5 gal of mash water." The mash water to
    one place, or to two where one place would show the HLT water the same."""
    return "Less than the %s %s of mash water." % (_figure(mash, _places(hlt, mash)), unit)


# ---------------------------------------------------------------------------------------------------------------
# The worker process
# ---------------------------------------------------------------------------------------------------------------

class WorkerClient:
    """The worker process from the server's side.

    Started when first needed, with no window, and lowering its own priority. A thread of its own writes to it, so a
    write never waits in the event loop, and another reads its answers and hands each to the event loop. One that has
    ended is started again by the next message; `on_message` hears {"exit": code} when it ends."""

    def __init__(self, on_message):
        self.on_message = on_message
        self.proc = None
        self._out = None
        self._loop = None
        self._stopped = False

    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def send(self, message):
        # Once stop() has begun, nothing starts the worker again: the server is shutting down.
        if self._stopped:
            return
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        if not self.running():
            self._start()
        self._out.put(message)

    def _start(self):
        # The folder the server's own cbpi package is in, first on the worker's path, so the worker runs this code.
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(model.__file__))))
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(p for p in (root, env.get("PYTHONPATH")) if p)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        proc = subprocess.Popen([sys.executable, "-m", "cbpi.strike.worker"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, cwd=root,
                                creationflags=flags)
        out = queue.Queue()
        threading.Thread(target=self._write, args=(proc, out), name="strike-worker-in", daemon=True).start()
        threading.Thread(target=self._read, args=(proc, out), name="strike-worker-out", daemon=True).start()
        self.proc, self._out = proc, out

    @staticmethod
    def _write(proc, out):
        while True:
            message = out.get()
            if message is None:
                break
            try:
                proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
                proc.stdin.flush()
            except (OSError, ValueError):
                break
        try:
            proc.stdin.close()
        except (OSError, ValueError):
            pass

    def _read(self, proc, out):
        for line in proc.stdout:
            try:
                message = json.loads(line.decode("utf-8"))
            except ValueError:
                continue
            if isinstance(message, dict):
                self._hand(message)
        # The worker has ended, by itself or by stop(): its writer ends too, closing its end of the pipe, rather than
        # wait for a message that would never reach it. A worker started again has a writer and a pipe of its own.
        out.put(None)
        try:
            proc.stdout.close()
        except (OSError, ValueError):
            pass
        self._hand({"exit": proc.wait(), "pid": proc.pid})

    def _hand(self, message):
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self.on_message, message)
        except RuntimeError:  # the loop has closed
            pass

    def stop(self):
        self._stopped = True
        proc, out = self.proc, self._out
        self.proc = self._out = None
        if out is not None:
            out.put({"kind": "stop"})
            out.put(None)
        if proc is not None:
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()


# ---------------------------------------------------------------------------------------------------------------
# The rig's numbers
# ---------------------------------------------------------------------------------------------------------------

def _guess_fields(r):
    return dict(label=r.label, central=r.central, low=r.low, high=r.high, unit=r.unit, provenance=r.provenance,
                hot=r.hot, note=r.note)


def default_plant_file():
    """What config/strike_plant.json holds until the rig is measured further: the HLT as measured, each number not
    measured yet with its range, and the rig's setup. A number gets "measured": {"value", "date", "method"} only from
    a calibration result; it is then fixed at that value."""
    hlt = model.Hlt()
    return {
        "probe": "coil",
        "through_coil": True,
        "still_probe": 0.0,
        "hlt": dict(c=hlt.c, ua_pump_off=hlt.ua_pump_off, ua_pump_on=hlt.ua_pump_on, watts=hlt.watts,
                    probe_lag_s=hlt.probe_lag_s, steel_kg=hlt.steel_kg),
        "guesses": {name: {k: v for k, v in dict(central=r.central, low=r.low, high=r.high, note=r.note).items()
                           if v is not None}
                    for name, r in model.default_guesses(hlt).items()},
    }


def read_plant(data):
    """(Plant, setup) from the plant file's contents, each number not usable there taken from the defaults, and the
    setup: probe ("coil" or "tun"), through_coil, still_probe."""
    data = data if isinstance(data, dict) else {}
    base = model.Hlt()
    given = data.get("hlt") if isinstance(data.get("hlt"), dict) else {}
    hlt_fields = {}
    for name in ("c", "ua_pump_off", "ua_pump_on", "watts", "probe_lag_s", "steel_kg"):
        value = _number(given.get(name))
        hlt_fields[name] = value if value is not None and value > 0 else getattr(base, name)
    hlt = model.Hlt(**hlt_fields)
    guesses = model.default_guesses(hlt)
    stated = data.get("guesses") if isinstance(data.get("guesses"), dict) else {}
    for name, r in list(guesses.items()):
        entry = stated.get(name) if isinstance(stated.get(name), dict) else {}
        measured = entry.get("measured") if isinstance(entry.get("measured"), dict) else None
        value = _number(measured.get("value")) if measured else None
        if value is not None:
            guesses[name] = dataclasses.replace(r, central=value, low=value, high=value,
                                                      provenance=model.MEASURED)
            continue
        low, high = _number(entry.get("low")), _number(entry.get("high"))
        mid = _number(entry.get("central"))
        if name == "hlt_loss":
            if high is not None and high > 0:
                guesses[name] = dataclasses.replace(r, high=high)
            continue
        low = r.low if low is None else low
        high = r.high if high is None else high
        mid = r.central if mid is None else mid
        if low <= mid <= high:
            guesses[name] = dataclasses.replace(r, low=low, high=high, central=mid)
        else:
            logger.warning("strike_plant.json: %s's range %s-%s around %s doesn't hold together; the defaults are used",
                           name, low, high, mid)
    probe = data.get("probe") if data.get("probe") in ("coil", "tun") else "coil"
    still = _number(data.get("still_probe"))
    setup = dict(probe=probe, through_coil=data.get("through_coil") is not False,
                 still_probe=still if still is not None and 0.0 <= still <= 1.0 else 0.0)
    return model.Plant(hlt=hlt, guesses=guesses), setup


# ---------------------------------------------------------------------------------------------------------------
# The controller
# ---------------------------------------------------------------------------------------------------------------

class StrikeController:

    #: The websocket topic every screen hears: data is get_state().
    TOPIC = "strike"
    VERSION = 1
    DAY_FILE = "strike_day.json"
    PLANT_FILE = "strike_plant.json"
    RULE = "no worse"
    #: How far the HLT's water or a grain temperature given may move before USE is worked out again, in their units.
    SAME = 0.05
    #: How far the room may move before USE is worked out again.
    ROOM_SAME = {"F": 0.5, "C": 0.3}
    #: A room or a grain temperature the check on the grain and the forecast can use, as COMPARE PROBES judges a room's
    #: reading.
    ROOM_RANGE = {"F": (35.0, 120.0), "C": (1.5, 49.0)}
    #: BeerSmith's mash figures a recipe can lack (its mash_numbers' lacks), all of them for one imported without.
    ALL_LACKS = ("grain", "water", "tun", "infuse_temp", "grain_temp", "tun_temp")
    #: The recipe's figures that can be given on Brew Day where BeerSmith's are missing: the command's field, the
    #: mash_numbers field it is kept in, and its name in lacks and typed.
    TYPED_FIELDS = {"grain": "grain_kg", "strike_vol": "infuse_l"}
    TYPED_NAMES = {"grain": "grain", "strike_vol": "water"}
    #: Where mash_numbers keeps BeerSmith's own figure for each one the recipe editor changed ({grain_kg, infuse_l}),
    #: for the way back to it. A figure changed from BeerSmith's is named in typed too, as it isn't BeerSmith's.
    BEERSMITH_KEPT = "beersmith"
    #: MashInStep's own copy of each figure, which the recipe's takes the place of.
    STEP_COPIES = {"grain": "Grain_Kg", "strike_vol": "Mash_Water"}
    #: What those may be, in the state's mass_unit and vol_unit: a grain bill and a strike water no brew of this rig
    #: comes near either end of.
    TYPED_RANGE = {"grain": {"lb": (0.5, 200.0), "kg": (0.2, 90.0)},
                   "strike_vol": {"gal": (0.5, 100.0), "L": (2.0, 380.0)}}
    #: More than this above the rest is too far to trust (MashInStep.MAX_STRIKE_RISE_C).
    FAR = {"F": 27.0, "C": 15.0}
    #: Strikes the forecast endpoint takes.
    FORECAST_RANGE = {"F": (32.0, 212.0), "C": (0.0, 100.0)}
    #: Real seconds the forecast endpoint waits for the worker: the replays take real time, whatever the brewing
    #: clock's speed.
    FORECAST_WAIT = 120.0
    #: The order a change is named in when several moved.
    WHY_ORDER = ("vol", "grain", "room", "rest", "rig")
    #: Seconds on CraftBeerPi's clock after a landing's window ends before its readings are looked for at last.
    FIT_MARGIN_S = 60.0
    #: Real seconds between looks for a landing's readings while its window isn't over, at most and at least, and
    #: before a fit that failed is tried again.
    FIT_RECHECK_S = (5.0, 300.0)
    FIT_RETRY_S = 600.0
    #: Real seconds a fit may take before it is set going again.
    FIT_TIMEOUT_S = 3600.0
    #: The strikes the brew day keeps, each {"value", "unit"}: the last figure USE or ADJUST wrote (checked, for the
    #: strike's "check", or with ADJUST's the grain it was for, "grain", its "adjusted"), a strike set once the water has moved (after,
    #: which moves only MashIn's pre-heat), and by hand the HLT's target last seen before the move (hand).
    DAY_STRIKES = ("checked", "after", "hand")
    #: What the check on the grain can lack, in the order grain_check.misses names them: the strike in use, MashIn's
    #: rest, the mash water and the grain weight in force, a reading from the boil kettle's probe, and one a room can
    #: have.
    GRAIN_MISSES = ("strike", "rest", "mash_water", "grain_weight", "probe", "room")
    #: How far off the rest the mash may land before a check says so (state check.note, the forecast's landing, and
    #: grain_check.note, BeerSmith's balance with the probe's grain, under the rest), by unit: 2 F (1.1 C).
    CHECK_WITHIN = {"F": 2.0, "C": 1.1}
    #: How far over the rest the check on the grain lets the mash land before it says so (grain_check.note), by unit:
    #: 0.5 F (0.3 C). The HERMS heats and never cools, so a mash over its rest stays there, where one under is brought
    #: up.
    GRAIN_OVER_WITHIN = {"F": 0.5, "C": 0.3}
    #: How much of the cut that would bring the water left in the HLT and the mash to the rest together, were no heat
    #: lost, the strike water is heated under the strike in use (_cut_found): d = CUT_SHARE x (S - R) x (V - M) / V.
    #: The HLT's leftover is still at the strike once the mash water has moved, a HERMS can't cool, and the coil
    #: passes that heat to the mash once the wort pump runs, so heated to the strike itself the mash goes over the
    #: rest. All of the cut (1) lands the mash several degrees low and costs a quarter of an hour; the losses take the
    #: rest of it. 0.65 lands the mash a little lower than 0.6 did, where a step mash's first rest in a warm garage
    #: still went over: on the bench's Monte Carlo (mash_monte_carlo.py: Goldilocks and Test Recipe v5, garages 40 to
    #: 80 F, the rig's settings, the HLT losing 9 W/K) the worst over a rest went from 0.74 to 0.56 F with the probe
    #: at the HERMS outlet, and from 0.61-0.79 to 0.47-0.53 F with a checked probe in the mash, PID_HERMS holding the
    #: mash 0.45 or 0.25 F under a rest alike.
    CUT_SHARE = 0.65
    #: The least cut kept, in the brewery's unit: anything smaller is none.
    CUT_LEAST = 0.05
    #: Why no landing was kept as the malt went in, as the log says it.
    NOT_LANDED = {"no_answer": "the box had no forecast for the strike water in force",
                  "no_strike": "the strike water in force isn't known"}

    def __init__(self, cbpi, watch=True):
        self.cbpi = cbpi
        self.watch = watch
        self.day = {"steps": None, "vol": None, "was": None, "used": None, "landed": None, "checked": None, "after": None,
                    "hand": None}
        self.answer = None
        self.job = None
        self.failed = None
        self._ids = 0
        self._asked = {}
        self._unforecast = set()
        self._task = None
        self._pushed = None
        self._plant_cache = None
        self._planned_seen = None
        self._landing_said = None
        self.fit = None
        self._fitting = None
        self._fit_recheck = None
        self._fit_said = None
        self.client = WorkerClient(self._heard)
        self.fitter = WorkerClient(self._fit_heard)
        app = getattr(cbpi, "app", None)
        if app is not None and hasattr(app, "on_cleanup"):
            app.on_cleanup.append(self.shutdown)

    async def init(self):
        self._load_day()
        self._load_fit()
        if self.watch:
            self._task = asyncio.get_running_loop().create_task(self._watch())

    async def shutdown(self, app=None):
        if self._task is not None:
            self._task.cancel()
            self._task = None
        # A forecast asked for by the endpoint is ("ask", future); one asked for the state is ("state", plan, key).
        for entry in list(self._asked.values()):
            if entry[0] == "ask" and not entry[1].done():
                entry[1].cancel()
        self._asked.clear()
        self.client.stop()
        self.fitter.stop()

    async def _watch(self):
        said = None
        while True:
            # About once a real second, whatever the brewing clock's speed: a look at the numbers, not a timing.
            await clock.sleep(max(1.0, clock.scale()))
            try:
                self.update()
                said = None
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - one bad look must not end the watch
                if str(e) != said:
                    said = str(e)
                    logger.warning("Strike water: could not look at the numbers: %s", e)

    # -- the brew day's file -------------------------------------------------------------------------------------

    def _day_path(self):
        return self.cbpi.config_folder.get_file_path(self.DAY_FILE)

    def _load_day(self):
        try:
            with open(self._day_path(), encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return
        except Exception as e:  # noqa: BLE001 - a brew day that can't be read starts afresh
            logger.warning("Strike water: %s could not be read, so the brew day starts afresh: %s", self.DAY_FILE, e)
            return
        if not isinstance(data, dict) or not _id_list(data.get("steps")):
            return
        self.day = {"steps": data["steps"]}
        for key in ("vol", "was") + self.DAY_STRIKES:
            value = data.get(key)
            self.day[key] = value if isinstance(value, dict) and _number(value.get("value")) is not None else None
        used = data.get("used")
        used = [u for u in used if _written(u)] if isinstance(used, list) else []
        self.day["used"] = used or None
        landed = data.get("landed")
        self.day["landed"] = landed if landed is True or isinstance(landed, str) else None
        answer = data.get("answer")
        if isinstance(answer, dict) and isinstance(answer.get("plan"), str) and isinstance(answer.get("_job"), dict):
            if answer.get("levers_status") == "working":
                answer["levers_status"] = "overtaken"
            self.answer = answer

    def _save_day(self):
        data = dict(self.day, answer=self.answer)
        try:
            atomic_write_json(self._day_path(), data)
        except Exception as e:  # noqa: BLE001 - kept in memory either way
            logger.warning("Strike water: could not save %s: %s", self.DAY_FILE, e)

    def recipe_temps(self, profile):
        """The strike water as the Recipe Book keeps it (StepController.book_data), the recipe, not this brew:
        {step id: {prop: temperature}}, the brewery's unit, for each of the strike water step's Temp and BrewStart's
        Ready_Temp that still holds the figure USE wrote there - what it was before the first USE (the day's was).

        Empty when the brew day isn't the steps' in `profile`, there was no USE, or BACK TO since. A temperature typed
        over USE's is the brewer's own, so it isn't given: the book keeps it as typed.
        """
        ids = [getattr(s, "id", None) for s in profile]
        was, used = self.day.get("was"), self.day.get("used")
        if not ids or self.day.get("steps") != ids or not was or not used:
            return {}
        unit = readings.temp_unit(self.cbpi)
        back = self._to_unit(_number(was.get("value")), was.get("unit"), unit, "temp")
        if back is None:
            return {}
        steps = dict(zip(ids, profile))
        found = {}
        for entry in used:
            step = steps.get(entry["step"])
            held = _number(_prop(step, entry["prop"])) if step is not None else None
            wrote = self._to_unit(_number(entry["value"]), entry["unit"], unit, "temp")
            # USE writes its figure to the tenth, so one within half of that is still its own.
            if held is not None and abs(held - wrote) < 0.05:
                found.setdefault(entry["step"], {})[entry["prop"]] = round(back, 1)
        return found

    # -- the rig's file ------------------------------------------------------------------------------------------

    def _plant(self):
        path = self.cbpi.config_folder.get_file_path(self.PLANT_FILE)
        try:
            stamp = os.stat(path).st_mtime_ns
        except FileNotFoundError:
            stamp = None
            try:
                atomic_write_json(path, default_plant_file(), indent=4)
                stamp = os.stat(path).st_mtime_ns
            except Exception as e:  # noqa: BLE001 - the defaults are used either way
                logger.warning("Strike water: could not write %s: %s", self.PLANT_FILE, e)
        if self._plant_cache is not None and self._plant_cache[0] == stamp and stamp is not None:
            return self._plant_cache[1]
        data = {}
        if stamp is not None:
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as e:  # noqa: BLE001
                logger.warning("Strike water: %s could not be read, so the defaults are used: %s",
                               self.PLANT_FILE, e)
        found = read_plant(data)
        # The file as read, too: read_plant leaves out what a measured number says besides its value.
        self._plant_cache = (stamp, found, data if isinstance(data, dict) else {})
        return found

    def _plant_data(self):
        """The plant file as last read, a copy."""
        self._plant()
        return json.loads(json.dumps(self._plant_cache[2], default=str)) if self._plant_cache else {}

    # -- looking at the numbers ----------------------------------------------------------------------------------

    def _room(self, bk, unit):
        """(the room, why not): the boil kettle's probe less its offset, to 0.1, as COMPARE PROBES reads it."""
        if bk is None:
            return None, "no_kettle"
        sensor_id = getattr(bk, "sensor", None) or None
        if sensor_id is None:
            return None, "no_probe"
        sensors = getattr(self.cbpi, "sensor", None)
        sensor = sensors.find_by_id(sensor_id) if sensors is not None else None
        if sensor is None:
            return None, "missing"
        state = sensors.get_sensor_value(sensor_id) if getattr(sensor, "instance", None) is not None else None
        value, problem = readings.assess(state, unit=unit, celsius=readings.KETTLE_C)
        if problem is not None:
            return None, PROBE_REASONS.get(problem[0], problem[0])
        offset = _number(_prop(sensor, "offset")) or 0.0
        return round(value - offset, 1), None

    @staticmethod
    def _step_grain(mash_in, profile):
        """The grain weight, kg, a mash step keeps itself (MashInStep's Grain_Kg on Brew Steps), for a recipe whose
        import kept none of BeerSmith's and with none given on Brew Day: the mash step's, else the first MashInStep's
        that has one. None without."""
        for s in ([mash_in] if mash_in is not None else []) + [s for s in profile if s.type == "MashInStep"]:
            kg = _number(_prop(s, "Grain_Kg"))
            if kg is not None and kg > 0:
                return kg
        return None

    def _herms(self, mt, unit):
        """(PID_HERMS's settings for the model, in F, and where its code is), or None when the Mash Tun's logic isn't
        PID_HERMS. Each setting is read as PID_HERMS.run() reads it: blank is its own default."""
        types_ = getattr(self.cbpi.kettle, "types", None) or {}
        cls = (types_.get(getattr(mt, "type", None)) or {}).get("class")
        module = sys.modules.get(getattr(cls, "__module__", None) or "")
        if cls is None or module is None or not hasattr(module, "PIDArduino") \
                or not hasattr(cls, "OUTER_LOOP_RATIO"):
            return None
        try:
            blank = cls.blank_defaults(unit)
        except Exception:  # noqa: BLE001 - an older PID_HERMS: its table in C
            blank = dict(getattr(cls, "BLANK", {}))

        def read(name, default):
            value = _number(_prop(mt, name))
            return float(default) if value is None else value

        sample = read("SampleTime", blank.get("SampleTime", 5))
        if not 1.0 <= sample <= 60.0:
            sample = float(blank.get("SampleTime", 5))
        floor = 1.0 if unit == "C" else 2.0
        delta = max(read("DeltaTemp", blank.get("DeltaTemp", 3.0)), floor)
        mashin_delta = max(delta, read("MashIn_DeltaTemp", delta))
        within = _number(_prop(mt, "MashIn_Pump_Within"))
        within = within if within is not None and within > 0 else 0.0
        # Gains per degree, and bands in degrees, turned into F: the outer loop's gains are degrees per degree and
        # need nothing.
        per = 1.8 if unit == "C" else 1.0
        settings = dict(
            sample_time=sample,
            p=read("P", blank.get("P", 2.0)), i=read("I", blank.get("I", 0.005)), d=read("D", blank.get("D", 0.0)),
            hlt_p=read("HLT_P", blank.get("HLT_P", 117.0795)) / per,
            hlt_i=read("HLT_I", blank.get("HLT_I", 0.2747)) / per,
            hlt_d=read("HLT_D", blank.get("HLT_D", 41.58)) / per,
            delta_f=delta * per, mashin_delta_f=mashin_delta * per, mashin_pump_within_f=within * per,
            max_output=read("Max_Output", blank.get("Max_Output", 100)),
            # Pump rests aren't replayed: a pump that rests moves less heat than one that runs, so the replay with it
            # running counts the hotter mash, and USE errs low.
            pump_rest=False,
            tolerance_f=0.3 * 1.8 if unit == "C" else 0.5,
            # MashInStep.PREHEAT_REACHED_WITHIN: a pre-heat over the rest is reached to within a DS18B20's step.
            preheat_tolerance_f=0.0625 * 1.8)
        return settings, {"module": cls.__module__, "file": getattr(module, "__file__", None)}

    def _vol_unit(self, bs, unit):
        if bs is not None:
            given = str(_prop(bs, "Volume_Unit") or "").strip().lower()
            if given.startswith("gal"):
                return "gal"
            if given in ("l", "liter", "litre", "liters", "litres"):
                return "L"
        return "gal" if unit == "F" else "L"

    @staticmethod
    def ceiling(unit):
        """MashInStep's ceiling for any strike water (MAX_STRIKE_ABS_C), in the brewery's unit: 179.6 F, 82.0 C."""
        return round(model.MAX_STRIKE_F, 1) if unit == "F" else model.MAX_STRIKE_C

    @staticmethod
    def _to_unit(value, from_unit, to_unit, kind):
        """A temperature ("temp") or a volume ("vol") in another unit."""
        if value is None or from_unit == to_unit:
            return value
        if kind == "temp":
            return model.f_of(value) if to_unit == "F" else model.c_of(value)
        return value * model.L_PER_GAL if to_unit == "L" else value / model.L_PER_GAL

    #: BrewStart's mark that it has begun heating its kettle itself (its HEATING_PROP, 1.3.0 on), for a BrewStart
    #: whose class doesn't say.
    BREWSTART_HEATING = "_brewstart_heating"

    @staticmethod
    def _heats_the_hlt(bs, hlt):
        """Whether BrewStart `bs` heats the HLT itself, holds the water and asks for it to be moved - a BrewStart on
        the HLT from 1.3.0, which has change_target for USE and BACK TO, whatever its Timing: Start at and Ready by
        both heat the water to Ready_Temp and hold it (1.3.0.post7), and a blank Timing is Ready by. With no strike
        water step on the HLT before the Mash Tun's MashIn, it is the strike water step then, its Ready_Temp the
        strike water's temperature."""
        if bs is None or hlt is None:
            return False
        if _prop(bs, "Heat_Kettle") != hlt.id:
            return False
        return callable(getattr(getattr(bs, "instance", None), "change_target", None))

    def _heating(self, step):
        """Whether BrewStart `step` has begun heating its kettle itself: its mark, kept with the step."""
        key = getattr(type(getattr(step, "instance", None)), "HEATING_PROP", None) or self.BREWSTART_HEATING
        return bool(_prop(step, key))

    @staticmethod
    def _strike_prop(si, bs):
        """Where strike water step `si` keeps the strike water's temperature: Temp, or a BrewStart's Ready_Temp."""
        return "Ready_Temp" if si is not None and si is bs else "Temp"

    def _campden(self, bs, unit):
        """The Campden tablets BrewStart gives for its water volume, rounded as its own message rounds them (up to a
        quarter tablet), or None when its Campden reminder is off or its volume isn't usable."""
        instance = getattr(bs, "instance", None) if bs is not None else None
        if instance is None:
            return None
        dose = getattr(instance, "campden_dose", None)
        if callable(dose):
            try:
                return dose()
            except Exception:  # noqa: BLE001
                return None
        # A BrewStart before 1.2.0.post8: the same rule, from its own schedule module.
        if str(_prop(bs, "Campden_Reminder") or "No") != "Yes":
            return None
        try:
            package = type(instance).__module__.rpartition(".")[0]
            schedule = importlib.import_module(package + ".schedule")
            return schedule.campden_tablets(schedule.litres(_prop(bs, "Volume"), _prop(bs, "Volume_Unit"), unit))
        except Exception:  # noqa: BLE001
            return None

    def _day_figure(self, key, look, kind="temp"):
        """A figure the brew day keeps ({"value", "unit"}) for these steps, in the brewery's unit, to 0.1, or None."""
        kept = self.day.get(key) if self.day.get("steps") == look.ids else None
        if not isinstance(kept, dict):
            return None
        value = self._to_unit(_number(kept.get("value")), kept.get("unit"), look.unit, kind)
        return None if value is None else round(value, 1)

    @staticmethod
    def _waiting_for_malt(mi):
        """Whether the dough-in MashIn `mi` has asked for the malt: it waits for it, or is done."""
        if mi is None:
            return False
        if mi.status == StepState.DONE:
            return True
        instance = getattr(mi, "instance", None)
        key = getattr(type(instance), "WAITING_FOR_MALT_PROP", None) or "_waiting_for_malt"
        return bool(_prop(mi, key)) or bool(getattr(instance, "_waiting_for_malt", False))

    def _strike_value(self, L):
        """The strike in use, in the brewery's unit: the strike water step's figure (BrewStart's Ready_Temp, or a
        MashIn on the HLT's Temp), or by hand the HLT's target for the day; once the water has moved, a strike set
        since (the day's "after"), and by hand the HLT's target last seen before the move (the day's "hand"), as
        PID_HERMS has the HLT's target by then. None while the helper is off for any reason but the malt in."""
        if L.off is not None and L.off != "malt_in":
            return None
        moved = L.phase == "moved" or L.off == "malt_in"
        if moved:
            after = self._day_figure("after", L)
            if after is not None:
                return after
        if L.si is not None:
            return L.inputs["planned"]
        if moved:
            hand = self._day_figure("hand", L)
            if hand is not None:
                return hand
        return L.inputs["planned"]

    def _strike_found(self, L, numbers, rest, room, mt_figure, typed_figures, infuse_l, grain_kg):
        """(the state's strike, the steel whose allowance the model's dough-in MashIn takes off: (kg of water or None,
        its temperature in the brewery's unit or None for the room's)) - with BeerSmith's strike, the part of the steel
        it counted that the moved water warms (steel_warmed), else the Hardware page's whole mash tun.

        strike: {"value", "from", "beersmith", "stale", "mashin", "asked", "stall", "range", "balance"}. from is
        "beersmith" (BeerSmith's figure, to 0.1), "rest" (no BeerSmith figure, and the first rest), "adjusted" (what
        ADJUST STRIKE TO wrote for the grain, still there), "check" (what USE wrote, still there) or "yours". mashin, the dough-in MashIn's pre-heat for it (dough_in_temperature): with
        BeerSmith's strike, the strike less the cut (_cut_found, L.cut) less BeerSmith's allowance for the steel the
        moved water warms; without it, the strike less the cut less the allowance for the Hardware page's whole mash
        tun at the room's temperature, only where that is over the rest; None where MashIn heats to its own Temp (or
        its Grain_Sensor strike)."""
        unit = L.unit
        value = self._strike_value(L)
        bs = beersmith_strike(numbers, unit) if numbers else None
        checked = self._day_figure("checked", L)
        if value is None:
            source = None
        elif bs is not None and abs(value - bs) < 0.05:
            source = "beersmith"
        elif bs is None and rest is not None and abs(value - rest) < 0.05:
            source = "rest"
        elif checked is not None and abs(value - checked) < 0.05:
            kept = self.day.get("checked") if self.day.get("steps") == L.ids else None
            source = "adjusted" if isinstance(kept, dict) and _number(kept.get("grain")) is not None else "check"
        else:
            source = "yours"
        mi = L.mi
        water_l = self._water_in_force(infuse_l, mi)
        has_bs = numbers is not None and _number(numbers.get("infuse_temp_c")) is not None
        whole = None if mt_figure is None else mt_figure["kg"] * mt_figure["specific_heat"]
        if has_bs:
            counted = steel_warmed(numbers)
            tun_t = _number(numbers.get("tun_temp_c"))
            if counted is not None and counted > 0 and tun_t is None:
                counted = None
            steel = (counted, None if tun_t is None else (model.f_of(tun_t) if unit == "F" else tun_t))
        else:
            steel = (whole, None)
        mashin = None
        L.cut = self._cut_found(L, value, rest, water_l)
        heated = value if L.cut is None else L.cut["heat_to"]
        if value is not None and mi is not None and rest is not None:
            tun = None if has_bs or whole is None or room is None else (whole, room)
            mashin = dough_in_temperature(heated, numbers, unit, rest, water_l=water_l, tun=tun)
            if mashin is not None and not has_bs and mashin < rest + 0.05:
                # Without BeerSmith's figures nothing over the rest: MashIn heats to its own Temp, as before.
                mashin = None
        limits = dough_in_limits(rest, unit)
        asked = self._waiting_for_malt(mi)
        stall = None
        instance = getattr(mi, "instance", None) if mi is not None else None
        found = getattr(instance, "preheat_stall", None)
        if isinstance(found, dict) and not asked and mi.status == StepState.ACTIVE:
            stall = dict(short=round(float(found.get("short", 0.0)), 1), min=int(found.get("min", 0)))
        grain_heat = None if grain_kg is None else round(BEERSMITH_MALT_HEAT * grain_kg, 3)
        tun_shown = steel[1] if has_bs else room
        # steel: the steel whose allowance MashIn's pre-heat takes off. preheat: how a screen works that pre-heat out
        # from these for a strike being typed - "allowance", the strike less the cut (cut_per x (strike - rest), up to
        # the 0.1 above; none where cut_per is None) less steel x (rest - tun) / water (dough_in_temperature).
        balance = dict(water=None if water_l is None else round(water_l, 3),
                       steel=None if steel[0] is None else round(steel[0], 3),
                       tun=None if tun_shown is None else round(tun_shown, 1), grain=grain_heat,
                       rest=rest, top=None if limits is None else round(limits[1], 1), preheat="allowance",
                       cut_per=None if L.cut is None else L.cut["per"])
        shown = dict(value=value, **{"from": source}, beersmith=bs,
                     stale=source == "beersmith" and bool({"water", "grain"} & set(typed_figures)),
                     mashin=mashin, asked=asked, stall=stall,
                     range=None if limits is None else [round(limits[0], 1), round(limits[1], 1)], balance=balance)
        return shown, steel

    def _cut_found(self, L, strike, rest, water_l):
        """How far under the strike in use the strike water is heated (the state's cut): d = CUT_SHARE x (S - R) x
        (V - M) / V, S the strike in use, R MashIn's rest, V the HLT's water (BrewStart's Volume, else the brew day's)
        and M the mash water in force, both in the state's vol_unit, M unrounded. d goes up to the 0.1 above; the HLT
        is heated to S - d, and the dough-in MashIn's pre-heat is worked out from S - d. {"value": d, "heat_to": S - d,
        "unit": the brewery's temperature unit, "vol_unit", "hlt": V, "mash": M to 0.01, "strike": S, "rest": R,
        "share": (V - M) / V to 0.001, "per": CUT_SHARE x (V - M) / V to 0.0001, "step": the strike water step's id (a
        BrewStart on the HLT or a MashIn on the HLT, which heat to heat_to), None by hand}, or None: the helper off
        (but once the malt is in, the cut the day's strike water was heated with is still found, for Figures' landing),
        a figure missing, no strike over the rest, no water left in the HLT after the mash water, a cut under
        CUT_LEAST, or the strike water heated in the mash tun (BrewStart's Heat_Kettle the Mash Tun), where no HLT water
        is left at the strike."""
        if L.off not in (None, "malt_in") or strike is None or rest is None or water_l is None or water_l <= 0:
            return None
        if L.si is None and L.bs is not None and L.mt is not None and _prop(L.bs, "Heat_Kettle") == L.mt.id:
            return None
        vol = L.inputs.get("vol")
        if vol is None or vol <= 0:
            return None
        mash = water_l / model.L_PER_GAL if L.vol_unit == "gal" else water_l
        if vol <= mash + 1e-9 or strike <= rest + 1e-9:
            return None
        per = self.CUT_SHARE * (vol - mash) / vol
        raw = per * (strike - rest)
        if raw < self.CUT_LEAST:
            return None
        d = math.ceil(raw * 10 - 1e-6) / 10
        return dict(value=round(d, 1), heat_to=round(strike - d, 1), unit=L.unit, vol_unit=L.vol_unit,
                    hlt=round(vol, 2), mash=round(mash, 2), strike=strike, rest=rest, share=round((vol - mash) / vol, 3),
                    per=round(per, 4), step=getattr(L.si, "id", None))

    @staticmethod
    def _water_in_force(infuse_l, mi):
        """The mash water in force, litres: the recipe's (mash_numbers' infuse_l), else the dough-in MashIn's own
        Mash_Water, else None."""
        if infuse_l is not None or mi is None:
            return infuse_l
        own = _number(_prop(mi, "Mash_Water"))
        return own if own is not None and own > 0 else None

    def _look(self):
        """Everything worked out from what CraftBeerPi holds now, for the state, the decisions and the commands."""
        cbpi = self.cbpi
        unit = readings.temp_unit(cbpi)
        stepper = getattr(cbpi, "step", None)
        profile = list(getattr(stepper, "profile", None) or [])
        basic = getattr(stepper, "basic_data", None)
        basic = basic if isinstance(basic, dict) else {}
        L = types.SimpleNamespace(unit=unit, mass_unit="lb" if unit == "F" else "kg", ids=[s.id for s in profile],
                                  off=None, phase=None, by=None, bs=None, si=None, mi=None, hlt=None, mt=None, bk=None,
                                  herms=None, pid=None, sample_time=None, model=None, key=None, numbers=None,
                                  measured=None, vessels=None, tun_now=None, cut=None)
        name = basic.get("name")
        L.name = name if profile and isinstance(name, str) and name.strip() else None
        try:
            roles = kettle_roles(cbpi)
        except Exception:  # noqa: BLE001
            roles = {}
        L.hlt, L.mt, L.bk = roles.get("hlt"), roles.get("mt"), roles.get("bk")

        if not profile:
            L.off = "no_recipe"
        elif L.mt is None:
            L.off = "no_mash_tun"
        elif L.hlt is None:
            L.off = "no_hlt"
        else:
            found = self._herms(L.mt, unit)
            if found is None:
                L.off = "not_herms"
            else:
                # A SampleTime the replay can't step through is a number missing, not a reason the helper is off: the
                # box stays, and says so.
                L.herms, L.pid = found
                L.sample_time = L.herms["sample_time"]
                at = next((i for i, s in enumerate(profile) if _prop(s, "Kettle") == L.mt.id), None)
                if at is None or profile[at].type != "MashInStep":
                    L.off = "no_mash_in"
                else:
                    L.mi = profile[at]
                    before = profile[:at]
                    L.si = next((s for s in before if s.type == "MashInStep" and _prop(s, "Kettle") == L.hlt.id), None)
                    L.bs = next((s for s in before if s.type == "BrewStart"), None)
                    if L.si is None and self._heats_the_hlt(L.bs, L.hlt):
                        L.si = L.bs
                    if L.mi.status == StepState.DONE:
                        L.off = "malt_in"
        if L.bs is None and profile:
            L.bs = next((s for s in profile if s.type == "BrewStart"), None)
        # Where the strike water step keeps the strike water's temperature: a BrewStart that heats the HLT itself in
        # its Ready_Temp.
        L.strike_prop = self._strike_prop(L.si, L.bs)
        L.by = None if L.off else ("step" if L.si is not None else "hand")
        if L.off is None:
            started = (StepState.ACTIVE, StepState.STOP, StepState.ERROR)
            # A BrewStart heats once its heating has begun: before that it waits for its time.
            heats = L.si is not None and (L.si is not L.bs or self._heating(L.si))
            if L.mi.status in started or (L.si is not None and L.si.status == StepState.DONE):
                L.phase = "moved"
            elif heats and L.si.status in started:
                L.phase = "heat"
            else:
                L.phase = "plan"

        # The recipe's numbers, as its import kept them, or as given on Brew Day where it kept none (typed). Without
        # either, the grain weight a mash step keeps itself on Brew Steps (MashInStep's Grain_Kg).
        L.vol_unit = self._vol_unit(L.bs, unit)
        numbers = basic.get("mash_numbers") if isinstance(basic.get("mash_numbers"), dict) else {}
        grain_kg = _number(numbers.get("grain_kg"))
        infuse_l = _number(numbers.get("infuse_l"))
        for_grain_l = _number(numbers.get("for_grain_l"))
        tun_kg = _number(numbers.get("tun_kg"))
        tun_heat = _number(numbers.get("tun_cal_g_c"))
        grain_kg = grain_kg if grain_kg and grain_kg > 0 else None
        infuse_l = infuse_l if infuse_l and infuse_l > 0 else None
        typed_figures = [t for t in numbers.get("typed", []) if t in self.TYPED_NAMES.values()] \
            if isinstance(numbers.get("typed"), list) else []
        grain_from = None if grain_kg is None else "typed" if "grain" in typed_figures else "beersmith"
        if grain_kg is None:
            grain_kg = self._step_grain(L.mi, profile)
            grain_from = None if grain_kg is None else "step"
        mass = (lambda kg: None if kg is None else round(kg / model.LB if unit == "F" else kg, 1))
        vol_of_l = (lambda litres: None if litres is None else
                    round(litres / model.L_PER_GAL if L.vol_unit == "gal" else litres, 2))
        temp_of_c = (lambda c: None if c is None else round(model.f_of(c) if unit == "F" else c, 1))
        strike_vol, for_grain = vol_of_l(infuse_l), vol_of_l(for_grain_l)
        dead = None
        if strike_vol is not None and for_grain is not None:
            dead = round(max(0.0, strike_vol - for_grain), 2)
        infuse_c = _number(numbers.get("infuse_temp_c"))
        lacks = [x for x in numbers.get("lacks", []) if isinstance(x, str)] if numbers else list(self.ALL_LACKS)
        # BeerSmith's own figure for each one changed from it in the recipe editor, in the state's units.
        kept = self._beersmith_kept(numbers)
        changed = {}
        if "grain" in typed_figures and kept.get("grain_kg") is not None:
            changed["grain"] = mass(kept["grain_kg"])
        if "water" in typed_figures and kept.get("infuse_l") is not None:
            changed["strike_vol"] = vol_of_l(kept["infuse_l"])
        L.recipe = None if not profile else dict(
            name=L.name, steps=list(L.ids), grain=mass(grain_kg), strike_vol=strike_vol, for_grain=for_grain,
            dead=dead, tun=mass(tun_kg if tun_kg and tun_kg > 0 else None),
            tun_heat=tun_heat if tun_kg and tun_kg > 0 else None,
            beersmith=None if infuse_c is None else dict(
                strike=temp_of_c(infuse_c), grain=temp_of_c(_number(numbers.get("grain_temp_c"))),
                tun=temp_of_c(_number(numbers.get("tun_temp_c")))),
            lacks=lacks, typed=typed_figures, grain_from=grain_from, changed=changed)
        # The tun's steel as the model counts it: the Mash Tun's own figures from the Hardware page when it has
        # them, else the recipe's (BeerSmith's TUN_WEIGHT and TUN_SPECIFIC_HEAT), else none.
        beersmith_tun = (tun_kg, tun_heat) if tun_kg and tun_kg > 0 and tun_heat else None
        mt_figure, hlt_figure = vessels.figure(L.mt, unit), vessels.figure(L.hlt, unit)
        if mt_figure is not None:
            L.tun_now = (mt_figure["kg"], mt_figure["specific_heat"])
        else:
            L.tun_now = beersmith_tun

        # The numbers now.
        rest = _number(_prop(L.mi, "Temp")) if L.mi is not None else None
        if L.si is not None:
            planned = _number(_prop(L.si, L.strike_prop))
        elif L.hlt is not None and L.off is None:
            planned = _number(getattr(L.hlt, "target_temp", None))
            planned = planned if planned is not None and planned > 0 else None
        else:
            planned = None
        if L.bs is not None:
            vol, vol_from = _number(_prop(L.bs, "Volume")), "brewstart"
            vol = vol if vol is not None and vol > 0 else None
        else:
            kept = self.day.get("vol") if self.day.get("steps") == L.ids else None
            vol = self._to_unit(_number(kept.get("value")), kept.get("unit"), L.vol_unit, "vol") if kept else None
            vol_from = "brewday"
        low, high = self.ROOM_RANGE[unit]
        # The grain, and the room it sits in, are at the boil kettle's probe less its offset, always: no figure typed or
        # given stands for either (BrewStart's Grain_Temp is BrewStart's own). A probe without a reading a room can have
        # is a figure missing.
        probe_room, room_why = self._room(L.bk, unit)
        probe_usable = probe_room is not None and low <= probe_room <= high
        room, room_from = probe_room, "probe"
        grain = room
        left = None if vol is None or strike_vol is None else round(vol - strike_vol, 2)
        # The least the HLT keeps over its element and coil: figures that take it lower are warned of (warnings).
        L.least = vessels.least_water(L.hlt, unit, L.vol_unit)
        plant, setup = self._plant()
        # Where the Mash Tun's own probe sits, when the Hardware page says (Kettle.probe_at): the forecast reads that
        # in place of config/strike_plant.json's probe - "coil" at the HERMS outlet, "tun" at the tun's outlet.
        placed = kettle_probes.stored("probe_at", getattr(L.mt, "probe_at", None)) if L.mt is not None else None
        if placed in kettle_probes.PLACES:
            setup = dict(setup, probe="tun" if placed == "tun_outlet" else "coil")
        plant, hlt_from = vessels.with_hlt(plant, hlt_figure)
        L.vessels = vessels.shown(mt_figure, hlt_figure, hlt_from, beersmith_tun, unit)
        L.plant, L.setup = plant, setup
        L.inputs = dict(rest=rest, planned=None if planned is None else round(planned, 1),
                        vol=None if vol is None else round(vol, 2), vol_from=vol_from, left=left,
                        least=L.least["value"], least_from=L.least["from"],
                        # The sparge water the HLT can give: what the mash water leaves, less the least it keeps over
                        # its element and coil; under 0, none.
                        sparge=None if left is None else round(left - L.least["value"], 2),
                        campden=self._campden(L.bs, unit) if L.bs is not None and vol is not None else None,
                        # room_given and typed: none, as the forecast takes no figure given for the room or the grain.
                        room=room, room_why=room_why, room_from=room_from, room_given=None,
                        room_probe=probe_room, typed=None, grain=grain, grain_from="probe", probe=setup["probe"])
        # Every number missing, in the order the box names them; the first is the state's miss, which older screens read
        L.misses = [name for name, missing in (
            ("recipe", grain_kg is None or infuse_l is None or rest is None),
            # A SampleTime that isn't a whole number of seconds: no step of the replay divides it.
            ("sample_time", L.sample_time is not None and model.step_for(L.sample_time) is None),
            ("probe", room_from == "probe" and probe_room is None),
            ("room", room_from == "probe" and probe_room is not None and not probe_usable),
            ("vol", vol is None or (strike_vol is not None and vol < strike_vol - 1e-9))) if missing]
        L.miss = L.misses[0] if L.misses else None
        # What the figures would do that they shouldn't, blocking nothing: the mash water leaving less in the HLT than
        # covers its element and coil (hlt_low), or more mash water than HLT water (hlt_under). None while the liquid
        # level warnings are off (level_warnings, WATER_LEVEL_WARNINGS No).
        L.warnings = ["hlt_low"] if left is not None and left < L.least["value"] - 1e-9 else []
        if vol is not None and strike_vol is not None and vol < strike_vol - 1e-9:
            # Less HLT water than the mash water: said in place of hlt_low, which it also is.
            L.warnings = ["hlt_under"]
        if not level_warnings.on(self.cbpi):
            L.warnings = []

        # The strike in use, where it came from, and what the dough-in MashIn heats the moved water to for it.
        L.strike, L.steel = self._strike_found(L, numbers, rest, room, mt_figure, typed_figures, infuse_l, grain_kg)
        # BeerSmith's strike sum for the figures in force, for the check on the grain: the mash water and grain weight
        # in force, and where BeerSmith's steel can't be worked out, the mash tun's whole steel at the room's.
        tun = None if L.tun_now is None or room is None else (L.tun_now[0] * L.tun_now[1], room)
        water_now = self._water_in_force(infuse_l, L.mi)
        L.grain_sum = grain_sum(numbers, unit, rest, water_l=water_now, grain_kg=grain_kg, tun=tun)
        L.grain_misses = [name for name, missing in (
            ("strike", L.strike["value"] is None), ("rest", rest is None),
            ("mash_water", water_now is None or water_now <= 0), ("grain_weight", grain_kg is None or grain_kg <= 0),
            ("probe", probe_room is None), ("room", probe_room is not None and not probe_usable)) if missing]

        L.rig = dict(through_coil=setup["through_coil"], still_probe=setup["still_probe"])
        L.guesses = None
        if L.miss is None and L.off is None:
            to_f = (lambda t: t) if unit == "F" else model.f_of
            gal = (lambda v: v) if L.vol_unit == "gal" else (lambda v: v / model.L_PER_GAL)
            brew = dict(grain_kg=grain_kg, strike_gal=infuse_l / model.L_PER_GAL, rest_f=to_f(rest),
                        hlt_total_gal=max(gal(vol), infuse_l / model.L_PER_GAL),
                        tun_kg=L.tun_now[0] if L.tun_now else 0.0,
                        tun_cal_g_c=L.tun_now[1] if L.tun_now else 0.0,
                        steel_counted_kg=L.steel[0],
                        steel_from_f=None if L.steel[1] is None else to_f(L.steel[1]),
                        garage_f=to_f(room), grain_given_f=None,
                        probe=setup["probe"])
            flow = dict(stop_pump_at_strike=str(_prop(L.mi, "Stop_Pump_At_Strike") or "Yes") != "No",
                        hlt_pump_runs=str(self._config("HLT_PUMP_WITH_HEAT", "Yes")) == "Yes",
                        strike_through_coil=setup["through_coil"], still_probe=setup["still_probe"])
            L.model = dict(brew=brew, herms=L.herms, flow=flow, pid=L.pid, unit=unit, rule=self.RULE,
                           plant=dict(hlt=dataclass_fields(plant.hlt),
                                      guesses={n: _guess_fields(r) for n, r in plant.guesses.items()}))
            # What must be exactly the same for an answer to hold: all but the HLT's water, the room and the grain.
            exact = dict(brew={k: v for k, v in brew.items() if k not in ("hlt_total_gal", "garage_f", "grain_given_f")},
                         herms=L.herms, flow=flow, plant=L.model["plant"], unit=unit, rule=self.RULE,
                         pid=L.pid.get("module"))
            L.key = _digest(exact)
            L.numbers = dict(rest=rest, strike_vol=strike_vol, vol=round(vol, 2), vol_from=vol_from, room=room,
                             grain=grain, grain_from=L.inputs["grain_from"], probe=setup["probe"])
            try:
                box = model.ranges(model.Brew(**brew), plant)
                L.guesses = self._guesses_shown(box, unit, L.vol_unit)
                L.measured = self._measured_shown(box, unit, self._plant_cache[2] if self._plant_cache else {})
            except ValueError:
                L.guesses = None
        return L

    def _config(self, key, default=None):
        try:
            return self.cbpi.config.get(key, default)
        except Exception:  # noqa: BLE001
            return default

    @staticmethod
    def _guesses_shown(box, unit, vol_unit):
        shown = []
        for name in model.SCREEN_ORDER:
            r = box.get(name)
            if r is None or r.fixed:
                continue
            low, high, mid, shown_unit = r.low, r.high, r.central, r.unit
            if name == "transfer_f":
                shown_unit = unit
                if unit == "C":
                    low, high, mid = low / 1.8, high / 1.8, mid / 1.8
            entry = dict(name=name, low=round(low, 3), high=round(high, 3), mid=round(mid, 3), unit=shown_unit,
                         provenance=r.provenance)
            if name == "hlt_loss":
                entry["at"] = round(model.HLT_LOSS_GAL if vol_unit == "gal" else model.HLT_LOSS_GAL * model.L_PER_GAL,
                                    2)
            shown.append(entry)
        return shown

    @staticmethod
    def _measured_shown(box, unit, data):
        """The numbers the rig has measured, in SCREEN_ORDER: {"name", "value", "unit", "date", "method", "brews"}.
        value and unit as _guesses_shown gives a guess's; date and method as the plant file's `measured` says; brews,
        how many brews its list names, or None for a number measured some other way."""
        stated = data.get("guesses") if isinstance(data, dict) and isinstance(data.get("guesses"), dict) else {}
        shown = []
        for name in model.SCREEN_ORDER:
            r = box.get(name)
            if r is None or r.provenance != model.MEASURED:
                continue
            value, shown_unit = r.central, r.unit
            if name == "transfer_f":
                shown_unit = unit
                if unit == "C":
                    value = value / 1.8
            entry = stated.get(name) if isinstance(stated.get(name), dict) else {}
            measured = entry.get("measured") if isinstance(entry.get("measured"), dict) else {}
            brews = measured.get("brews")
            shown.append(dict(name=name, value=round(value, 3), unit=shown_unit,
                              date=measured.get("date") if isinstance(measured.get("date"), str) else None,
                              method=measured.get("method") if isinstance(measured.get("method"), str) else None,
                              brews=len(brews) if isinstance(brews, list) else None))
        return shown

    # -- deciding when to work USE out ---------------------------------------------------------------------------

    def _differs(self, a, look):
        """What differs between an answer's numbers `a` and the numbers now, beyond what the answer allows: a list in
        WHY_ORDER, empty when the answer holds."""
        n = look.numbers
        moved = []
        if abs((a.get("vol") or 0) - (n.get("vol") or 0)) >= self.SAME - 1e-9:
            moved.append("vol")
        if (look.inputs["grain_from"] == "you" or a.get("grain_from") == "you") \
                and abs((a.get("grain") or 0) - (n.get("grain") or 0)) >= self.SAME - 1e-9:
            moved.append("grain")
        if abs((a.get("room") or 0) - (n.get("room") or 0)) > self.ROOM_SAME[look.unit] + 1e-9:
            moved.append("room")
        if a.get("key") != look.key:
            moved.append("rest" if a.get("rest") != n.get("rest") else "rig")
        return moved

    def update(self):
        """Look at the numbers, decide whether to set the worker on them, and tell the screens what changed. Returns
        the look."""
        look = self._look()
        if self.day.get("steps") != look.ids:
            self._new_day(look.ids)
        if look.off == "malt_in":
            try:
                self._landed(look)
            except Exception as e:  # noqa: BLE001 - Figures' record never stops the strike water box
                if str(e) != self._landing_said:
                    self._landing_said = str(e)
                    logger.warning("Strike water: could not keep where the strike water landed: %s", e)
        elif look.off is None and look.inputs["planned"] is not None:
            # By hand the strike water in force is the HLT's target, which PID_HERMS has taken over by the time the
            # malt is in: the last one seen before then stands for it.
            self._planned_seen = (list(look.ids), look.inputs["planned"])
            if look.by == "hand" and look.phase != "moved":
                # Kept with the brew day too, for the strike in use and MashIn's pre-heat after the move.
                hand = {"value": look.inputs["planned"], "unit": look.unit}
                if self.day.get("hand") != hand:
                    self.day["hand"] = hand
                    self._save_day()
        if look.off is not None or look.miss is not None:
            self._stop_job()
        else:
            moved = self._differs(self.answer["numbers"], look) if self.answer is not None else ["recipe"]
            job = self.job
            if not moved:
                if job is not None and not job["quiet"]:
                    self._stop_job()
                    job = None
                if job is None and self.answer.get("levers_status") == "overtaken":
                    self._start_job(look, None, quiet=True)
                self._ask_missing(look)
            elif job is not None and not job["quiet"] and not self._differs(job["numbers"], look):
                pass
            elif self.failed is not None and not self._differs(self.failed["numbers"], look):
                pass
            else:
                self._start_job(look, moved[0])
        self._push(look)
        try:
            self._fit_check()
        except Exception as e:  # noqa: BLE001 - Figures' fit never stops the strike water box
            if str(e) != self._fit_said:
                self._fit_said = str(e)
                logger.warning("Strike water: could not look at the landings for Figures: %s", e)
        return look

    def _new_day(self, ids):
        self._stop_job()
        self.day = {"steps": list(ids), "vol": None, "grain": None, "room": None, "was": None, "used": None,
                    "landed": None, "checked": None, "after": None, "hand": None}
        self.answer = None
        self.failed = None
        self._save_day()

    def _stop_job(self):
        if self.job is not None:
            self.client.send({"kind": "cancel"})
            if self.answer is not None and self.answer.get("levers_status") == "working":
                self.answer["levers_status"] = "overtaken"
            self.job = None

    def _start_job(self, look, why, quiet=False):
        """Sets the worker on the numbers now, or, quiet, on the answer's own numbers again for its levers."""
        self._ids += 1
        if self.job is not None and self.answer is not None and self.answer.get("levers_status") == "working":
            self.answer["levers_status"] = "overtaken"
        strikes = self._strikes(look)
        job = dict(look.model, strikes=strikes, levers=True)
        numbers = dict(look.numbers, key=look.key)
        plan_id = _digest(dict(key=look.key, vol=numbers["vol"], room=numbers["room"],
                               grain=numbers["grain"] if numbers["grain_from"] == "you" else None))[:8]
        if quiet:
            numbers, plan_id = self.answer["numbers"], self.answer["plan"]
            job = dict(self.answer["_job"], strikes=strikes, levers=True)
            self.answer["levers_status"] = "working"
        self.job = dict(id=self._ids, why=why, since=clock.now(), started=clock.monotonic(), numbers=numbers,
                        plan=plan_id, job=job, quiet=quiet, tries=0, unit=look.unit)
        if not quiet:
            self.failed = None
        self.client.send({"kind": "plan", "id": self._ids, "job": job})

    def _strikes(self, look):
        """The strikes the screen shows besides USE, each once, in F: the one planned, BACK TO's, the rest,
        BeerSmith's, the strike in use where it isn't the one planned (set after the move), and what the strike water
        is heated to under the cut (the forecast Figures keeps as the malt goes in)."""
        to_f = (lambda t: t) if look.unit == "F" else model.f_of
        rest = look.inputs["rest"]
        wanted = []
        in_use = (look.strike or {}).get("value")
        for role, temp in (("planned", look.inputs["planned"]), ("back", self._back_to(look)), ("rest", rest),
                           ("beersmith", (look.recipe.get("beersmith") or {}).get("strike") if look.recipe else None),
                           ("strike", in_use if in_use != look.inputs["planned"] else None),
                           ("heat_to", None if look.cut is None else look.cut["heat_to"])):
            if temp is None:
                continue
            same = next((w for w in wanted if abs(w["shown"] - round(temp, 1)) < 1e-6), None)
            if same is None:
                wanted.append({"shown": round(temp, 1), "strike_f": to_f(round(temp, 1)), "for": [role]})
            else:
                same["for"].append(role)
        return [{"strike_f": w["strike_f"], "for": w["for"]} for w in wanted]

    def _back_to(self, look):
        was = self.day.get("was") if self.day.get("steps") == look.ids else None
        if was is not None:
            return round(self._to_unit(_number(was.get("value")), was.get("unit"), look.unit, "temp"), 1)
        return look.inputs["rest"]

    def _ask_missing(self, look):
        """A forecast without a search for each strike the screen shows that the answer hasn't got. One that failed
        isn't asked for again for the same answer."""
        answer = self.answer
        if answer is None or answer.get("far"):
            return
        asked = {(entry[1], entry[2]) for entry in self._asked.values() if entry[0] == "state"}
        for s in self._strikes(look):
            key = self._key(look.unit, s["strike_f"])
            if key in answer["forecasts"] or (answer["plan"], key) in asked or (answer["plan"], key) in self._unforecast:
                continue
            self._ids += 1
            self._asked[self._ids] = ("state", answer["plan"], key)
            self.client.send({"kind": "forecast", "id": self._ids, "job": answer["_job"], "cases": answer["_cases"],
                              "strike_f": s["strike_f"], "for": s["for"]})

    @staticmethod
    def _key(unit, strike_f):
        return "%.1f" % (strike_f if unit == "F" else model.c_of(strike_f))

    # -- what the worker says ------------------------------------------------------------------------------------

    def _heard(self, message):
        try:
            self._take(message)
        except Exception as e:  # noqa: BLE001 - one answer that can't be used must not stop the next
            logger.warning("Strike water: could not use the worker's answer: %s", e)

    def _take(self, message):
        if "exit" in message:
            self._worker_ended(message)
            return
        if "fatal" in message:
            logger.warning("Strike water: the worker failed: %s", message.get("fatal"))
            return
        ident = message.get("id")
        if ident in self._asked:
            self._forecast_heard(ident, message)
            return
        job = self.job
        if job is None or ident != job["id"]:
            return
        part = message.get("part")
        if part == "use":
            if "error" in message:
                logger.warning("Strike water: USE could not be worked out: %s", message["error"])
                self.job = None
                if not job["quiet"]:
                    self.failed = dict(at=round(clock.now(), 3), detail=message["error"], numbers=job["numbers"])
                    self.answer = None
                elif self.answer is not None:
                    self.answer["levers_status"] = "failed"
                self._save_day()
                self._push()
                return
            self._answer_from(job, message)
        elif part == "searched" and self.answer is not None and self.answer["plan"] == job["plan"]:
            if "error" in message:
                logger.warning("Strike water: the forecasts' own searches failed: %s", message["error"])
            else:
                for fc in message.get("forecasts") or []:
                    shown = self._forecast_shown(job["unit"], fc)
                    self.answer["forecasts"][self._key(job["unit"], fc["strike_f"])] = shown
                self._fill_rest_peak()
            self._save_day()
            self._push()
        elif part == "levers" and self.answer is not None and self.answer["plan"] == job["plan"]:
            if "error" in message:
                logger.warning("Strike water: the levers could not be worked out: %s", message["error"])
                self.answer["levers_status"] = "failed"
            else:
                self.answer["levers"] = self._levers_shown(job["unit"], message)
                self.answer["levers_status"] = "ready"
            self._save_day()
            self._push()
        elif part == "done":
            self.job = None

    def _answer_from(self, job, message):
        unit = job["unit"]
        use_f = message.get("use_f")
        use = None if use_f is None else round(use_f if unit == "F" else model.c_of(use_f), 1)
        rest_f = job["job"]["brew"]["rest_f"]
        too_far = bool(message.get("far")) or model.beyond_limits(rest_f, use_f)
        forecasts = {}
        for fc in message.get("forecasts") or []:
            forecasts[self._key(unit, fc["strike_f"])] = self._forecast_shown(unit, fc)
        took = clock.monotonic() - job["started"]
        level_f = message.get("level_f")
        level = None if level_f is None else round(level_f if unit == "F" else model.c_of(level_f), 1)
        self.answer = dict(plan=job["plan"], at=round(clock.now(), 3), took=round(max(0.0, took), 1),
                           runs=int(message.get("sims") or 0), rule=self.RULE, numbers=job["numbers"], use=use,
                           use_f=use_f, far=too_far, rest_peak=None, forecasts=forecasts, levers=None,
                           levers_status="far" if too_far else "working", unit=unit, level=level, _job=job["job"],
                           _cases=message.get("cases") or {})
        self._fill_rest_peak()
        if job["quiet"]:
            job["why"] = None
        job["quiet"] = True
        if too_far:
            self.job = None
        self._save_day()
        self._push()

    def _fill_rest_peak(self):
        answer = self.answer
        rest = answer["numbers"].get("rest")
        fc = answer["forecasts"].get("%.1f" % rest) if rest is not None else None
        answer["rest_peak"] = None if fc is None else fc["peak"]

    @staticmethod
    def _forecast_shown(unit, fc):
        shown = (lambda f: f) if unit == "F" else model.c_of

        def temp(f, places=2):
            return None if f is None else round(shown(f), places)

        return dict(strike=temp(fc["strike_f"], 1), searched=bool(fc.get("searched")), peak=temp(fc["highest_f"]),
                    reads=temp(fc.get("reads_f")), lo=[temp(x) for x in fc["low_f"]],
                    hi=[temp(x) for x in fc["high_f"]], lands=temp(fc.get("central_f")))

    @staticmethod
    def _levers_shown(unit, message):
        rise = {name: value for name, value in (message.get("rise") or {}).items()}
        order = {name: i for i, name in enumerate(model.SCREEN_ORDER)}
        top = sorted((n for n, v in rise.items() if v is not None and v >= 0.1 - 1e-9),
                     key=lambda n: (-rise[n], order.get(n, 99)))[:3]
        mid_f = message.get("mid_f")
        mid = None if mid_f is None else round(mid_f if unit == "F" else model.c_of(mid_f), 1)
        return dict(rise=rise, top=top, mid=mid)

    def _forecast_heard(self, ident, message):
        kind, *rest = self._asked.pop(ident)
        if kind == "ask":
            future = rest[0]
            if not future.done():
                if "forecast" in message:
                    future.set_result(message["forecast"])
                else:
                    future.set_exception(RuntimeError(message.get("error") or "no forecast"))
            return
        plan, key = rest
        if "forecast" not in message:
            logger.warning("Strike water: no forecast for %s: %s", key, message.get("error"))
            self._unforecast.add((plan, key))
            return
        if self.answer is None or self.answer["plan"] != plan:
            return
        self.answer["forecasts"][key] = self._forecast_shown(self.answer["unit"], message["forecast"])
        self._fill_rest_peak()
        self._save_day()
        self._push()

    def _worker_ended(self, message):
        """The worker process ended. The plan in hand is sent again once; a second end is a failure."""
        logger.warning("Strike water: the worker process ended (%s)", message.get("exit"))
        for ident, entry in list(self._asked.items()):
            self._asked.pop(ident, None)
            if entry[0] == "ask" and not entry[1].done():
                entry[1].set_exception(RuntimeError("the worker process ended"))
        job = self.job
        if job is None:
            return
        if job["tries"] < 1:
            job["tries"] += 1
            self.client.send({"kind": "plan", "id": job["id"], "job": job["job"]})
            return
        self.job = None
        if self.answer is None or self.answer["plan"] != job["plan"]:
            self.failed = dict(at=round(clock.now(), 3), detail="its process stopped", numbers=job["numbers"])
            self.answer = None
        else:
            self.answer["levers_status"] = "failed" if self.answer.get("levers_status") == "working" \
                else self.answer.get("levers_status")
        self._save_day()
        self._push()

    # -- the state -----------------------------------------------------------------------------------------------

    def _miss(self, look):
        if look.miss is not None:
            return look.miss
        answer = self.answer
        if answer is not None and answer.get("far"):
            return "far"
        return None

    def strike_in_use(self):
        """The strike in use and where it came from: {"value", "from"}, as the state's strike has them."""
        look = self._look()
        return {"value": look.strike["value"], "from": look.strike["from"]}

    def preheat_for(self, step_id):
        """For MashInStep: what the dough-in MashIn `step_id` heats the moved strike water to before it asks for the
        malt - dough_in_temperature for the strike in use, within MashInStep's limits - or None where it heats to its
        own Temp (or its Grain_Sensor strike) as before: another MashIn than the recipe's dough-in on the mash tun,
        figures that give none, or the strike water helper off. Never raises."""
        try:
            look = self._look()
        except Exception as e:  # noqa: BLE001 - MashIn heats as before
            logger.warning("Strike water: no pre-heat for MashIn: %s", e)
            return None
        if look.off is not None or look.mi is None or look.mi.id != step_id:
            return None
        return look.strike["mashin"]

    def get_state(self, look=None):
        look = look or self._look()
        unit = look.unit
        working = None
        if self.job is not None and not self.job["quiet"]:
            working = dict(since=round(self.job["since"], 3), why=self.job["why"])
        was = None
        if self.day.get("steps") == look.ids and self.day.get("was"):
            was = round(self._to_unit(_number(self.day["was"].get("value")), self.day["was"].get("unit"), unit,
                                      "temp"), 1)
        miss = self._miss(look)
        state = dict(
            version=self.VERSION, unit=unit, vol_unit=look.vol_unit, mass_unit=look.mass_unit,
            ceiling=self.ceiling(unit),
            now=round(clock.now(), 3), scale=clock.scale(), recipe=look.recipe,
            applies=look.off is None, off=look.off, phase=look.phase, by=look.by,
            step_ids=dict(brewstart=getattr(look.bs, "id", None), strike=getattr(look.si, "id", None),
                          mash_in=getattr(look.mi, "id", None)),
            inputs=look.inputs, rig=look.rig, sample_time=look.sample_time,
            guesses=look.guesses if miss in (None, "far") else None,
            measured=look.measured if miss in (None, "far") else None,
            vessels=look.vessels,
            miss=miss, misses=list(look.misses) or ([miss] if miss else []), warnings=list(look.warnings),
            was=was, working=working,
            failed=None if self.failed is None else dict(at=self.failed["at"], detail=self.failed["detail"]),
            answer=self._answer_shown(look, was), strike=dict(look.strike), check=self._check_shown(look),
            grain_check=self._grain_check_shown(look), cut=None if look.cut is None else dict(look.cut))
        return state

    def strike_step_for(self, step_id):
        """The id of the separate strike water step on the HLT (BrewStart or MashIn on the HLT) that heats the
        strike water before `step_id` (the dough-in MashIn on the mash tun), or None when `step_id` is itself the
        strike step or no separate strike water step exists. Never raises."""
        try:
            look = self._look()
        except Exception as e:  # noqa: BLE001
            logger.warning("Strike water: could not check strike step: %s", e)
            return None
        if look.mi is None or look.mi.id != step_id or look.si is None or look.si.id == step_id:
            return None
        return look.si.id

    def cut(self):
        """The state's cut for the recipe loaded now (_cut_found): how far under the strike in use the strike water
        is heated, and to what, or None. Never raises: for the strike water step (BrewStart, a MashIn on the HLT), which
        heats to its heat_to where its step is the cut's, and the simulator."""
        try:
            return self._look().cut
        except Exception as e:  # noqa: BLE001 - the strike water is heated to the strike
            logger.warning("Strike water: no cut: %s", e)
            return None

    def _grain_allows(self, look):
        """(the GrainSum, the strike in use, the grain temperature it allows for) for the check on the grain and ADJUST,
        or None without a strike in use or the figures BeerSmith's sum needs. BeerSmith's own strike, for BeerSmith's own
        figures, allows for BeerSmith's own grain temperature; any other strike (the brewer's, an adjusted one, BeerSmith's
        for figures since changed, the rest) for the one the sum gives back for it."""
        g, value = look.grain_sum, (look.strike or {}).get("value")
        if g is None or value is None:
            return None
        shown = look.strike
        if shown["from"] == "beersmith" and not shown["stale"] and g.recipe_grain is not None:
            return g, value, g.recipe_grain
        return g, value, g.grain_for(value)

    def _adjusted(self, look, grain):
        """The strike for the grain at `grain` (in the brewery's unit): the strike in use plus BeerSmith's sum's change
        for the grain, within the range the strike takes (dough_in_limits), to 0.1. None without the figures."""
        found = self._grain_allows(look)
        if found is None:
            return None
        g, value, allows = found
        to = value + g.per * (allows - grain)
        span = look.strike.get("range")
        if span:
            to = min(span[1], max(span[0], to))
        return round(to, 1)

    def _grain_check_shown(self, look):
        """The check on the strike in use for the grain as it is today (the state's grain_check), from BeerSmith's
        own strike sum (cbpi.api.strike.grain_sum), never the forecast; None with no recipe's steps. {"by": "grain",
        "misses": what it lacks, in GRAIN_MISSES' order (empty when it can check), "grain": the boil kettle's probe
        less its offset, where a room can have it, "recipe_grain": BeerSmith's own grain temperature (the recipe's
        GRAIN_TEMP) or None, "allows": the grain temperature the strike in use allows for, "way": "under" or "over",
        the way the grain puts the mash off the rest, "against": "recipe" where the grain is said against BeerSmith's
        own (the strike is BeerSmith's, and the grain is past BeerSmith's own the way the mash would miss), else
        "strike", "landing" and "miss": where BeerSmith's balance lands the mash with this grain and how far off the
        rest (+ over, - under), "note": whether that is more than `within` off the way it misses, "within": {"under":
        CHECK_WITHIN, "over": GRAIN_OVER_WITHIN}, "adjust": the strike for this grain (ADJUST STRIKE TO), only with the
        note and before the water moves, "adjusted_for": the grain ADJUST
        was pressed for while its strike is in use (the strike's from "adjusted"), else None, "heated_landing": where
        the mash lands for the strike water as heated (the cut's heat_to) with this grain, before the HLT's leftover
        heat brings it up to the rest, to 0.01 as a screen rounds it again to the whole degree, None without a cut}. Where it lacks
        anything, the figures it would work out are None and note false. It never blocks anything: START, NEXT and
        every command take no notice of it."""
        if not look.ids:
            return None
        g = look.grain_sum
        misses = list(look.grain_misses)
        if not misses and g is None:
            misses = ["mash_water"]
        rg = None if g is None or g.recipe_grain is None else round(g.recipe_grain, 1)
        grain = None if "probe" in misses or "room" in misses else look.inputs["grain"]
        adjusted_for = None
        checked = self.day.get("checked") if self.day.get("steps") == look.ids else None
        if look.strike["from"] == "adjusted" and isinstance(checked, dict):
            adjusted_for = round(self._to_unit(_number(checked["grain"]), checked.get("unit"), look.unit, "temp"), 1)
        within = dict(under=self.CHECK_WITHIN[look.unit], over=self.GRAIN_OVER_WITHIN[look.unit])
        shown = dict(by="grain", misses=misses, grain=grain, recipe_grain=rg, allows=None, way=None, against=None,
                     landing=None, miss=None, note=False, within=within, adjust=None, adjusted_for=adjusted_for,
                     heated_landing=None)
        found = self._grain_allows(look)
        if misses or found is None:
            return shown
        g, value, allows = found
        rest = look.inputs["rest"]
        miss = g.lands_per * (grain - allows)
        # The HERMS heats and never cools: a mash landing over the rest is said far sooner than one landing under.
        note = miss > within["over"] + 1e-9 if miss > 0 else -miss > within["under"] + 1e-9
        # The way the mash would miss, none where it lands on the rest to the 0.1 the figures are given to.
        way = None if abs(miss) < 0.05 else "under" if miss < 0 else "over"
        against = "recipe" if look.strike["from"] == "beersmith" and rg is not None and (
            way is None or (grain < rg if way == "under" else grain > rg)) else "strike"
        to = self._adjusted(look, grain)
        adjust = to if note and look.phase != "moved" and to is not None and abs(to - value) >= 0.05 else None
        shown.update(allows=round(allows, 1), way=way, against=against, landing=round(rest + miss, 1),
                     miss=round(miss, 1), note=note, adjust=adjust)
        # Heated d under the strike, the water allows for grain d / per warmer, so the mash lands lands_per x d / per
        # lower: where it lands before the HLT's leftover heat brings it up.
        heat_to = None if look.cut is None else _number(look.cut.get("heat_to"))
        if heat_to is not None:
            shown["heated_landing"] = round(rest + miss - g.lands_per * (value - heat_to) / g.per, 2)
        return shown

    def _check_shown(self, look):
        """CraftBeerPi's forecast as a check on the strike in use: {"landing": where the mash lands in the central
        case, to 0.1, or None while that forecast comes, "note": whether that is more than `within` off the rest,
        "within", "use": the strike that lands it on the rest (the answer's level), only with the note and before
        the water moves}; None without an answer in the brewery's unit or a strike in use. It never blocks
        anything: START, NEXT and every command take no notice of it."""
        answer = self.answer
        value = (look.strike or {}).get("value")
        if answer is None or answer.get("unit") != look.unit or value is None:
            return None
        within = self.CHECK_WITHIN[look.unit]
        fc = answer["forecasts"].get("%.1f" % value)
        landing = None if fc is None or fc.get("lands") is None else round(fc["lands"], 1)
        rest = look.inputs["rest"]
        note = landing is not None and rest is not None and abs(landing - rest) > within + 1e-9
        level = answer.get("level")
        use = level if note and look.phase != "moved" and level is not None and abs(level - value) >= 0.05 else None
        return dict(landing=landing, note=note, within=within, use=use)

    def _answer_shown(self, look, was):
        answer = self.answer
        if answer is None or answer.get("unit") != look.unit:
            return None
        rest, planned = look.inputs["rest"], look.inputs["planned"]
        back = was if was is not None else rest
        bs = (look.recipe or {}).get("beersmith") or {}
        in_use = (look.strike or {}).get("value")
        roles = (("planned", planned), ("use", answer["use"]), ("back", back), ("rest", rest),
                 ("beersmith", bs.get("strike")), ("strike", in_use if in_use != planned else None),
                 ("heat_to", None if look.cut is None else look.cut["heat_to"]))
        forecasts = []
        for key in sorted(answer["forecasts"], key=float):
            fc = answer["forecasts"][key]
            given = [role for role, temp in roles if temp is not None and "%.1f" % temp == key]
            if given:
                forecasts.append(dict(fc, **{"for": given}))
        shown = {k: answer[k] for k in ("plan", "at", "took", "runs", "rule", "use", "rest_peak", "levers",
                                        "levers_status")}
        shown["numbers"] = {k: v for k, v in answer["numbers"].items() if k != "key"}
        shown["forecasts"] = forecasts
        return shown

    def _push(self, look=None):
        try:
            state = self.get_state(look)
        except Exception as e:  # noqa: BLE001
            logger.debug("Strike water: no state to send: %s", e)
            return
        same = dict(state, now=None)
        text = json.dumps(same, sort_keys=True, default=str)
        if text == self._pushed:
            return
        self._pushed = text
        ws = getattr(self.cbpi, "ws", None)
        if ws is None:
            return
        try:
            ws.send(dict(topic=self.TOPIC, data=state))
        except Exception as e:  # noqa: BLE001 - a screen that misses this hears the next one
            logger.debug("Strike water: could not tell the screens: %s", e)

    # -- the commands --------------------------------------------------------------------------------------------

    def _same_recipe(self, look, steps):
        if steps != look.ids:
            logger.warning("Strike water: nothing changed - the screen showed a recipe that isn't the one loaded now")
            raise StrikeRefused(409, "recipe_changed", name=look.name, steps=list(look.ids))

    def _plan_said(self, working):
        answer = self.answer
        return dict(working=working, plan=answer["plan"] if answer else None, use=answer["use"] if answer else None,
                    numbers={k: v for k, v in answer["numbers"].items() if k != "key"} if answer else None)

    async def strike(self, body):
        """The strike in use (POST /step2/strike): ADJUST STRIKE TO, USE or BACK TO, or the brewer's own strike (set)
        and BeerSmith's again (beersmith). Returns {"applied", "strike"}; raises StrikeRefused.

        adjust sets the strike for the grain at `grain` (the screen's figure, the boil kettle's probe less its offset):
        the strike in use moved by BeerSmith's sum for the grain (_adjusted, grain_check's adjust), refused as
        adjust_changed where `temp` isn't that figure any more, as the mash water, the grain weight or the strike moved
        since. It writes as USE does, and the strike is tagged "adjusted" while it holds, the grain kept with it
        (grain_check's adjusted_for).
        USE takes the old box's USE (any figure from the rest to it) or the check's (check.use, the strike
        that lands the mash on the rest in the forecast's central case), and is tagged "check" too.
        set and beersmith write as USE does before the water moves; once it has moved they are kept for the brew day,
        and only the dough-in MashIn's pre-heat moves (set_preheat). From the ask for the malt on they are refused, 409
        asked; adjust, USE and BACK TO from the move on, 409 moved."""
        if not isinstance(body, dict):
            raise StrikeRefused(400, "bad_body", detail="Send a JSON object: {\"do\", \"temp\", \"steps\"}.")
        do, temp, steps = body.get("do"), _number(body.get("temp")), body.get("steps")
        grain = _number(body.get("grain"))
        if do not in ("adjust", "use", "back", "set", "beersmith") or (temp is None and do != "beersmith") \
                or not _id_list(steps) or (do == "use" and not isinstance(body.get("plan"), str)) \
                or (do == "adjust" and grain is None):
            raise StrikeRefused(400, "bad_body", detail="do must be adjust, use, back, set or beersmith, temp a number "
                                                        "(but for beersmith), steps the recipe's step ids, for "
                                                        "adjust grain the grain's temperature, and for USE plan its "
                                                        "plan id.")
        look = self.update()
        if do in ("set", "beersmith"):
            return await self._set_strike(look, do, temp, steps)
        ceiling = self.ceiling(look.unit)
        if round(temp, 1) > ceiling + 1e-9:
            # MashInStep's own ceiling, whatever a plan says: no strike water is heated past it from here.
            raise StrikeRefused(400, "too_hot", max=ceiling)
        self._same_recipe(look, steps)
        if look.off is not None:
            raise StrikeRefused(409, "off", why=look.off, strike=self.get_state(look))
        if look.phase == "moved":
            raise StrikeRefused(409, "moved", strike=self.get_state(look))
        if do == "adjust":
            low, high = self.ROOM_RANGE[look.unit]
            if not low <= grain <= high:
                raise StrikeRefused(400, "bad_body", detail="grain must be a temperature a room can have, %g to %g."
                                                            % (low, high))
            grain = round(grain, 1)
            to = self._adjusted(look, grain)
            if to is None:
                raise StrikeRefused(409, "missing", miss=self._miss(look) or "recipe", strike=self.get_state(look))
            if abs(round(temp, 1) - to) > 0.05:
                # The figures BeerSmith's sum works from moved since the card showed its strike for this grain.
                raise StrikeRefused(409, "adjust_changed", to=to, strike=self.get_state(look))
            applied = await self._apply_strike(look, do, to, grain=grain)
            return dict(applied=applied, strike=self.get_state(self.update()))
        if do == "use":
            miss = self._miss(look)
            if miss is not None:
                raise StrikeRefused(409, "missing", miss=miss, strike=self.get_state(look))
            working = self.job is not None and not self.job["quiet"]
            if working or self.answer is None:
                raise StrikeRefused(409, "plan_changed", strike=self.get_state(look), **self._plan_said(True))
            use, rest, level = self.answer["use"], look.inputs["rest"], self.answer.get("level")
            the_check = level is not None and abs(temp - level) <= 0.05
            if not the_check and (use is None or temp > use + 0.05 or temp < rest - 0.05):
                raise StrikeRefused(409, "plan_changed", strike=self.get_state(look), **self._plan_said(False))
        else:
            target = self._back_to(look)
            if target is None or abs(temp - target) > 0.05:
                raise StrikeRefused(409, "back_changed", to=target, strike=self.get_state(look))
        applied = await self._apply_strike(look, do, round(temp, 1))
        return dict(applied=applied, strike=self.get_state(self.update()))

    async def _set_strike(self, look, do, temp, steps):
        """set and beersmith (strike): the brewer's own strike, or BeerSmith's again, from the rest to MashInStep's
        limits over it."""
        self._same_recipe(look, steps)
        shown = look.strike
        if shown["asked"] or look.off == "malt_in":
            raise StrikeRefused(409, "asked", strike=self.get_state(look))
        if look.off is not None:
            raise StrikeRefused(409, "off", why=look.off, strike=self.get_state(look))
        if do == "beersmith":
            to = shown["beersmith"]
            if to is None:
                raise StrikeRefused(409, "no_beersmith", strike=self.get_state(look))
        else:
            to = round(temp, 1)
        low, high = shown["range"] if shown["range"] else (None, self.ceiling(look.unit))
        if (low is not None and to < low - 1e-9) or to > high + 1e-9:
            raise StrikeRefused(400, "out_of_range", low=low, high=high)
        if look.phase == "moved":
            applied = await self._strike_after_move(look, do, to)
        else:
            applied = await self._apply_strike(look, do, to)
        after = self.update()
        applied["mashin"] = after.strike["mashin"]
        return dict(applied=applied, strike=self.get_state(after))

    async def _strike_after_move(self, look, do, to):
        """set or beersmith once the strike water has moved: kept for the brew day, and the dough-in MashIn's
        pre-heat moved to the one for it while it heats. Nothing else changes: no step's figure, no HLT target."""
        unit, before = look.unit, look.strike["value"]
        self.day["after"] = {"value": to, "unit": unit}
        self.day["checked"] = None
        self._save_day()
        now = self._look()
        mashin = now.strike["mashin"]
        changed = []
        mi = look.mi
        setter = getattr(getattr(mi, "instance", None), "set_preheat", None)
        if mi is not None and mi.status == StepState.ACTIVE and callable(setter):
            if await setter(mashin):
                changed.append("mashin")
        u = "°" + unit
        said = ("Strike back to BeerSmith's %.1f %s" % (to, u) if do == "beersmith"
                else "Strike set to %.1f %s%s" % (to, u, "" if before is None else ", was %.1f %s" % (before, u)))
        logger.info("%s · MashIn heats to %s", said, "the rest" if mashin is None else "%.1f %s" % (mashin, u))
        return dict(do=do, to=to, **{"from": before}, by=look.by, changed=changed)

    async def malt_now(self, body):
        """ADD THE MALT NOW (POST /step2/strike/malt): a pre-heat stuck short ends where the water is
        (MashInStep.set_preheat(None)). The dough-in MashIn's target goes to the rest; the water is over it, so on its
        next reading MashIn stops the pump for the malt and asks for it, as it would have at its figure. Refused once
        the malt has been asked for (409 asked), and while the dough-in MashIn isn't running a pre-heat (409
        not_preheating). LOG: "MashIn: pre-heat ended at 132.1 °F, 0.4 °F short"."""
        if not isinstance(body, dict) or not _id_list(body.get("steps")):
            raise StrikeRefused(400, "bad_body", detail="Send {\"steps\": [...]}.")
        look = self.update()
        self._same_recipe(look, body["steps"])
        if look.strike["asked"] or look.off == "malt_in":
            raise StrikeRefused(409, "asked", strike=self.get_state(look))
        mi = look.mi
        instance = getattr(mi, "instance", None) if mi is not None else None
        setter = getattr(instance, "set_preheat", None)
        if mi is None or mi.status != StepState.ACTIVE or not callable(setter) \
                or not getattr(instance, "_preheating", False):
            raise StrikeRefused(409, "not_preheating", strike=self.get_state(look))
        target = _number(getattr(instance, "strike_temp", None))
        reading = self._reading(look.mt)
        if not await setter(None):
            raise StrikeRefused(409, "not_preheating", strike=self.get_state(self.update()))
        u = "°" + look.unit
        short = None if target is None or reading is None else round(max(0.0, target - reading), 1)
        if reading is None:
            logger.info("%s: pre-heat ended", mi.name)
        else:
            logger.info("%s: pre-heat ended at %.1f %s%s", mi.name, reading, u,
                        "" if short is None else ", %.1f %s short" % (short, u))
        return dict(applied=dict(do="malt", at=reading, preheat=target, short=short),
                    strike=self.get_state(self.update()))

    def _reading(self, kettle):
        """`kettle`'s probe as its steps read it, to 0.1, or None."""
        sensor_id = getattr(kettle, "sensor", None) or None
        sensors = getattr(self.cbpi, "sensor", None)
        if sensor_id is None or sensors is None:
            return None
        try:
            state = sensors.get_sensor_value(sensor_id)
        except Exception:  # noqa: BLE001
            return None
        value = _number((state or {}).get("value")) if isinstance(state, dict) else None
        return None if value is None else round(value, 1)

    def _forget_wait(self, si):
        """A strike water step stopped, or failed, after it asked for the water to be moved keeps that wait with it,
        and Start asks again at once, at whatever the HLT holds. For a new temperature the wait is forgotten, so Start
        heats to it first and asks once the HLT reads it, as change_target does on a running step. A question still
        kept for the step is taken down. True when there was a wait to forget."""
        instance = getattr(si, "instance", None)
        key = getattr(instance, "WAITING_FOR_MALT_PROP", "_waiting_for_malt")
        props = [p for p in (si.props, getattr(instance, "props", None)) if p is not None]
        if not any(p.get(key) for p in props):
            return False
        for p in props:
            p[key] = False
        if instance is not None:
            instance._waiting_for_malt = False
        withdraw = getattr(getattr(self.cbpi, "step", None), "withdraw_step_prompt", None)
        if callable(withdraw):
            withdraw(si.id, "malt")
        return True

    async def _apply_strike(self, look, do, to, grain=None):
        unit, si, bs = look.unit, look.si, look.bs
        before = look.inputs["planned"]
        changed = []
        wrote = []
        if si is not None:
            prop = self._strike_prop(si, bs)
            si.props[prop] = to
            wrote.append((si.id, prop))
            changed.append("step")
            instance = getattr(si, "instance", None)
            change = getattr(instance, "change_target", None)
            if si.status == StepState.ACTIVE and callable(change):
                if await change(to):
                    changed.append("question")
                # A BrewStart moves the HLT's target only once it heats it: waiting, it plans from the new temperature.
                if si is not bs or getattr(instance, "heating", False):
                    changed.append("hlt")
            elif si is bs:
                forget = getattr(instance, "forget_wait", None)
                if callable(forget) and forget():
                    changed.append("question")
            elif self._forget_wait(si):
                changed.append("question")
            if bs is not None and bs.status != StepState.DONE:
                if bs is not si:
                    bs.props["Ready_Temp"] = to
                    wrote.append((bs.id, "Ready_Temp"))
                changed.append("brewstart")
            await self.cbpi.step.save()
        else:
            await self.cbpi.kettle.set_target_temp(look.hlt.id, to)
            changed.append("hlt")
        if do in ("use", "adjust"):
            if self.day.get("was") is None:
                self.day["was"] = None if before is None else {"value": before, "unit": unit}
            # Where this USE wrote its figure, and the figure, so the Recipe Book can tell it from one typed over it
            # (recipe_temps). A figure an earlier USE wrote where this one didn't stays recorded.
            kept = [u for u in self.day.get("used") or [] if (u["step"], u["prop"]) not in wrote]
            self.day["used"] = kept + [dict(step=sid, prop=prop, value=to, unit=unit) for sid, prop in wrote] or None
            self.day["checked"] = {"value": to, "unit": unit}
            if do == "adjust":
                self.day["checked"]["grain"] = grain
        elif do == "back":
            self.day["was"] = None
            self.day["used"] = None
            self.day["checked"] = None
        else:
            # The brewer's own, or BeerSmith's: BACK TO and the Recipe Book's record of USE stay as they were.
            self.day["checked"] = None
        self._save_day()
        u = "°" + unit
        if do == "adjust":
            said = "Strike adjusted to %.1f %s for %.1f %s grain%s" % (
                to, u, grain, u, "" if before is None else ", was %.1f %s" % (before, u))
        elif do in ("set", "beersmith"):
            said = ("Strike back to BeerSmith's %.1f %s" % (to, u) if do == "beersmith"
                    else "Strike set to %.1f %s%s" % (to, u, "" if before is None else ", was %.1f %s" % (before, u)))
        elif si is not None:
            said = ("Strike water set to %.1f %s, was %.1f %s" % (to, u, before, u) if do == "use" and before is not None
                    else "Strike water set to %.1f %s" % (to, u) if do == "use"
                    else "Strike water set back to %.1f %s" % (to, u))
        else:
            said = ("Hot liquor tank target %.1f %s for the strike water%s" % (
                to, u, "" if before is None else ", was %.1f %s" % (before, u)) if do == "use"
                else "Hot liquor tank target back to %.1f %s" % (to, u))
        logger.info(said)
        return dict(do=do, to=to, **{"from": before}, by=look.by, changed=changed)

    async def set_water(self, body):
        """The HLT's water (POST /step2/strike/water): BrewStart's Volume, or by hand the brew day's figure. Water less
        than the mash water, or that would leave the HLT less than the least that covers its element and coil once the
        mash water has gone, is kept, with the warning (hlt_low_warning). Never refused for its amount: it is typed,
        and nothing switches on it."""
        if not isinstance(body, dict) or not _id_list(body.get("steps")):
            raise StrikeRefused(400, "bad_body", detail="Send {\"vol\": number, \"steps\": [...]}.")
        vol = _number(body.get("vol"))
        if vol is None or vol <= 0:
            raise StrikeRefused(400, "bad_body", detail="vol must be a number more than 0.")
        look = self.update()
        self._same_recipe(look, body["steps"])
        if not look.ids:
            raise StrikeRefused(409, "off", why="no_recipe", strike=self.get_state(look))
        to = round(vol, 2)
        before = look.inputs["vol"]
        if look.bs is not None:
            look.bs.props["Volume"] = to
            await self.cbpi.step.save()
            by = "brewstart"
        else:
            self.day["vol"] = {"value": to, "unit": look.vol_unit}
            self._save_day()
            by = "brewday"
        campden = self._campden(look.bs, look.unit) if look.bs is not None else None
        logger.info("HLT water set to %.1f %s%s", to, look.vol_unit,
                    "" if before is None else ", was %.1f %s" % (before, look.vol_unit))
        after = self.update()
        return dict(applied=dict(what="water", to=to, **{"from": before}, by=by, campden=campden),
                    warning=self.hlt_low_warning(after), strike=self.get_state(after))

    @staticmethod
    def hlt_low_warning(look):
        """The state's warning for `look` (a _look()) as the commands that set the HLT water or the mash water answer
        it, or None: hlt_under, {"what": "hlt_under", "hlt", "mash", "unit", "says"}, where the HLT water is less than
        the mash water; else hlt_low, {"what": "hlt_low", "left", "least", "least_from", "unit", "says"}, left being
        the water the HLT keeps once the mash water has gone. says is the strike water box's words (hlt_under_words,
        hlt_low_words). A warning, never a refusal: the figures are typed, and nothing switches on them. None while the
        liquid level warnings are off (WATER_LEVEL_WARNINGS No: the look has no warnings)."""
        if "hlt_under" in look.warnings:
            hlt, mash = look.inputs["vol"], (look.recipe or {}).get("strike_vol")
            return dict(what="hlt_under", hlt=hlt, mash=mash, unit=look.vol_unit,
                        says=hlt_under_words(hlt, mash, look.vol_unit))
        if "hlt_low" not in look.warnings:
            return None
        left, least = max(look.inputs["left"], 0.0), look.least["value"]
        return dict(what="hlt_low", left=round(left, 2), least=least, least_from=look.least["from"],
                    unit=look.vol_unit, says=hlt_low_words(left, least, look.vol_unit))

    @classmethod
    def _beersmith_kept(cls, numbers):
        """BeerSmith's own figure for each the recipe editor changed, as mash_numbers keeps it: {grain_kg, infuse_l},
        each a number more than 0, or none."""
        kept = numbers.get(cls.BEERSMITH_KEPT) if isinstance(numbers, dict) else None
        if not isinstance(kept, dict):
            return {}
        out = {}
        for field in cls.TYPED_FIELDS.values():
            value = _number(kept.get(field))
            if value is not None and value > 0:
                out[field] = value
        return out

    def _clear_step_copies(self, profile, keys):
        """Clear the copy of each figure in `keys` that a MashInStep still to come keeps itself (Grain_Kg,
        Mash_Water), so it reads the recipe's: one figure, never a second that disagrees. A step that has begun keeps
        what it began with. -> how many were cleared."""
        cleared = 0
        for s in profile:
            if s.type != "MashInStep" or s.status != StepState.INITIAL:
                continue
            for key in keys:
                prop = self.STEP_COPIES[key]
                if not _blank(_prop(s, prop)):
                    s.props[prop] = ""
                    cleared += 1
        return cleared

    async def set_recipe(self, body):
        """The recipe's figures, the grain weight in the state's mass_unit and the strike water to the mash tun (the
        mash water) in its vol_unit, either or both (POST /step2/strike/recipe): given on Brew Day where BeerSmith's are
        missing, or changed in the recipe editor. Kept with the loaded recipe, in its basic data's mash_numbers
        (grain_kg, infuse_l), taken out of its lacks and named in its typed, so they're never taken for BeerSmith's; USE
        is worked out from them at once. A figure BeerSmith gave is refused (409 beersmith), so its own stays, unless
        the recipe editor sends it with "edit": true: BeerSmith's own is then kept in mash_numbers' beersmith, and
        "back": [the figures' names] puts it back, BeerSmith's again, as does changing it to BeerSmith's own. One given
        or changed can be given again. Each MashInStep still to come that keeps its own copy of a figure given
        (Grain_Kg, Mash_Water) has it cleared, so it reads the recipe's. Mash water that would leave the HLT less than the
        least that covers its element and coil is kept, with the warning (hlt_low_warning)."""
        keys = set(self.TYPED_FIELDS)
        back = body.get("back", []) if isinstance(body, dict) else None
        if not isinstance(body, dict) or not _id_list(body.get("steps")) or not isinstance(back, list) \
                or not all(k in keys for k in back) or not (keys & set(body) or back) or keys & set(body) & set(back):
            raise StrikeRefused(400, "bad_body", detail="Send {\"grain\": number, \"strike_vol\": number, "
                                                        "\"steps\": [...]}, with either or both figures; \"edit\": "
                                                        "true to change BeerSmith's; \"back\": [\"grain\", "
                                                        "\"strike_vol\"] for BeerSmith's own.")
        edit = body.get("edit") is True
        back = list(dict.fromkeys(back))
        given = {}
        for key in self.TYPED_FIELDS:
            if key in body:
                value = _number(body.get(key))
                if value is None or value <= 0:
                    raise StrikeRefused(400, "bad_body", detail="%s must be a number more than 0." % key)
                given[key] = value
        look = self.update()
        self._same_recipe(look, body["steps"])
        if not look.ids:
            raise StrikeRefused(409, "off", why="no_recipe", strike=self.get_state(look))
        units = {"grain": look.mass_unit, "strike_vol": look.vol_unit}
        for key, value in given.items():
            low, high = self.TYPED_RANGE[key][units[key]]
            if not low <= value <= high:
                raise StrikeRefused(400, "out_of_range", what=key, low=low, high=high)
        stepper = self.cbpi.step
        basic = stepper.basic_data
        numbers = dict(basic["mash_numbers"]) if isinstance(basic.get("mash_numbers"), dict) \
            else {"lacks": list(self.ALL_LACKS)}
        typed = [t for t in numbers.get("typed", []) if t in self.TYPED_NAMES.values()] \
            if isinstance(numbers.get("typed"), list) else []
        kept = self._beersmith_kept(numbers)
        for key in given:
            figure = _number(numbers.get(self.TYPED_FIELDS[key]))
            if figure is not None and figure > 0 and self.TYPED_NAMES[key] not in typed and not edit:
                raise StrikeRefused(409, "beersmith", what=key, strike=self.get_state(look))
        for key in back:
            field, name = self.TYPED_FIELDS[key], self.TYPED_NAMES[key]
            figure = _number(numbers.get(field))
            if field not in kept and (name in typed or figure is None or figure <= 0):
                raise StrikeRefused(409, "no_beersmith", what=key, strike=self.get_state(look))
        per = {"grain": model.LB if units["grain"] == "lb" else 1.0,
               "strike_vol": model.L_PER_GAL if units["strike_vol"] == "gal" else 1.0}
        # BeerSmith's own figure for each given, where the recipe has it: a figure given the same as it, to the places
        # the state shows it, is BeerSmith's again.
        places = {"grain": 1, "strike_vol": 2}
        own = dict(kept)
        for key in given:
            field, name = self.TYPED_FIELDS[key], self.TYPED_NAMES[key]
            figure = _number(numbers.get(field))
            if name not in typed and figure is not None and figure > 0:
                own[field] = figure
        # Where the recipe has no BeerSmith figure, its kept BeerSmith file's own: a figure given the same as it (a
        # suggestion taken) is BeerSmith's.
        missing = [key for key in given if self.TYPED_FIELDS[key] not in own]
        in_file = suggestion.read_file(self.cbpi, basic) if missing else None
        from_file = {self.TYPED_FIELDS[key]: _number(in_file.get(self.TYPED_FIELDS[key])) for key in missing
                     if in_file and (_number(in_file.get(self.TYPED_FIELDS[key])) or 0) > 0}
        same = {**from_file, **own}
        restored = [key for key, value in given.items() if self.TYPED_FIELDS[key] in same
                    and round(same[self.TYPED_FIELDS[key]] / per[key], places[key]) == round(value, places[key])]
        before = {key: (look.recipe or {}).get(key) for key in list(given) + back}
        kept = own
        for key, value in given.items():
            field, name = self.TYPED_FIELDS[key], self.TYPED_NAMES[key]
            if key in restored:
                continue
            numbers[field] = round(value * per[key], 3)
            typed.append(name)
        for key in back + restored:
            field, name = self.TYPED_FIELDS[key], self.TYPED_NAMES[key]
            if field in kept:
                numbers[field] = kept.pop(field)
            elif field in from_file:
                numbers[field] = round(from_file[field], 6)
                numbers["lacks"] = [x for x in numbers.get("lacks", []) if x != name]
            typed = [t for t in typed if t != name]
        if kept:
            numbers[self.BEERSMITH_KEPT] = kept
        else:
            numbers.pop(self.BEERSMITH_KEPT, None)
        numbers["typed"] = sorted(set(typed))
        numbers["lacks"] = [x for x in numbers.get("lacks", []) if x not in numbers["typed"]]
        basic["mash_numbers"] = numbers
        self._clear_step_copies(stepper.profile, list(given) + back)
        await stepper.save()
        # Every screen hears the recipe's basic data with the steps, so the recipe pages have the figures at once.
        push = getattr(stepper, "push_udpate", None)
        if callable(push):
            push(complete=True)
        after = self.update().recipe or {}
        # The strike water card's words, wherever the figure was changed (Brew Day or the recipe editor): "Mash water
        # set to 7.00 gal, was 8.26 gal", "Mash water back to BeerSmith's 8.26 gal", "Grain weight set to 18.0 lb,
        # was 20.0 lb".
        for key in list(given) + back:
            what = "Grain weight" if key == "grain" else "Mash water"
            shown = (lambda value: "– –" if value is None else "%s %s" % (_figure(value, places[key]), units[key]))
            if key in back or key in restored:
                logger.info("%s back to BeerSmith's %s", what, shown(after.get(key)))
            else:
                logger.info("%s set to %s%s", what, shown(given[key]),
                            "" if before[key] is None else ", was %s" % shown(before[key]))
        applied = {key: round(value, 2) for key, value in given.items() if key not in restored}
        applied.update({key: after.get(key) for key in back + restored})
        if back or restored:
            applied["back"] = back + restored
        done = self.update()
        return dict(applied=dict(what="recipe", **applied, **{"from": before}), warning=self.hlt_low_warning(done),
                    strike=self.get_state(done))

    async def suggest(self, file=None):
        """A suggestion for the recipe's grain weight and mash water where it has none of its own, from BeerSmith's
        data (cbpi.strike.suggest), for a box that asks for either to open with (GET /step2/strike/suggest): the loaded
        recipe's, or with `file` the Recipe Book recipe's. Nothing is saved. Raises 404 not_found for a book file that
        isn't there."""
        unit = readings.temp_unit(self.cbpi)
        mass_unit = "lb" if unit == "F" else "kg"
        if file is None:
            look = self.update()
            basic = getattr(self.cbpi.step, "basic_data", None)
            basic = basic if isinstance(basic, dict) and look.ids else {}
            step_kg = self._step_grain(look.mi, list(getattr(self.cbpi.step, "profile", None) or [])) \
                if look.ids else None
            vol_unit, this_file = look.vol_unit, basic.get("book_file")
        else:
            from cbpi.controller.recipe_controller import RecipeController
            path = self.cbpi.config_folder.get_recipe_file_by_id(file) \
                if isinstance(file, str) and RecipeController.SOURCE_ID.fullmatch(file) else None
            if path is None or not os.path.isfile(path):
                raise StrikeRefused(404, "not_found", file=file)
            try:
                with open(path) as f:
                    entry = yaml.load(f, Loader=yaml.FullLoader) or {}
            except Exception:  # noqa: BLE001 - as one not there: the box opens empty
                raise StrikeRefused(404, "not_found", file=file)
            basic = entry.get("basic") if isinstance(entry.get("basic"), dict) else {}
            steps = [s for s in entry.get("steps") or [] if isinstance(s, dict)]
            bs = next((types.SimpleNamespace(props=s.get("props") or {}) for s in steps if s.get("type") == "BrewStart"),
                      None)
            vol_unit, this_file = self._vol_unit(bs, unit), file
            step_kg = next((kg for kg in (_number((s.get("props") or {}).get("Grain_Kg")) for s in steps
                                          if s.get("type") == "MashInStep") if kg is not None and kg > 0), None)
        found = suggestion.suggest(self.cbpi, basic, step_kg, mass_unit, vol_unit, this_file=this_file)
        return dict(mass_unit=mass_unit, vol_unit=vol_unit, **found)

    async def forecast(self, temp_text):
        """A forecast without a search of its own for any strike (GET /step2/strike/forecast?temp=), for the answer's
        numbers, from the cases it found."""
        look = self.update()
        temp = _number(temp_text)
        low, high = self.FORECAST_RANGE[look.unit]
        if temp is None or not low <= temp <= high:
            raise StrikeRefused(400, "bad_temp", low=low, high=high)
        if look.off is not None:
            raise StrikeRefused(409, "off", why=look.off, strike=self.get_state(look))
        miss = self._miss(look)
        if miss is not None:
            raise StrikeRefused(409, "missing", miss=miss, strike=self.get_state(look))
        answer = self.answer
        if answer is None:
            raise StrikeRefused(409, "working", strike=self.get_state(look))
        future = asyncio.get_running_loop().create_future()
        self._ids += 1
        ident = self._ids
        self._asked[ident] = ("ask", future)
        strike_f = temp if look.unit == "F" else model.f_of(temp)
        self.client.send({"kind": "forecast", "id": ident, "job": answer["_job"], "cases": answer["_cases"],
                          "strike_f": strike_f, "for": ["asked"]})
        try:
            fc = await asyncio.wait_for(future, self.FORECAST_WAIT)
        except (asyncio.TimeoutError, RuntimeError) as e:
            self._asked.pop(ident, None)
            raise StrikeRefused(503, "failed", detail=str(e) or "no answer from the worker") from None
        return dict(plan=answer["plan"], forecast=dict(self._forecast_shown(answer["unit"], fc), **{"for": ["asked"]}))

    # -- Figures: where the strike water landed (S1), the fit (S2), the numbers measured (S3) ----------------------

    def _landings_path(self):
        return self.cbpi.config_folder.get_file_path(landings.LANDINGS_FILE)

    def _fit_path(self):
        return self.cbpi.config_folder.get_file_path(landings.FIT_FILE)

    def _landed(self, look):
        """The first time the malt is in for the day's steps, the box's forecast for the strike water in force goes
        into config/strike_landings.jsonl, once a brew day: strike_day.json's "landed" is then true, or why there was
        none to keep."""
        if self.day.get("landed") is not None or self.day.get("steps") != look.ids:
            return
        record, why = self._landing(look)
        if record is None:
            self.day["landed"] = why
            self._save_day()
            logger.info("Strike water: the malt is in, but %s, so no landing is kept for Figures",
                        self.NOT_LANDED.get(why, why))
            return
        try:
            landings.append_landing(self._landings_path(), record)
        except Exception as e:  # noqa: BLE001 - tried again at the next look
            if str(e) != self._landing_said:
                self._landing_said = str(e)
                logger.warning("Strike water: could not keep where the strike water landed: %s", e)
            return
        self._landing_said = None
        self.day["landed"] = True
        self._save_day()
        logger.info("Strike water: the malt is in; the forecast for %.1f °%s, %s to %s, kept for Figures",
                    record["strike"], record["unit"], record["lands"][0], record["lands"][1])

    def _landing(self, look):
        """(The landing's record, None), or (None, why there is none): no answer with a forecast for the strike water
        in force ("no_answer"), or no strike water in force known ("no_strike"). The strike water in force is what it
        was heated to: the strike under the cut where there was one."""
        answer = self.answer
        if answer is None or answer.get("unit") != look.unit:
            return None, "no_answer"
        strike = look.inputs["planned"]
        if strike is None and self._planned_seen is not None and self._planned_seen[0] == look.ids:
            strike = self._planned_seen[1]
        if look.cut is not None:
            strike = look.cut["heat_to"]
        if strike is None:
            return None, "no_strike"
        fc = (answer.get("forecasts") or {}).get("%.1f" % strike)
        if not isinstance(fc, dict) or len(fc.get("lo") or []) != 61 or len(fc.get("hi") or []) != 61:
            return None, "no_answer"
        return dict(
            version=landings.VERSION, t=self._malt_in_at(look), steps=list(look.ids), name=look.name, unit=look.unit,
            strike=round(strike, 1), rest=look.inputs["rest"], lands=[fc["lo"][0], fc["hi"][0]], lo=list(fc["lo"]),
            hi=list(fc["hi"]), searched=bool(fc.get("searched")),
            numbers={k: v for k, v in answer["numbers"].items() if k != "key"}, plant=self._plant_data(),
            plan=answer["plan"], sensor=getattr(look.mt, "sensor", None) or None, job=answer["_job"],
            vessels=look.vessels), None

    def _malt_in_at(self, look):
        """When the malt went in, as CraftBeerPi knows it: the brewer's Next on MashIn, when the step after it started
        (its _started_at), else now."""
        profile = list(getattr(self.cbpi.step, "profile", None) or [])
        at = next((i for i, s in enumerate(profile) if s is look.mi), None)
        following = profile[at + 1] if at is not None and at + 1 < len(profile) else None
        started = _number(_prop(following, StepController.STARTED_AT_PROP)) if following is not None else None
        return round(started if started is not None else clock.now(), 3)

    def _logs_folder(self):
        log = getattr(self.cbpi, "log", None)
        return getattr(log, "logsFolderPath", None) or getattr(self.cbpi.config_folder, "logsFolderPath", None)

    def _load_fit(self):
        try:
            with open(self._fit_path(), encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return
        except Exception as e:  # noqa: BLE001 - worked out again from the landings
            logger.warning("Strike water: %s could not be read, so the fit is worked out again: %s",
                           landings.FIT_FILE, e)
            return
        if isinstance(data, dict) and data.get("version") == landings.VERSION and list(data.get("grid") or []) \
                == list(landings.GRID) and isinstance(data.get("landings"), list):
            self.fit = data
            # A landing whose window wasn't over is looked at again now.
            if any(isinstance(e, dict) and e.get("why") == "waiting" for e in data["landings"]):
                self._fit_recheck = time.monotonic()

    def fit_state(self):
        """For Figures (S2): the fit as strike_fit.json keeps it, or None before the first, and whether it's being
        worked out."""
        return dict(fit=self.fit, working=self._fitting is not None)

    def _fit_check(self):
        """Sets the fit's own worker on the landings when one was added, or its window is over, or the file changed."""
        if self._fitting is not None:
            if time.monotonic() - self._fitting["started"] < self.FIT_TIMEOUT_S:
                return
            logger.warning("Strike water: the fit for Figures took over an hour, so it is worked out again")
            self.fitter.send({"kind": "cancel"})
            self._fitting = None
        path = self._landings_path()
        key = landings.file_key(path)
        if key is None:
            return
        fit = self.fit or {}
        tun = self._fit_tun()
        if fit.get("key") == key and fit.get("tun") == tun and (
                self._fit_recheck is None or time.monotonic() < self._fit_recheck):
            return
        self._fit_recheck = None
        records = [r for r in landings.read_landings(path) if landings.usable_record(r)]
        kept = {e.get("id"): e for e in fit.get("landings") or [] if isinstance(e, dict)}
        todo = []
        for record in records:
            entry = kept.get(landings.landing_id(record)) or {}
            # A probe at the coil's outlet can't tell the steel: no curves for it, only its readings.
            curves = landings.probe_of(record) != "coil" and not (
                isinstance(entry.get("mid"), list) and len(entry["mid"]) == len(landings.GRID)
                and entry.get("tun") == tun)
            if curves or entry.get("landed") is None:
                todo.append(dict(record=record, curves=curves, tun=tun))
        if not todo:
            self._fit_take(records, key, [], tun)
            return
        loop = asyncio.get_running_loop()
        self._ids += 1
        self._fitting = dict(id=self._ids, key=key, since=clock.now(), started=time.monotonic(), records=records,
                             tun=tun)
        sensors = {t["record"].get("sensor") for t in todo if t["record"].get("sensor")}
        message = {"kind": "fit", "id": self._ids, "landings": todo, "logs": self._logs_folder()}
        loop.create_task(self._send_fit(sensors, message))

    async def _send_fit(self, sensors, message):
        # The probe's readings of the last minute may still be waiting to be written: written first.
        flush = getattr(getattr(self.cbpi, "log", None), "_flush_datalogger", None)
        for sensor in sensors:
            if callable(flush):
                try:
                    await flush(sensor)
                except Exception as e:  # noqa: BLE001
                    logger.debug("Strike water: could not write %s's readings first: %s", sensor, e)
        self.fitter.send(message)

    def _fit_heard(self, message):
        try:
            self._fit_answer(message)
        except Exception as e:  # noqa: BLE001
            logger.warning("Strike water: could not use the fit's answer: %s", e)

    def _fit_answer(self, message):
        job = self._fitting
        if "exit" in message or "fatal" in message:
            if "fatal" in message:
                logger.warning("Strike water: the fit's worker failed: %s", message.get("fatal"))
            if job is not None:
                self._fitting = None
                self._fit_recheck = time.monotonic() + self.FIT_RETRY_S
            return
        if job is None or message.get("id") != job["id"]:
            return
        self._fitting = None
        self._fit_take(job["records"], job["key"], message.get("fit") or [], job.get("tun"))

    def _fit_tun(self):
        """The tun every landing is fitted with: the Mash Tun's own figures from the Hardware page, [kg, cal/g C],
        the starting point for all of them; or None, each landing fitted with the tun its forecast was worked out
        with, the recipe's."""
        try:
            mt = kettle_roles(self.cbpi).get("mt")
            found = vessels.figure(mt, readings.temp_unit(self.cbpi))
        except Exception:  # noqa: BLE001 - the landings' own then
            return None
        return None if found is None else [round(found["kg"], 4), found["specific_heat"]]

    def _fit_take(self, records, key, found, tun=None):
        """The landings' entries, kept ones with what the worker found added, and the fit across them, into
        strike_fit.json. `tun`: the tun the curves were worked out with (_fit_tun)."""
        kept = {e.get("id"): e for e in (self.fit or {}).get("landings") or [] if isinstance(e, dict)}
        got = {f.get("id"): f for f in found if isinstance(f, dict)}
        now = clock.now()
        entries, waiting = [], []
        for record in records:
            lid = landings.landing_id(record)
            entry = dict(kept.get(lid) or {})
            new = got.get(lid) or {}
            unit = record["unit"]
            probe = landings.probe_of(record)
            entry.update(id=lid, t=record["t"], steps=list(record["steps"]), name=record.get("name"), unit=unit,
                         strike=record["strike"], probe=probe, sensor=record.get("sensor"))
            curves = new.get("curves")
            if isinstance(curves, dict):
                entry.update(mid=curves["mid"], lo0=curves["lo0"], hi0=curves["hi0"],
                             next_min=curves.get("next_min"), tun=tun)
            if new.get("error"):
                entry["error"] = new["error"]
            # A landing found once is kept: its probe's log rotates away within days.
            if new.get("landed") is not None or entry.get("landed") is None:
                entry["landed"] = new.get("landed")
                entry["readings"] = new.get("readings", entry.get("readings"))
            has_curves = all(isinstance(entry.get(k), list) and len(entry[k]) == len(landings.GRID)
                             for k in ("mid", "lo0", "hi0"))
            spread = (max(entry["mid"]) - min(entry["mid"])) / landings.per_f(unit) if has_curves else None
            entry["spread"] = None if spread is None else round(spread * landings.per_f(unit), 3)
            end = landings.window(record)[1]
            late = entry.get("landed") is None and now < end + self.FIT_MARGIN_S
            if late:
                waiting.append(end + self.FIT_MARGIN_S)
            if probe == "coil":
                # It reads the wort leaving the coil, which PID_HERMS holds: not where the mash landed.
                entry["why"] = "probe_at_coil"
            elif not has_curves:
                entry["why"] = "no_model"
            elif entry.get("landed") is None:
                entry["why"] = "waiting" if late else "no_readings"
            elif spread < landings.BLIND_F:
                entry["why"] = "blind"
            else:
                entry["why"] = None
            entry["share"] = landings.best([entry])[0] if entry["why"] is None else None
            entries.append(entry)
        result = landings.fit(entries)
        for entry in entries:
            entry.update(result["landings"].get(entry["id"]) or dict(fit_mid=None, fit_lo=None, fit_hi=None,
                                                                     off=None))
        self.fit = dict(version=landings.VERSION, key=key, tun=tun, at=round(now, 3), grid=list(landings.GRID),
                        window_min=list(landings.WINDOW_MIN), guess=landings.FIT_GUESS, value=result["value"],
                        why=result["why"], brews=result["brews"], rms_f=result["rms_f"], edge=result["edge"],
                        landings=entries)
        try:
            atomic_write_json(self._fit_path(), self.fit)
        except Exception as e:  # noqa: BLE001 - kept in memory either way
            logger.warning("Strike water: could not save %s: %s", landings.FIT_FILE, e)
        if waiting:
            low, high = self.FIT_RECHECK_S
            wait = (min(waiting) - now) / max(clock.scale(), 1e-9)
            self._fit_recheck = time.monotonic() + min(high, max(low, wait))
        logger.info("Strike water: the tun's steel fitted to %d landing(s): %s", result["brews"],
                    "%.0f %%" % (result["value"] * 100) if result["value"] is not None else result["why"])

    def _plant_file(self):
        """(The plant file's path, its contents as they are on the disk now, or what it holds until the rig is
        measured further)."""
        path = self.cbpi.config_folder.get_file_path(self.PLANT_FILE)
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            data = default_plant_file()
        if not isinstance(data, dict):
            raise ValueError("%s doesn't hold an object" % self.PLANT_FILE)
        return path, data

    def set_measured(self, name, value, brews=None, method="figures"):
        """One of the numbers the rig hadn't given, measured: config/strike_plant.json's guesses.<name>.measured =
        {"value", "date" (CraftBeerPi's clock), "method", "brews"}, written whole, so read_plant fixes it at `value`,
        and the strike water box works USE out again with it. For Figures' USE (C4).

        Returns {"name", "measured", "before": the measured entry it replaced or None, "range": the guess's
        {"low", "central", "high"} it had in the file, or the model's own}. Raises ValueError for a name that isn't
        one of them, or a value that can't be one."""
        guesses = model.default_guesses()
        if name not in guesses:
            raise ValueError("%r isn't one of the numbers the rig hasn't given" % (name,))
        number = _number(value)
        if number is None or (guesses[name].unit == "share" and not 0.0 < number <= 1.0):
            raise ValueError("%r can't be %s" % (value, guesses[name].label))
        if brews is not None and not _id_list(brews):
            raise ValueError("brews must be a list of the brews' ids")
        path, data = self._plant_file()
        stated = data.setdefault("guesses", {})
        entry = stated.get(name) if isinstance(stated.get(name), dict) else {}
        before = entry.get("measured") if isinstance(entry.get("measured"), dict) else None
        r = guesses[name]
        shown = dict(low=_number(entry.get("low")), central=_number(entry.get("central")),
                     high=_number(entry.get("high")))
        shown = {k: (getattr(r, k) if v is None else v) for k, v in shown.items()}
        measured = dict(value=number, date=datetime.datetime.fromtimestamp(clock.now()).isoformat(timespec="seconds"),
                        method=str(method), brews=list(brews) if brews is not None else None)
        stated[name] = dict(entry, measured=measured)
        self._write_plant(path, data)
        logger.info("Strike water: %s measured at %s (%s)", r.label, number, method)
        return dict(name=name, measured=measured, before=before, range=shown)

    def clear_measured(self, name):
        """The number measured for `name` taken out of config/strike_plant.json, so it's a range again: Figures'
        BACK TO (C4). Returns the measured entry taken out, or None when there was none."""
        if name not in model.default_guesses():
            raise ValueError("%r isn't one of the numbers the rig hasn't given" % (name,))
        path, data = self._plant_file()
        entry = (data.get("guesses") or {}).get(name)
        if not isinstance(entry, dict) or "measured" not in entry:
            return None
        before = entry.pop("measured")
        self._write_plant(path, data)
        logger.info("Strike water: %s is a range again", model.default_guesses()[name].label)
        return before if isinstance(before, dict) else None

    def _write_plant(self, path, data):
        atomic_write_json(path, data, indent=4)
        self._plant_cache = None
        # The box works USE out again with it at its next look, now when a loop runs.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self.update()


def dataclass_fields(item):
    return {f.name: getattr(item, f.name) for f in dataclasses.fields(item)}


def _digest(data):
    text = json.dumps(data, sort_keys=True, default=str, separators=(",", ":"))
    return base64.b32encode(hashlib.sha1(text.encode("utf-8")).digest()).decode("ascii").lower()
