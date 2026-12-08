"""Heat strike water: on a HERMS, a recipe's first step, a BrewStart that heats the strike water in the HLT.

On a HERMS the mash tun is heated through the HLT: its logic (PID_HERMS) works the HLT's element and pumps the mash
through the coil, so MashIn on the mash tun needs the strike water in the tun already (StepController.
strike_move_confirmed). Nothing in a recipe file heats it there. BeerSmith's BeerXML has only the mash steps, the first
infusion carrying the strike (INFUSE_TEMP), and so do Kleiner Brauhelfer, MMuM and Brewfather; the import makes the
first mash step a MashIn on the mash tun, which suits a kettle that heats its own water.

So on a HERMS brewery (herms), with AddStrikeWaterStep Yes (wanted) and a BrewStart that heats its kettle itself
(brewstart_heats):
- every import puts a "Heat strike water" step first (for_import, UploadController.import_recipe);
- LOAD puts one first in the brew steps of a recipe that has none (for_brew, RecipeController.brew); the Recipe Book's
  copy stays as it is;
- once, each Recipe Book recipe that has none gets one (fix_book), after a copy of the book is kept beside it.
On any other brewery nothing changes.

A recipe has one already when it has a BrewStart, whatever it is called, or a MashIn on the HLT, which heats the strike
water there and holds it the same way (StepController.holds_water_for_brewer). A recipe that doesn't mash in this
brewery's mash tun, such as an extract brew, gets none.

The step is a BrewStart named NAME, filled in as the recipe pages and Brew Day's ADD BREWSTART fill a new one
(strike_step): the HLT, its element's watts and the Campden choice of the newest BrewStart CraftBeerPi has, else the
brewery's HLT and no Campden reminder; on the HLT with no watts from a BrewStart, the HLT element's power the strike
water box holds (hlt_watts), else none; the water at BeerSmith's strike, else the mash tun's first rest; the
recipe's water through the HLT, strike and sparge, and the least the HLT keeps over its element and coil, else the
water of the newest brew that recorded it, else none. Its time is left blank: with no time, it heats as soon as its
step starts (BrewStart 1.3.0.post18) - START, or NEXT from the step before, which the brewer presses - and a time set
on Brew Day has the water ready later. Either way it holds the water until his NEXT, as any BrewStart does.

Once, too, on any brewery, with its own record (fix_book_start_now): every BrewStart in the Recipe Book has its day,
date and time cleared, as SAVE TO BOOK keeps one (StepController.book_data), so it heats as soon as its step starts,
and a MashIn on the mash tun has the old sentences of its question for the malt (OLD_MALT_SENTENCES) put in today's
words, after another copy of the book is kept beside it; how many recipes it changed is said once on every screen.
"""

import copy
import datetime
import json
import logging
import math
import os
import re
import shutil

import yaml
from cbpi.api import clock
from cbpi.api.persist import atomic_write_text

logger = logging.getLogger(__name__)

NAME = "Heat strike water"
TYPE = "BrewStart"
#: Yes, or blank or missing: the step is added on a HERMS. No: never.
SETTING = "AddStrikeWaterStep"
#: In the config folder once fix_book has run: when, the copy of the book it kept, and what it changed.
RECORD = "recipe_book_strike_water.json"
RECORD_VERSION = 1
#: The copy of the Recipe Book fix_book keeps beside it before changing it, named with the day.
BACKUP = "recipes-before-heat-strike-water-{day}"
#: A BrewStart's day in the Recipe Book, as SAVE TO BOOK keeps one (StepController.BREWSTART_RECIPE_MODE).
BOOK_MODE = "Tomorrow"
#: Seconds fix_book puts a changed recipe's file time after what it was.
KEPT_LATER = 0.002
#: What the import's notice adds when it put the step first (import_words): with a BrewStart that heats as soon as
#: its step starts with no time (1.3.0.post18), and with an older one, which needs its time set.
IMPORT_WORDS = "It starts with {}, a BrewStart on the HLT that heats when the step starts.".format(NAME)
IMPORT_WORDS_OLD = "It starts with {}, a BrewStart on the HLT: set its time on Brew Day.".format(NAME)

#: A BrewStart's settings with no time: with none, it heats as soon as its step starts (BrewStart 1.3.0.post18). What
#: SAVE TO BOOK keeps (StepController.book_data), and what fix_book_start_now puts in the Recipe Book once.
NO_TIME = {"Mode": "", "StartDate": "", "StartTime": ""}
#: In the config folder once fix_book_start_now has run: when, the copy of the book it kept, and what it changed.
RECORD_START_NOW = "recipe_book_start_now.json"
RECORD_START_NOW_VERSION = 1
#: The copy of the Recipe Book fix_book_start_now keeps beside it before changing it, named with the day.
BACKUP_START_NOW = "recipes-before-{day}"
#: In the config folder once fix_book_mash_numbers has run: when, the copy of the book it kept, and what it updated.
RECORD_MASH_NUMBERS = "recipe_book_mash_numbers.json"
RECORD_MASH_NUMBERS_VERSION = 1
#: The copy of the Recipe Book fix_book_mash_numbers keeps beside it before changing it, named with the day.
BACKUP_MASH_NUMBERS = "recipes-before-mash-numbers-{day}"
#: Mash-number keys backfilled from a recipe's kept BeerXML sidecar when missing, without touching any existing value.
BACKFILL_MASH_KEYS = ("rest_c", "equip_adjust")
#: MashIn's question for the malt as imports wrote it before 4.7.7.post110, sentence by sentence. fix_book_start_now
#: puts today's (MashInStep.MALT_WORDS, as an import writes it now) in their places, sentence for sentence, in a
#: MashIn on the mash tun; any other words are left as they are (malt_words).
OLD_MALT_SENTENCES = ("Target temperature reached.", "Please add malt.")
#: Where a question splits into sentences, as MashInStep._malt_question splits it into lines.
SENTENCE_END = r"(?<=[.!?])\s+"

GAL_L, LB_KG = 3.785411784, 0.45359237
MASHIN_TYPE, MASH_TYPE = "MashInStep", "MashStep"


def _setting(cbpi, key, default=None):
    try:
        return cbpi.config.get(key, default)
    except Exception:  # noqa: BLE001
        return default


def _figure(value):
    """A setting or a recipe figure as a number, or None: blank, not a number, or not finite."""
    if value is None or isinstance(value, bool):
        return None
    try:
        found = float(value.strip().replace(",", ".")) if isinstance(value, str) else float(value)
    except (TypeError, ValueError):
        return None
    return found if math.isfinite(found) else None


def _kind(step):
    return step.get("type") if isinstance(step, dict) else getattr(step, "type", None)


def _props(step):
    """A step's settings as a plain dict: a book step's, or a brew step's Props."""
    props = step.get("props") if isinstance(step, dict) else getattr(step, "props", None)
    if isinstance(props, dict):
        return props
    to_dict = getattr(props, "to_dict", None)
    return to_dict() if callable(to_dict) else {}


def _unit(cbpi):
    return "F" if str(_setting(cbpi, "TEMP_UNIT", "C") or "C").strip().upper().startswith("F") else "C"


def wanted(cbpi):
    """Whether AddStrikeWaterStep lets the step be added: anything but No."""
    return str(_setting(cbpi, SETTING, "Yes") or "Yes").strip() != "No"


def herms(cbpi):
    """(mash tun, HLT) on a HERMS brewery, else None. Never raises.

    The vessels are found as the brew-day screen finds them (cbpi.extension.hltpump.kettle_roles): the mash tun is
    MASH_TUN, the HLT the kettle its HLT_Kettle or HLT_Sensor names, or that shares its element, other than the boil
    kettle. It is a HERMS when both are found and the mash tun is heated through the HLT: its logic runs a HERMS - one
    with an HLT_Sensor setting, as PID_HERMS has, or one named for it, should its plugin not be loaded - or its
    element is the HLT's. A setting left on a kettle by a logic it ran before, as the rig's HLT keeps PIDAutoTune's
    HLT_Sensor, makes nothing a HERMS."""
    try:
        from cbpi.extension.hltpump import kettle_roles

        roles = kettle_roles(cbpi)
        mt, hlt = roles.get("mt"), roles.get("hlt")
        if mt is None or hlt is None or hlt is mt or getattr(hlt, "id", None) == getattr(mt, "id", None):
            return None
        kind = str(getattr(mt, "type", None) or "")
        logics = set()
        for name, found in (getattr(cbpi.kettle, "types", None) or {}).items():
            props = (found or {}).get("properties") or [] if isinstance(found, dict) else []
            if any(isinstance(p, dict) and p.get("label") == "HLT_Sensor" for p in props):
                logics.add(name)
        by_logic = kind in logics or bool(re.search("herms", kind, re.I))
        heater = getattr(mt, "heater", None)
        shared = bool(heater) and heater == getattr(hlt, "heater", None)
        return (mt, hlt) if by_logic or shared else None
    except Exception as e:  # noqa: BLE001
        logger.debug("Could not tell whether this brewery is a HERMS: %s", e)
        return None


def brewstart_heats(cbpi):
    """Whether this CraftBeerPi's BrewStart heats its kettle itself and holds the water until the brewer's NEXT:
    BrewStart 1.3.0 on, which has change_target. An older one only hands over to the next step at its time, which on a
    HERMS is the mash tun's MashIn, with no water in the tun."""
    try:
        found = (getattr(cbpi.step, "types", None) or {}).get(TYPE)
    except Exception:  # noqa: BLE001
        return False
    return isinstance(found, dict) and callable(getattr(found.get("class"), "change_target", None))


def brewstart_heats_without_a_time(cbpi):
    """Whether this CraftBeerPi's BrewStart heats as soon as its step starts when it has no time (1.3.0.post18 on,
    which says so: its HEATS_WITHOUT_A_TIME). An older one calls a blank time an error and heats nothing. Never
    raises."""
    try:
        found = (getattr(cbpi.step, "types", None) or {}).get(TYPE)
        return bool(getattr(found.get("class"), "HEATS_WITHOUT_A_TIME", False)) if isinstance(found, dict) else False
    except Exception:  # noqa: BLE001
        return False


def import_words(cbpi):
    """What the import's notice adds for the step it put first: that it heats when the step starts, or, with an older
    BrewStart, that its time is set on Brew Day."""
    return IMPORT_WORDS if brewstart_heats_without_a_time(cbpi) else IMPORT_WORDS_OLD


def has_one(steps, hlt_id, mashin_types=(MASHIN_TYPE,)):
    """Whether `steps` (book step dicts, or brew steps) heat the strike water already: a BrewStart, or a MashIn on the
    HLT `hlt_id`."""
    for step in steps or []:
        kind = _kind(step)
        if kind == TYPE:
            return True
        if kind in mashin_types and hlt_id and _props(step).get("Kettle") == hlt_id:
            return True
    return False


def _mash_types(cbpi):
    """(the MashIn types, the mash rest types): the built-in ones and the import's own (steps_mashin, steps_mash)."""
    mashin = {MASHIN_TYPE, str(_setting(cbpi, "steps_mashin", "") or "").strip()} - {""}
    mash = {MASH_TYPE, str(_setting(cbpi, "steps_mash", "") or "").strip()} - {""}
    return tuple(mashin), tuple(mash)


def mashes_in(cbpi, steps, mt_id):
    """Whether `steps` mash in the mash tun `mt_id`: a MashIn or a mash rest on it."""
    mashin, mash = _mash_types(cbpi)
    return any(_kind(s) in mashin + mash and _props(s).get("Kettle") == mt_id for s in steps or [])


def needs_one(cbpi, steps):
    """(mash tun, HLT) when `steps` are to get the step first: on a HERMS brewery (herms) with AddStrikeWaterStep not
    No, a BrewStart that heats its kettle itself, steps that mash in the mash tun and none that heats the strike water
    already. Else None. Never raises."""
    try:
        if not wanted(cbpi):
            return None
        roles = herms(cbpi)
        if roles is None or not brewstart_heats(cbpi):
            return None
        mt, hlt = roles
        if not mashes_in(cbpi, steps, mt.id) or has_one(steps, hlt.id, _mash_types(cbpi)[0]):
            return None
        return roles
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not tell whether the recipe needs a %s step: %s", NAME, e)
        return None


# -- what the step is filled in with --------------------------------------------------------------------------------

def _book_folder(cbpi):
    return cbpi.config_folder.get_file_path("recipes")


def _book(cbpi):
    """([(file id, recipe, modified time, path)] for each readable recipe in the Recipe Book, [file names unreadable])."""
    folder = _book_folder(cbpi)
    found, bad = [], []
    if not os.path.isdir(folder):
        return found, bad
    for name in sorted(os.listdir(folder)):
        path = os.path.join(folder, name)
        if not (name.endswith(".yaml") and os.path.isfile(path)):
            continue
        try:
            with open(path) as file:
                entry = yaml.load(file, Loader=yaml.FullLoader)
            if not isinstance(entry, dict) or not isinstance(entry.get("steps") or [], list):
                raise ValueError("not a recipe")
            found.append((os.path.splitext(name)[0], entry, os.path.getmtime(path), path))
        except Exception as e:  # noqa: BLE001 - the book lists it as invalid; it is left as it is
            logger.warning("%s: skipped %s in the Recipe Book: %s", NAME, name, e)
            bad.append(name)
    return found, bad


def newest_brewstart(cbpi, book=None):
    """(the settings of the newest BrewStart CraftBeerPi has, where it is) or None: one in the brew steps, else in the
    newest Recipe Book recipe that has one, by its file's time, as the recipe pages and Brew Day take it. `book`: the
    Recipe Book as _book reads it, if read already."""
    try:
        for step in getattr(cbpi.step, "profile", None) or []:
            if _kind(step) == TYPE:
                return dict(_props(step)), "the brew steps"
    except Exception:  # noqa: BLE001
        pass
    try:
        entries = book if book is not None else _book(cbpi)[0]
    except Exception:  # noqa: BLE001
        entries = []
    for _, entry, _, _ in sorted(entries, key=lambda e: e[2], reverse=True):
        for step in entry.get("steps") or []:
            if isinstance(step, dict) and step.get("type") == TYPE:
                return dict(step.get("props") or {}), str((entry.get("basic") or {}).get("name") or "a recipe")
    return None


def hlt_water(cbpi, numbers):
    """The water a recipe needs in the HLT, strike and sparge, worked out as the recipe pages work it out
    (recipeWater): its volume before the boil (mash_numbers' boil_l, less top_up_kettle_l), what the grain keeps
    (grain_kg by GRAIN_ABSORPTION, in gal/lb on F, L/kg on C) and the lauter dead space (lauter_dead_l). In the
    brewery's volume unit: {"total", "before", "kept", "lost", "unit"}, unit "gal" on F and "L" on C. None without a
    volume before the boil, a grain weight or GRAIN_ABSORPTION. The import's capacity warning reads it too
    (UploadController.hlt_water, too_full)."""
    numbers = numbers if isinstance(numbers, dict) else {}
    absorption = _figure(cbpi.config.get("GRAIN_ABSORPTION", None))
    boil, grain = _figure(numbers.get("boil_l")), _figure(numbers.get("grain_kg"))
    if boil is None or grain is None or absorption is None:
        return None
    gallons = str(cbpi.config.get("TEMP_UNIT", "C")).upper() == "F"
    per_kg = absorption * GAL_L / LB_KG if gallons else absorption
    before = boil - (_figure(numbers.get("top_up_kettle_l")) or 0)
    kept = grain * per_kg
    lost = _figure(numbers.get("lauter_dead_l")) or 0
    to_unit = GAL_L if gallons else 1.0
    return dict(total=(before + kept + lost) / to_unit, before=before / to_unit, kept=kept / to_unit,
                lost=lost / to_unit, unit="gal" if gallons else "L")


def past_water(cbpi):
    """(the water the HLT heated for the newest brew that recorded it, its unit, the brew's name) from the brews
    Figures last worked out (FiguresController.known_brews, which works nothing out), or None."""
    try:
        known = getattr(getattr(cbpi, "figures", None), "known_brews", None)
        found = known() if callable(known) else None
        if not found:
            return None
        brews, head = found
        unit = (head or {}).get("vol_unit")
        unit = unit if unit in ("gal", "L") else ("gal" if _unit(cbpi) == "F" else "L")
        for brew in sorted((b for b in brews or [] if isinstance(b, dict)),
                           key=lambda b: _figure(b.get("start")) if _figure(b.get("start")) is not None else -math.inf,
                           reverse=True):
            cell = (brew.get("cells") or {}).get("hlt") or {}
            volume = _figure(cell.get("volume")) if isinstance(cell, dict) else None
            if volume is not None and volume > 0:
                return volume, unit, str(brew.get("name") or "").strip() or None
    except Exception as e:  # noqa: BLE001
        logger.debug("No past brew's water for %s: %s", NAME, e)
    return None


def _first_rest(cbpi, steps, mt_id):
    """The temperature of the first MashIn in `steps`, else of the first mash rest on the mash tun, or None."""
    mashin, mash = _mash_types(cbpi)
    for kinds in (mashin, mash):
        for step in steps or []:
            if _kind(step) in kinds and (kinds is mashin or _props(step).get("Kettle") == mt_id):
                temp = _figure(_props(step).get("Temp"))
                if temp is not None:
                    return temp
    return None


def hlt_watts(cbpi):
    """The HLT element's power in watts as this brewery holds it, or None. It comes from the strike water box's plant
    file, config/strike_plant.json, its hlt.watts: the element the strike water forecast heats the HLT by, which
    StrikeController writes there from the strike model's HLT the first time it looks at the numbers. Nothing else in
    CraftBeerPi keeps an element's power: no kettle, actor or setting has one. None when the file is missing or can't
    be read, or its figure isn't above 0. The file is only read here, never written."""
    try:
        from cbpi.figures import plant

        data = plant.read(cbpi.config_folder.get_file_path(plant.PLANT_FILE))
        hlt = data.get("hlt") if isinstance(data.get("hlt"), dict) else {}
        watts = _figure(hlt.get("watts"))
    except Exception as e:  # noqa: BLE001
        logger.debug("No HLT element power for %s: %s", NAME, e)
        return None
    return watts if watts is not None and watts > 0 else None


def noon_mode():
    """A new BrewStart's day on Brew Steps, by CraftBeerPi's clock: Tomorrow from noon (the night before), Today
    before."""
    try:
        return "Tomorrow" if datetime.datetime.fromtimestamp(clock.now()).hour >= 12 else "Today"
    except Exception:  # noqa: BLE001
        return BOOK_MODE


def strike_step(cbpi, numbers, steps, roles, mode=BOOK_MODE, source=None):
    """The step, as the Recipe Book keeps one: {"name": NAME, "type": "BrewStart", "status": "I", "props"}, for a
    recipe with mash figures `numbers` (its mash_numbers, or None) and steps `steps`, on the HERMS `roles` (mash tun,
    HLT). `source`: newest_brewstart's answer, if asked already. Its settings, as the recipe pages and Brew Day's
    ADD BREWSTART fill a new BrewStart:
    - Timing Ready by, with no day, date or time (NO_TIME): it heats as soon as its step starts, unless the brewer sets
      a time on Brew Day. With a BrewStart that calls a blank time an error (before 1.3.0.post18), its day `mode`;
    - Heat_Kettle, Heater_Watts and Campden_Reminder: the newest BrewStart's, which belong to the brewery - its kettle
      when it is one of this brewery's other than the mash tun, its watts only with its kettle - else the HLT and No;
      on the HLT, watts no BrewStart gives (none, blank or not above 0) are the HLT element's power from the strike
      water box's plant file (hlt_watts), when it holds one;
    - Ready_Temp: BeerSmith's strike (mash_numbers' infuse_temp_c, cbpi.api.strike.beersmith_strike), else the first
      MashIn's temperature, else the mash tun's first rest's, else blank;
    - Volume and Volume_Unit: the recipe's water through the HLT (hlt_water) and the least the HLT keeps over its
      element and coil (cbpi.strike.vessels.least_water), to 0.1, else the water of the newest brew that recorded it
      (past_water), else blank;
    - Grain_Temp and NotifyBefore blank: Brew Day asks where the grain spent the night."""
    mt, hlt = roles
    unit = _unit(cbpi)
    found = source if source is not None else newest_brewstart(cbpi)
    q = found[0] if found else {}
    kettles = {k.id: k for k in getattr(cbpi.kettle, "data", None) or [] if k is not None}
    own = q.get("Heat_Kettle")
    kettle = kettles[own] if own in kettles and own != mt.id else hlt
    watts = _figure(q.get("Heater_Watts")) if kettle.id == own else None
    if (watts is None or watts <= 0) and kettle.id == hlt.id:
        # Without them BrewStart can't plan Ready by: the HLT element's power in config/strike_plant.json.
        watts = hlt_watts(cbpi) or watts

    from cbpi.api.strike import beersmith_strike

    ready = beersmith_strike(numbers, unit) if isinstance(numbers, dict) else None
    if ready is None:
        ready = _first_rest(cbpi, steps, mt.id)
    water = hlt_water(cbpi, numbers)
    if water is not None:
        from cbpi.strike import vessels

        least = vessels.least_water(kettle, unit, water["unit"])
        volume, volume_unit = round(water["total"] + least["value"], 1), water["unit"]
    else:
        past = past_water(cbpi)
        volume, volume_unit = ((round(past[0], 1), past[1]) if past is not None
                               else ("", "gal" if unit == "F" else "L"))
    campden = str(q.get("Campden_Reminder") or "No")
    props = {
        "Timing": "Ready by", "Mode": "" if brewstart_heats_without_a_time(cbpi) else mode, "StartDate": "", "StartTime": "",
        "Heat_Kettle": kettle.id, "Ready_Temp": round(ready, 1) if ready is not None else "",
        "Volume": volume, "Volume_Unit": volume_unit, "Grain_Temp": "",
        "Heater_Watts": watts if watts is not None else "", "Campden_Reminder": campden if campden == "Yes" else "No",
        "NotifyBefore": "",
    }
    return {"name": NAME, "type": TYPE, "status": "I", "props": props}


def _said(cbpi, step, recipe):
    """The step in the log's words: "Heat strike water first in Goldilocks: the HLT to 163.7, 15.2 gal"."""
    p = step["props"]
    try:
        kettle = next((k for k in cbpi.kettle.data or [] if k is not None and k.id == p["Heat_Kettle"]), None)
    except Exception:  # noqa: BLE001
        kettle = None
    name = getattr(kettle, "name", None) or p["Heat_Kettle"]
    return "%s first in %s: the %s to %s, %s %s" % (
        NAME, recipe, name, p["Ready_Temp"] if p["Ready_Temp"] != "" else "no temperature given",
        p["Volume"] if p["Volume"] != "" else "no water given in", p["Volume_Unit"])


# -- import, LOAD and the Recipe Book --------------------------------------------------------------------------------

def for_import(cbpi, steps, numbers, name=""):
    """An import's steps (UploadController.import_recipe), with the step first where they need it (needs_one):
    (steps, the step or None). Never raises: the steps then come in as they were."""
    try:
        roles = needs_one(cbpi, steps)
        if roles is None:
            return steps, None
        step = strike_step(cbpi, numbers, steps, roles, mode=BOOK_MODE)
        step["status_text"] = ""
        logger.info("Import: %s", _said(cbpi, step, name or "the recipe"))
        return [step] + list(steps), step
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not put a %s step first in the imported recipe: %s", NAME, e)
        return steps, None


def for_brew(cbpi, data):
    """LOAD (RecipeController.brew): the book recipe `data` ({"basic", "steps"}), with the step first in its steps
    where they need it (needs_one), for this brew; its day by the noon rule, as on Brew Steps. The book's file is not
    changed. -> the step added, or None. Never raises."""
    try:
        steps = data.get("steps") if isinstance(data, dict) else None
        if not isinstance(steps, list):
            return None
        roles = needs_one(cbpi, steps)
        if roles is None:
            return None
        basic = data.get("basic") if isinstance(data.get("basic"), dict) else {}
        step = strike_step(cbpi, basic.get("mash_numbers"), steps, roles, mode=noon_mode())
        steps.insert(0, step)
        logger.info("LOAD: %s", _said(cbpi, step, basic.get("name") or "the recipe"))
        return step
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not put a %s step first in the brew steps: %s", NAME, e)
        return None


def _backup(cbpi, pattern=BACKUP):
    """Copy the Recipe Book beside it, named with today's date (`pattern`: BACKUP, or BACKUP_START_NOW), a number added
    when that name is taken. -> the copy's folder name. Raises when it can't be made: the book is then not changed."""
    folder = _book_folder(cbpi)
    parent = os.path.dirname(os.path.abspath(folder))
    base = pattern.format(day=datetime.date.today().isoformat())
    name, n = base, 1
    while os.path.exists(os.path.join(parent, name)):
        n += 1
        name = "%s-%d" % (base, n)
    shutil.copytree(folder, os.path.join(parent, name))
    return name


def fix_book(cbpi):
    """Once, on a brewery where the step is added (wanted, herms, brewstart_heats): each Recipe Book recipe that
    mashes in the mash tun and has no step heating the strike water gets one first (strike_step), filled in from the
    newest BrewStart there was before any was added. A copy of the book is kept beside it first (_backup), and only if
    a recipe is to change; if it can't be made, nothing changes. Each recipe is written in one write, keeping
    everything else it had, its import mark too, and its file's time, KEPT_LATER later: the book lists recipes newest
    first by that time, so its order and its dates stay as they were, while a page that loaded one before can tell
    its book copy has changed since (it offers LOAD AGAIN past a millisecond).

    Done once: RECORD, in the config folder, says when, the copy, and the recipes it changed and why it left the
    others. Never again while it is there. On a brewery where the step isn't added nothing is changed or recorded, so
    it runs the first time CraftBeerPi starts on one that is. Interrupted, it runs again at the next start, and a
    recipe given its step already has one. The brew steps are never touched: LOAD gives them the step. -> the record,
    or None when it didn't run. Never raises."""
    try:
        record_path = cbpi.config_folder.get_file_path(RECORD)
        if os.path.exists(record_path):
            return None
        if not wanted(cbpi):
            logger.info("%s: AddStrikeWaterStep is No, so the Recipe Book is left as it is", NAME)
            return None
        roles = herms(cbpi)
        if roles is None:
            logger.info("%s: not a HERMS brewery, so the Recipe Book is left as it is", NAME)
            return None
        if not brewstart_heats(cbpi):
            logger.info("%s: no BrewStart that heats its kettle itself (1.3.0 on), so the Recipe Book is left as it "
                        "is for now", NAME)
            return None
        mt, hlt = roles
        mashin = _mash_types(cbpi)[0]
        book, bad = _book(cbpi)
        record = {"version": RECORD_VERSION, "done_at": datetime.datetime.now().isoformat(timespec="seconds"),
                  "mash_tun": mt.id, "hlt": hlt.id, "backup": None, "added": [], "had_one": [], "no_mash_here": [],
                  "unreadable": bad}
        change = []
        for file_id, entry, modified, path in book:
            steps = entry.get("steps") or []
            name = (entry.get("basic") or {}).get("name")
            if has_one(steps, hlt.id, mashin):
                record["had_one"].append({"file": file_id, "name": name})
            elif not mashes_in(cbpi, steps, mt.id):
                record["no_mash_here"].append({"file": file_id, "name": name})
            else:
                change.append((modified, file_id, entry, path))
        if change:
            record["backup"] = _backup(cbpi)
            logger.info("%s: the Recipe Book is copied to %s before %d recipe(s) are changed", NAME,
                        record["backup"], len(change))
            source = newest_brewstart(cbpi, book)
            for modified, file_id, entry, path in sorted(change, key=lambda c: c[0]):
                fixed = copy.deepcopy(entry)
                basic = fixed.get("basic") if isinstance(fixed.get("basic"), dict) else {}
                step = strike_step(cbpi, basic.get("mash_numbers"), fixed.get("steps") or [], roles,
                                   mode=BOOK_MODE, source=source)
                fixed["steps"] = [step] + list(fixed.get("steps") or [])
                atomic_write_text(path, yaml.dump(fixed, indent=4, sort_keys=True))
                try:
                    os.utime(path, (modified + KEPT_LATER, modified + KEPT_LATER))
                except OSError as e:
                    logger.warning("Recipe Book: %s keeps today's time: %s", file_id, e)
                record["added"].append({"file": file_id, "name": basic.get("name"), "props": step["props"]})
                logger.info("Recipe Book: %s", _said(cbpi, step, "%s (%s)" % (basic.get("name"), file_id)))
        atomic_write_text(record_path, json.dumps(record, indent=4, sort_keys=True))
        logger.info("%s: the Recipe Book's recipes checked once: %d given the step, %d had one, %d don't mash in "
                    "the mash tun, %d unreadable", NAME, len(record["added"]), len(record["had_one"]),
                    len(record["no_mash_here"]), len(bad))
        return record
    except Exception as e:  # noqa: BLE001 - CraftBeerPi starts all the same; it is tried again at the next start
        logger.exception("%s: the Recipe Book could not be checked: %s", NAME, e)
        return None


def malt_swaps(malt_words):
    """{old sentence: today's} for MashIn's question for the malt: OLD_MALT_SENTENCES against today's words
    (MashInStep.MALT_WORDS), sentence for sentence; the old words whole against today's whole, should the two ever
    have different numbers of sentences."""
    new = [s for s in re.split(SENTENCE_END, str(malt_words or "").strip()) if s]
    if len(new) == len(OLD_MALT_SENTENCES):
        return dict(zip(OLD_MALT_SENTENCES, new))
    return {" ".join(OLD_MALT_SENTENCES): str(malt_words or "").strip()}


def malt_words(text, swaps):
    """MashIn's question `text` with each old sentence in it (`swaps`, malt_swaps) in today's words, where it stands as
    a sentence of its own: "Target temperature reached. Please add malt. Stir well." becomes "The mash tun is at
    temperature. Add the malt. Stir well.". Everything else as it was: other words ("Please add malt and the salts."),
    their spacing, and a blank or missing question, which MashIn asks in today's words anyway."""
    if not isinstance(text, str) or not text:
        return text
    for old, new in swaps.items():
        text = re.sub(r"(?<!\S)" + re.escape(old) + r"(?!\S)", lambda _m, new=new: new, text)
    return text


def _start_now_changes(entry, mashin_types, swaps, mt_id):
    """A copy of the book recipe `entry` as fix_book_start_now leaves it, and what changed: (the copy, a BrewStart's
    time cleared, a MashIn given today's words for the malt). Every BrewStart has its day, date and time cleared
    (NO_TIME), its Timing as it was. A MashIn on the mash
    tun `mt_id` gets today's words in place of the old sentences (malt_words); one whose Kettle is set and isn't the
    mash tun, as StepController.holds_water_for_brewer tells a loaded one - an older recipe's MashIn heating the strike
    water in the HLT - keeps its words, as the new ones name the mash tun. With no mash tun known, every MashIn is
    taken to be on it."""
    fixed = copy.deepcopy(entry)
    timed = worded = False
    for step in fixed.get("steps") or []:
        props = step.get("props") if isinstance(step, dict) else None
        if not isinstance(props, dict):
            continue
        if step.get("type") == TYPE:
            if any(str(props.get(key) or "").strip() for key in NO_TIME):
                props.update(NO_TIME)
                timed = True
        elif step.get("type") in mashin_types:
            kettle = props.get("Kettle")
            if mt_id is not None and kettle and kettle != mt_id:
                continue
            words = malt_words(props.get("Notification"), swaps)
            if words != props.get("Notification"):
                props["Notification"] = words
                worded = True
    return fixed, timed, worded


def _mash_tun_id(cbpi):
    """The mash tun's id, as the brew-day screen and holds_water_for_brewer find it (kettle_roles), or None."""
    try:
        from cbpi.extension.hltpump import kettle_roles

        return getattr(kettle_roles(cbpi).get("mt"), "id", None)
    except Exception as e:  # noqa: BLE001
        logger.debug("No mash tun for the Recipe Book's MashIn words: %s", e)
        return None


def brewstart_too_old(cbpi):
    """Whether this CraftBeerPi has a BrewStart that calls a blank time an error (before 1.3.0.post18): a book BrewStart
    with its time cleared would heat nothing at START. False with none loaded. Never raises."""
    try:
        found = (getattr(cbpi.step, "types", None) or {}).get(TYPE)
    except Exception:  # noqa: BLE001
        return False
    return found is not None and not brewstart_heats_without_a_time(cbpi)


def start_now_words(record, malt):
    """What fix_book_start_now says on every screen under "Recipe Book", from its record and MashIn's words now
    (`malt`), one fact a line:

        7 recipes changed.
        In 7, BrewStart heats as soon as its step starts.
        In 5, MashIn now says "The mash tun is at temperature. Add the malt."
        The book as it was is saved as recipes-before-2026-12-05.

    A line whose count is 0 is left out. None when it changed none."""
    changed = {r["file"] for r in record["start_now"]} | {r["file"] for r in record["malt_words"]}
    if not changed:
        return None
    lines = ["{} recipe{} changed.".format(len(changed), "" if len(changed) == 1 else "s")]
    if record["start_now"]:
        lines.append("In {}, BrewStart heats as soon as its step starts.".format(len(record["start_now"])))
    if record["malt_words"]:
        lines.append('In {}, MashIn now says "{}"'.format(len(record["malt_words"]), str(malt or "").strip()))
    lines.append("The book as it was is saved as {}.".format(record["backup"]))
    return "\n".join(lines)


def fix_book_start_now(cbpi):
    """Once, at a start, on any brewery, HERMS or not: every BrewStart in the Recipe Book has its day, date and time
    cleared (NO_TIME), its Timing as it was, as SAVE TO BOOK keeps one now (StepController.book_data), so it heats as
    soon as its step starts: a set time belongs to one brew day, and a recipe loaded on brew-day morning with "ready by
    7:00, Tomorrow" would wait a whole day. In
    the same pass, a MashIn on the mash tun has the old sentences of its question for the malt (OLD_MALT_SENTENCES) put
    in today's words (MashInStep.MALT_WORDS, as an import writes them), sentence for sentence, and every other word
    kept; a blank question, and a MashIn on another vessel, are left as they are (_start_now_changes). Only the book's
    files change: the brew steps are left alone, so LOAD brings the new words, and nothing heats until a step is
    started.

    One copy of the book is kept beside it first (BACKUP_START_NOW), and only if a recipe is to change; if it can't be
    made, nothing changes. Each changed recipe is written in one write, keeping everything else it had, and its file's
    time KEPT_LATER later, as fix_book does: the book's order and dates stay as they were, and a page that loaded it
    before can tell its book copy has changed since (LOAD AGAIN). How many recipes it changed, and how many of each
    change, is said once, kept on every screen until OK (start_now_words): it runs as CraftBeerPi starts, before any
    page is open. Nothing is said when it changed none.

    Done once: RECORD_START_NOW, its own record in the config folder, says when, the copy, and the recipes it changed,
    so it runs on a book fix_book has changed already, and never again while its record is there. With a BrewStart
    loaded that calls a blank time an error (brewstart_too_old) nothing is changed or recorded, so it runs the first
    time CraftBeerPi starts with one that heats without a time. Interrupted, it runs again at the next start, and a recipe changed already
    is left as it is. -> the record, or None when it didn't run. Never raises."""
    try:
        record_path = cbpi.config_folder.get_file_path(RECORD_START_NOW)
        if os.path.exists(record_path):
            return None
        if brewstart_too_old(cbpi):
            logger.info("Recipe Book: BrewStart calls a blank time an error (before 1.3.0.post18), so the book is left "
                        "as it is for now")
            return None
        from cbpi.extension.mashstep import MashInStep

        mashin = _mash_types(cbpi)[0]
        swaps, mt_id = malt_swaps(MashInStep.MALT_WORDS), _mash_tun_id(cbpi)
        book, bad = _book(cbpi)
        record = {"version": RECORD_START_NOW_VERSION,
                  "done_at": datetime.datetime.now().isoformat(timespec="seconds"), "backup": None,
                  "mash_tun": mt_id, "start_now": [], "malt_words": [], "unreadable": bad}
        change = []
        for file_id, entry, modified, path in book:
            fixed, timed, worded = _start_now_changes(entry, mashin, swaps, mt_id)
            if timed or worded:
                change.append((modified, file_id, fixed, path, timed, worded))
        if change:
            record["backup"] = _backup(cbpi, BACKUP_START_NOW)
            logger.info("Recipe Book: copied to %s before %d recipe(s) are changed", record["backup"], len(change))
            for modified, file_id, fixed, path, timed, worded in sorted(change, key=lambda c: c[0]):
                atomic_write_text(path, yaml.dump(fixed, indent=4, sort_keys=True))
                try:
                    os.utime(path, (modified + KEPT_LATER, modified + KEPT_LATER))
                except OSError as e:
                    logger.warning("Recipe Book: %s keeps today's time: %s", file_id, e)
                name = (fixed.get("basic") or {}).get("name") if isinstance(fixed.get("basic"), dict) else None
                for kind, done in (("start_now", timed), ("malt_words", worded)):
                    if done:
                        record[kind].append({"file": file_id, "name": name})
        atomic_write_text(record_path, json.dumps(record, indent=4, sort_keys=True))
        logger.info("Recipe Book checked once: %d BrewStart recipe(s) with the time cleared, %d MashIn question(s) "
                    "given the new words, %d unreadable", len(record["start_now"]),
                    len(record["malt_words"]), len(bad))
        words = start_now_words(record, MashInStep.MALT_WORDS)
        if words:
            from cbpi.api.dataclasses import NotificationAction, NotificationType

            cbpi.notify("Recipe Book", words, NotificationType.INFO, action=[NotificationAction("OK")], keep=True)
        return record
    except Exception as e:  # noqa: BLE001 - CraftBeerPi starts all the same; it is tried again at the next start
        logger.exception("Recipe Book: could not clear its BrewStarts' times: %s", e)
        return None


def _select_sidecar_recipe(root, basic):
    """Find the matching RECIPE element inside a kept BeerXML sidecar for `basic`."""
    from cbpi.api import beerxml

    recipes = [root] if root.tag == "RECIPE" else root.findall("./RECIPE")
    if not recipes:
        return None
    wanted = basic.get("source_xml_recipe")
    if isinstance(wanted, str) and wanted.strip():
        for recipe in recipes:
            if recipe.findtext("NAME") == wanted:
                return recipe
        target_key = beerxml.name_key(wanted)
        for recipe in recipes:
            if beerxml.name_key(recipe.findtext("NAME")) == target_key:
                return recipe
        return None
    name = basic.get("name")
    if isinstance(name, str) and name.strip():
        target_key = beerxml.name_key(name)
        for recipe in recipes:
            if beerxml.name_key(recipe.findtext("NAME")) == target_key:
                return recipe
    return recipes[0] if len(recipes) == 1 else None


def backfill_basic_mash_numbers(cbpi, basic):
    """Merge-only backfill of missing `rest_c` and `equip_adjust` into `basic["mash_numbers"]` from the recipe's
    kept BeerXML sidecar (`basic["source_xml"]`).

    Only runs when `mash_numbers` already has BeerSmith's `infuse_temp_c`, at least one of `BACKFILL_MASH_KEYS` is
    absent or None, and `source_xml` resolves to an existing readable file inside the config folder. Never overwrites
    any existing key or brewer edit (`infuse_l`, `grain_kg`, `typed`, `beersmith`, `Ready_Temp`, etc.).
    Returns the list of keys added (empty when nothing changed). Never raises."""
    if not isinstance(basic, dict):
        return []
    numbers = basic.get("mash_numbers")
    if not isinstance(numbers, dict) or numbers.get("infuse_temp_c") is None:
        return []
    missing = [key for key in BACKFILL_MASH_KEYS if key not in numbers or numbers.get(key) is None]
    if not missing:
        return []
    rel = basic.get("source_xml")
    if not isinstance(rel, str) or not rel.strip():
        return []
    config_folder = getattr(cbpi, "config_folder", None)
    if config_folder is None or not callable(getattr(config_folder, "get_file_path", None)):
        return []
    try:
        from cbpi.controller.upload_controller import UploadController

        root_dir = os.path.realpath(config_folder.get_file_path(""))
        xml_path = os.path.realpath(os.path.join(root_dir, rel))
        if os.path.commonpath([root_dir, xml_path]) != root_dir or not os.path.isfile(xml_path):
            return []
        if os.path.getsize(xml_path) > UploadController.KEPT_XML_MAX_BYTES:
            return []
        with open(xml_path, "rb") as fh:
            content = fh.read()
        root = UploadController._xml_root(content)
        recipe = _select_sidecar_recipe(root, basic)
        if recipe is None:
            return []
        upload = getattr(cbpi, "upload", None)
        if upload is None or not callable(getattr(upload, "getMashNumbers", None)):
            upload = UploadController.__new__(UploadController)
        parsed = upload.getMashNumbers(recipe)
        if not isinstance(parsed, dict):
            return []
        added = []
        for key in missing:
            if key in parsed and parsed[key] is not None:
                numbers[key] = parsed[key]
                added.append(key)
        if added:
            logger.info("Mash numbers backfilled (%s) for %s from %s",
                        ", ".join(added), basic.get("name") or "(unnamed)", rel)
        return added
    except Exception as e:  # noqa: BLE001 - recipe loads or starts all the same
        logger.warning("Could not backfill mash numbers for %s from %s: %s",
                       basic.get("name") or "(unnamed)", rel, e)
        return []


def fix_book_mash_numbers(cbpi):
    """Once, at startup: merge-only backfill of missing `rest_c` and `equip_adjust` into Recipe Book recipes that have
    a kept BeerXML sidecar (`source_xml`) on disk.

    Never overwrites existing values or brewer edits. Keeps a backup of the Recipe Book first only when at least one
    recipe file changes; recipes without a sidecar XML are untouched. Records completion in `RECORD_MASH_NUMBERS`.
    Returns the record dict, or None if already done or failed. Never raises."""
    try:
        record_path = cbpi.config_folder.get_file_path(RECORD_MASH_NUMBERS)
        if os.path.exists(record_path):
            return None
        book, bad = _book(cbpi)
        record = {"version": RECORD_MASH_NUMBERS_VERSION,
                  "done_at": datetime.datetime.now().isoformat(timespec="seconds"), "backup": None,
                  "updated": [], "unreadable": bad}
        change = []
        for file_id, entry, modified, path in book:
            fixed = copy.deepcopy(entry)
            added = backfill_basic_mash_numbers(cbpi, fixed.get("basic"))
            if added:
                change.append((modified, file_id, fixed, path, added))
        if change:
            record["backup"] = _backup(cbpi, BACKUP_MASH_NUMBERS)
            logger.info("Recipe Book: copied to %s before backfilling mash numbers in %d recipe(s)",
                        record["backup"], len(change))
            for modified, file_id, fixed, path, added in sorted(change, key=lambda c: c[0]):
                atomic_write_text(path, yaml.dump(fixed, indent=4, sort_keys=True))
                try:
                    os.utime(path, (modified + KEPT_LATER, modified + KEPT_LATER))
                except OSError as e:
                    logger.warning("Recipe Book: %s keeps today's time: %s", file_id, e)
                name = (fixed.get("basic") or {}).get("name") if isinstance(fixed.get("basic"), dict) else None
                record["updated"].append({"file": file_id, "name": name, "added": added})
        atomic_write_text(record_path, json.dumps(record, indent=4, sort_keys=True))
        logger.info("Recipe Book mash-numbers backfill checked once: %d recipe(s) updated, %d unreadable",
                    len(record["updated"]), len(bad))
        return record
    except Exception as e:  # noqa: BLE001 - CraftBeerPi starts all the same; tried again at next start
        logger.exception("Recipe Book: could not backfill mash numbers: %s", e)
        return None
