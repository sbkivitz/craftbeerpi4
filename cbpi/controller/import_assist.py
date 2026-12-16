"""Recipe import assistant: centralizes step conversions, missing-step fixes, and import advisories.

Every recipe fixer applied during import (or exposed for load-time and Recipe Book maintenance) lives
behind ImportAssist so rules stay in one place, run in a single deterministic order, and report what
they changed:

1. convert_sparge_step: converts a mash step named for sparge/runoff into a SpargeStep on the HLT
   on a HERMS brewery.
2. add_sparge: when a recipe has mash and boil steps without a sparge step:
   - if its own water numbers prove full-volume no-sparge (mash infusion >= boil volume), leaves it
     no-sparge and records an advisory warning so the brewer knows;
   - if its water numbers prove sparge water is needed (mash infusion < boil volume) and
     AddSpargeStep is Yes on a HERMS brewery, inserts a Sparge step on the HLT before Boil Step.
3. add_mash_out: when AddMashOutStep is Yes and no step before the insertion point is already a
   mash-out or at/above mash-out temperature (168 F / 76 C), inserts Mash Out (10 min) on the mash
   tun right before SpargeStep, or right before BoilStep when the recipe has mash steps and no
   SpargeStep.
4. add_strike_water: on a HERMS brewery with AddStrikeWaterStep not No, puts Heat strike water
   (BrewStart on the HLT) first via strike_water_step.for_import.
"""

from dataclasses import dataclass, field
import logging
import math
from types import SimpleNamespace

from cbpi.controller import strike_water_step

logger = logging.getLogger(__name__)

GAL_L = 3.785411784
LB_KG = 0.45359237


def _positive(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) and num > 0 else None


def _format_temp(value):
    num = float(value)
    return str(int(num)) if num.is_integer() else f"{num:.1f}"


@dataclass
class AssistResult:
    """Outcome of running ImportAssist over an imported recipe's steps."""

    steps: list
    strike_step: dict = None
    added_mash_out: bool = False
    added_sparge: bool = False
    converted_sparge: int = 0
    notes: list = field(default_factory=list)
    warnings: list = field(default_factory=list)

    def summary(self):
        return {
            "added_mash_out": self.added_mash_out,
            "added_sparge": self.added_sparge,
            "converted_sparge": self.converted_sparge,
            "added_strike_water": self.strike_step is not None,
            "notes": list(self.notes),
        }


class ImportAssist:
    """Applies recipe fixers and advisories during import, load, and Recipe Book maintenance."""

    MASH_OUT_TEMP = {"C": 76, "F": 168}
    MASH_OUT_MINUTES = 10
    SPARGE_TEMP = {"C": 76, "F": 168}
    SPARGE_MINUTES = 40

    SETTING_MASH_OUT = "AddMashOutStep"
    SETTING_SPARGE = "AddSpargeStep"
    SETTING_STRIKE_WATER = strike_water_step.SETTING

    def __init__(self, cbpi, uploader=None):
        self.cbpi = cbpi
        self.uploader = uploader
        self.last_result = None

    def _setting(self, key, default=None):
        try:
            return self.cbpi.config.get(key, default)
        except Exception:  # noqa: BLE001
            return default

    def _step_types(self):
        up = self.uploader
        mash = (getattr(up, "mash", None) if up is not None else None) or self._setting("steps_mash", "MashStep") or "MashStep"
        mashin = (getattr(up, "mashin", None) if up is not None else None) or self._setting("steps_mashin", "MashInStep") or "MashInStep"
        sparge = (getattr(up, "sparge", None) if up is not None else None) or self._setting("steps_sparge", "SpargeStep") or "SpargeStep"
        boil = (getattr(up, "boil", None) if up is not None else None) or self._setting("steps_boil", "BoilStep") or "BoilStep"
        return mash, mashin, sparge, boil

    def _temp_unit(self):
        up = self.uploader
        raw = getattr(up, "TEMP_UNIT", None) if up is not None else None
        if not raw:
            raw = self._setting("TEMP_UNIT", "C")
        return "F" if str(raw or "C").upper().startswith("F") else "C"

    def _mash_kettle(self):
        up = self.uploader
        kettle = getattr(up, "kettle", None) if up is not None else None
        kettle_id = getattr(up, "id", None) if up is not None else None
        if kettle is None:
            kettle_id = kettle_id or self._setting("MASH_TUN", None)
            if kettle_id is not None:
                try:
                    kettle = self.cbpi.kettle.find_by_id(kettle_id)
                except Exception:  # noqa: BLE001
                    kettle = None
        if kettle_id is None and kettle is not None:
            kettle_id = getattr(kettle, "id", None)
        return kettle_id, kettle

    def _auto_mode(self):
        up = self.uploader
        auto = getattr(up, "AutoMode", None) if up is not None else None
        if auto is not None:
            return auto
        return self._setting("AutoMode", "Yes") or "Yes"

    def _hlt(self, mash_tun_id=None):
        try:
            from cbpi.extension.hltpump import kettle_roles

            hlt = kettle_roles(self.cbpi)["hlt"]
        except Exception:  # noqa: BLE001
            return None
        if hlt is None or (mash_tun_id is not None and hlt.id == mash_tun_id):
            return None
        return hlt

    def _add_mash_out_enabled(self):
        up = self.uploader
        raw = getattr(up, "addmashout", None) if up is not None else None
        if raw is None:
            raw = self._setting(self.SETTING_MASH_OUT, "Yes")
        return str(raw) == "Yes"

    def _add_sparge_enabled(self):
        up = self.uploader
        raw = getattr(up, "addsparge", None) if up is not None else None
        if raw is None:
            raw = self._setting(self.SETTING_SPARGE, "Yes")
        return str(raw) == "Yes"

    def _convert_sparge_one(self, step_string):
        try:
            mash, _, sparge, _ = self._step_types()
            if not isinstance(step_string, dict) or step_string.get("type") != mash or sparge == mash:
                return step_string, False
            from cbpi.controller.step_controller import StepController

            if not StepController._collects_wort(
                    SimpleNamespace(name=step_string.get("name"), type=step_string.get("type"))):
                return step_string, False
            props = step_string.get("props") or {}
            mash_tun = props.get("Kettle")
            hlt = self._hlt(mash_tun)
            if hlt is None:
                return step_string, False
            converted = dict(step_string)
            converted["type"] = sparge
            converted["props"] = {
                "Kettle": hlt.id,
                "Sensor": hlt.sensor,
                "Mash_Tun": mash_tun,
                "Temp": props.get("Temp"),
                "Timer": props.get("Timer"),
                "Notification": "",
            }
            return converted, True
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not make '%s' a sparge step: %s",
                           (step_string or {}).get("name") if isinstance(step_string, dict) else "?", e)
            return step_string, False

    def convert_sparge_step(self, step_string):
        """Convert a mash step named for sparge/runoff into a SpargeStep on the HLT when applicable."""
        converted, _ = self._convert_sparge_one(step_string)
        return converted

    def _sparge_assessment(self, steps, mash_numbers):
        """Inspect a recipe that has mash and boil steps without a sparge step.

        Returns ("full_volume", warning) when water numbers prove no-sparge (infuse >= boil),
        ("needs_sparge", None) when water numbers prove sparge water is needed (infuse < boil),
        or ("unknown", None) when water numbers are absent or a sparge step already exists.
        """
        mash, mashin, sparge, boil = self._step_types()
        from cbpi.controller.step_controller import StepController

        has_sparge = any(
            s.get("type") == sparge or StepController._collects_wort(
                SimpleNamespace(name=s.get("name"), type=s.get("type")))
            for s in steps
        )
        if has_sparge:
            return "has_sparge", None
        boil_at = next((i for i, s in enumerate(steps) if s.get("type") == boil), None)
        if boil_at is None:
            return "no_boil", None
        has_mash = any(s.get("type") in (mash, mashin) for s in steps[:boil_at])
        if not has_mash:
            return "no_mash", None
        if not isinstance(mash_numbers, dict):
            return "unknown", None
        boil_l = _positive(mash_numbers.get("boil_l"))
        infuse_l = _positive(mash_numbers.get("infusions_l")) or _positive(mash_numbers.get("infuse_l"))
        if boil_l is None or infuse_l is None:
            return "unknown", None
        if infuse_l >= boil_l:
            unit = self._temp_unit()
            grain_kg = _positive(mash_numbers.get("grain_kg"))
            if unit == "F":
                vol = f"{infuse_l / GAL_L:.1f} gal"
                ratio = f", {(infuse_l / GAL_L * 4.0) / (grain_kg / LB_KG):.2f} qt/lb" if grain_kg else ""
            else:
                vol = f"{infuse_l:.1f} L"
                ratio = f", {infuse_l / grain_kg:.2f} L/kg" if grain_kg else ""
            warning = (
                "No sparge step in recipe",
                f"This file puts all {vol} into the mash{ratio} (full-volume no-sparge) and has no Sparge step. "
                "Brew no-sparge, or split mash and sparge water and add a Sparge step.",
            )
            return "full_volume", warning
        return "needs_sparge", None

    def add_sparge(self, steps, mash_numbers=None):
        """Add a Sparge step before Boil Step when water numbers prove sparge water is needed.

        Full-volume no-sparge recipes (mash water >= boil volume) are never given a Sparge step;
        an advisory warning is returned instead. Returns (steps, added_bool, warnings_list).
        """
        try:
            state, warning = self._sparge_assessment(steps, mash_numbers)
            if state == "full_volume":
                return steps, False, [warning]
            if state != "needs_sparge" or not self._add_sparge_enabled():
                return steps, False, []
            mash, _, sparge, boil = self._step_types()
            if sparge == mash:
                return steps, False, []
            boil_at = next((i for i, s in enumerate(steps) if s.get("type") == boil), None)
            if boil_at is None:
                return steps, False, []
            mash_tun_id, _ = self._mash_kettle()
            hlt = self._hlt(mash_tun_id)
            if hlt is None:
                return steps, False, []
            unit = self._temp_unit()
            temp = self.SPARGE_TEMP[unit]
            sparge_step = {
                "name": "Sparge",
                "props": {
                    "Kettle": hlt.id,
                    "Sensor": hlt.sensor,
                    "Mash_Tun": mash_tun_id,
                    "Temp": _format_temp(temp),
                    "Timer": str(self.SPARGE_MINUTES),
                    "Notification": "",
                },
                "status_text": "",
                "status": "I",
                "type": sparge,
            }
            logger.info("ImportAssist: added Sparge at %s %s (%s min) before '%s'",
                        temp, unit, self.SPARGE_MINUTES, steps[boil_at].get("name"))
            return steps[:boil_at] + [sparge_step] + steps[boil_at:], True, []
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not evaluate or add Sparge step on import: %s", e)
            return steps, False, []

    def add_mash_out(self, steps):
        """Insert a Mash Out step before SpargeStep (or before BoilStep when no SpargeStep exists).

        Applies when AddMashOutStep is Yes, at least one mash step precedes the insertion point,
        no preceding step is already named for mash-out, and no preceding mash rest is already at
        or above mash-out temperature (168 F / 76 C). Returns the updated step list.
        """
        updated, _ = self._add_mash_out(steps)
        return updated

    def _add_mash_out(self, steps):
        try:
            if not self._add_mash_out_enabled():
                return steps, False
            mash, mashin, sparge, boil = self._step_types()
            from cbpi.controller.step_controller import StepController

            if sparge == mash and any(
                StepController._collects_wort(SimpleNamespace(name=s.get("name"), type=s.get("type")))
                for s in steps
            ):
                return steps, False
            at = None
            if sparge != mash:
                at = next((i for i, s in enumerate(steps) if s.get("type") == sparge), None)
            if at is None:
                at = next((i for i, s in enumerate(steps) if s.get("type") == boil), None)
            if at is None:
                return steps, False
            before = steps[:at]
            if any(StepController._ends_mash(SimpleNamespace(name=s.get("name"))) for s in before):
                return steps, False
            temps = []
            for s in before:
                if s.get("type") in (mash, mashin):
                    try:
                        temps.append(float((s.get("props") or {}).get("Temp")))
                    except (TypeError, ValueError):
                        pass
            unit = self._temp_unit()
            temp = self.MASH_OUT_TEMP[unit]
            if not temps or max(temps) >= temp:
                return steps, False
            kettle_id, kettle = self._mash_kettle()
            mash_out = {
                "name": "Mash Out",
                "props": {
                    "AutoMode": self._auto_mode(),
                    "Kettle": kettle_id,
                    "Sensor": getattr(kettle, "sensor", None) if kettle is not None else None,
                    "Temp": _format_temp(temp),
                    "Timer": str(self.MASH_OUT_MINUTES),
                    "Notification": "",
                },
                "status_text": "",
                "status": "I",
                "type": mash,
            }
            logger.info("ImportAssist: added Mash Out at %s %s (%s min) before '%s'",
                        temp, unit, self.MASH_OUT_MINUTES, steps[at].get("name"))
            return steps[:at] + [mash_out] + steps[at:], True
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not add a Mash Out to the imported recipe: %s", e)
            return steps, False

    def add_strike_water(self, steps, mash_numbers=None, name=""):
        """Put Heat strike water (BrewStart on the HLT) first on a HERMS brewery when enabled."""
        return strike_water_step.for_import(self.cbpi, steps, mash_numbers, name)

    def apply_import(self, steps, mash_numbers=None, name=""):
        """Run every import-time recipe fixer in order and return an AssistResult."""
        current = []
        converted = 0
        for step in steps:
            step, did = self._convert_sparge_one(step)
            if did:
                converted += 1
            current.append(step)

        current, added_sparge, sparge_warnings = self.add_sparge(current, mash_numbers)
        current, added_mash_out = self._add_mash_out(current)
        current, strike = self.add_strike_water(current, mash_numbers, name)

        unit = self._temp_unit()
        notes = []
        if added_mash_out:
            notes.append(f"Added Mash Out ({self.MASH_OUT_TEMP[unit]} °{unit}, {self.MASH_OUT_MINUTES} min).")
        if added_sparge:
            notes.append(f"Added Sparge ({self.SPARGE_TEMP[unit]} °{unit}, {self.SPARGE_MINUTES} min).")
        result = AssistResult(
            steps=current,
            strike_step=strike,
            added_mash_out=added_mash_out,
            added_sparge=added_sparge,
            converted_sparge=converted,
            notes=notes,
            warnings=sparge_warnings,
        )
        self.last_result = result
        return result

    def apply_on_load(self, data):
        """Apply load-time recipe assistance to a brew copy without mutating the Recipe Book."""
        return strike_water_step.for_brew(self.cbpi, data)

    def fix_book_all(self):
        """Run one-time Recipe Book maintenance helpers."""
        return {
            "strike_water": strike_water_step.fix_book(self.cbpi),
            "start_now": strike_water_step.fix_book_start_now(self.cbpi),
            "mash_numbers": strike_water_step.fix_book_mash_numbers(self.cbpi),
        }

    def describe(self):
        """Return active recipe-fixer settings and brewery capabilities."""
        mash, _, sparge, _ = self._step_types()
        mash_tun_id, _ = self._mash_kettle()
        return {
            "add_strike_water": strike_water_step.wanted(self.cbpi),
            "add_mash_out": self._add_mash_out_enabled(),
            "add_sparge": self._add_sparge_enabled(),
            "sparge_step_type": sparge,
            "converts_sparge": sparge != mash and self._hlt(mash_tun_id) is not None,
            "herms": strike_water_step.herms(self.cbpi) is not None,
        }

    def can_convert_to_fly_sparge(self, recipe):
        """Check whether a recipe dict is a full-volume no-sparge mash recipe eligible for 3V fly-sparge conversion.

        Returns (True, info_dict) when eligible, or (False, reason_str) otherwise.
        """
        if not isinstance(recipe, dict):
            return False, "Invalid recipe data."
        steps = recipe.get("steps") or []
        basic = recipe.get("basic") or {}
        mash_numbers = basic.get("mash_numbers") if isinstance(basic, dict) else None
        mash, mashin, sparge, boil = self._step_types()
        mash_tun_id, _ = self._mash_kettle()
        if sparge == mash or self._hlt(mash_tun_id) is None:
            return False, "Fly-sparge conversion requires a HERMS brewery with an HLT and SpargeStep."
        state, _ = self._sparge_assessment(steps, mash_numbers)
        if state == "has_sparge":
            return False, "This recipe already has a Sparge step."
        if state == "no_boil":
            return False, "This recipe has no Boil step."
        if state == "no_mash":
            return False, "This recipe has no mash steps."
        if state != "full_volume":
            return False, "This recipe is not a full-volume no-sparge recipe (mash water is already below boil volume or missing)."
        grain_kg = _positive(mash_numbers.get("grain_kg"))
        if grain_kg is None:
            return False, "This recipe has no grain weight, so mash thickness cannot be calculated."
        boil_l = _positive(mash_numbers.get("boil_l"))
        total_l = _positive(mash_numbers.get("infusions_l")) or _positive(mash_numbers.get("infuse_l"))
        rest_c = _positive(mash_numbers.get("rest_c"))
        if rest_c is None:
            unit = self._temp_unit()
            for s in steps:
                if s.get("type") in (mash, mashin):
                    t_val = _positive((s.get("props") or {}).get("Temp"))
                    if t_val is not None:
                        rest_c = (t_val - 32.0) * 5.0 / 9.0 if unit == "F" else t_val
                        break
        if rest_c is None:
            return False, "This recipe has no mash rest temperature."
        grain_temp_c = _positive(mash_numbers.get("grain_temp_c"))
        if grain_temp_c is None:
            grain_temp_c = 20.0
        return True, {
            "grain_kg": grain_kg,
            "boil_l": boil_l,
            "total_l": total_l,
            "rest_c": rest_c,
            "grain_temp_c": grain_temp_c,
        }

    def convert_to_fly_sparge(self, recipe, *, ratio_qt_lb=None, ratio_l_kg=None, sparge_minutes=None):
        """Convert a full-volume no-sparge recipe dict into a 3-vessel HERMS fly-sparge recipe.

        Splits total mash water into mash infusion (at the requested thickness) + sparge water,
        recomputes the strike temperature for the thicker mash, updates mash_numbers and Heat strike
        water (if present), ensures Mash Out precedes Sparge, and inserts a SpargeStep on the HLT.

        Returns (converted_recipe_dict, summary_dict). Raises ValueError if ineligible or invalid.
        """
        import copy

        ok, info = self.can_convert_to_fly_sparge(recipe)
        if not ok:
            raise ValueError(info)

        # Resolve target mash thickness (default 1.50 qt/lb = 3.1295 L/kg).
        # 1 qt/lb = (GAL_L / 4) / LB_KG L/kg = 2.0863511 L/kg.
        qt_lb_to_l_kg = (GAL_L / 4.0) / LB_KG
        if ratio_l_kg is not None:
            l_per_kg = _positive(ratio_l_kg)
            if l_per_kg is None or not (2.0 <= l_per_kg <= 5.25):
                raise ValueError("Mash thickness must be between 2.0 and 5.25 L/kg.")
            qt_per_lb = l_per_kg / qt_lb_to_l_kg
        else:
            qt_per_lb = 1.5 if ratio_qt_lb is None else _positive(ratio_qt_lb)
            if qt_per_lb is None or not (1.0 <= qt_per_lb <= 2.5):
                raise ValueError("Mash thickness must be between 1.0 and 2.5 qt/lb.")
            l_per_kg = qt_per_lb * qt_lb_to_l_kg

        sp_min = self.SPARGE_MINUTES if sparge_minutes is None else sparge_minutes
        try:
            sp_min = int(sp_min)
        except (TypeError, ValueError):
            raise ValueError("Sparge minutes must be a whole number.")
        if not (5 <= sp_min <= 120):
            raise ValueError("Sparge minutes must be between 5 and 120.")

        grain_kg = info["grain_kg"]
        total_l = info["total_l"]
        rest_c = info["rest_c"]
        grain_temp_c = info["grain_temp_c"]

        mash_l = grain_kg * l_per_kg
        min_sparge_l = 1.0  # need meaningful sparge water to justify a sparge step
        if mash_l >= total_l - min_sparge_l:
            raise ValueError(
                f"At {qt_per_lb:.2f} qt/lb ({l_per_kg:.2f} L/kg), mash water ({mash_l / GAL_L:.1f} gal) "
                f"leaves almost no sparge water from {total_l / GAL_L:.1f} gal total. Choose a thicker ratio."
            )
        sparge_l = total_l - mash_l

        # Standard thermodynamic infusion strike temperature for the thicker mash:
        # T_strike = T_rest + (C_grain / C_water) * (T_rest - T_grain)
        c_grain = grain_kg * 1700.0
        c_water = mash_l * 4186.0
        strike_c = rest_c + (c_grain / c_water) * max(0.0, rest_c - grain_temp_c)
        strike_f = strike_c * 9.0 / 5.0 + 32.0
        unit = self._temp_unit()
        strike_u = round(strike_f if unit == "F" else strike_c, 1)

        out = copy.deepcopy(recipe)
        basic = out.setdefault("basic", {})
        mn = dict(basic.get("mash_numbers") or {})
        mn["infuse_l"] = round(mash_l, 4)
        mn["for_grain_l"] = round(mash_l, 4)
        mn["infusions_l"] = round(mash_l, 4)
        mn["infuse_temp_c"] = round(strike_c, 3)
        mn["rest_c"] = round(rest_c, 4)
        mn["lacks"] = [k for k in (mn.get("lacks") or []) if k != "infuse_temp"]
        mn["converted_from_no_sparge"] = {
            "original_infuse_l": round(total_l, 4),
            "ratio_qt_lb": round(qt_per_lb, 2),
            "ratio_l_kg": round(l_per_kg, 2),
            "sparge_l": round(sparge_l, 4),
        }
        basic["mash_numbers"] = mn

        mash, mashin, sparge, boil = self._step_types()
        mash_tun_id, _ = self._mash_kettle()
        hlt = self._hlt(mash_tun_id)
        steps = list(out.get("steps") or [])

        # Insert SpargeStep right before BoilStep
        boil_at = next(i for i, s in enumerate(steps) if s.get("type") == boil)
        sparge_temp = self.SPARGE_TEMP[unit]
        sparge_step = {
            "name": "Sparge",
            "props": {
                "Kettle": hlt.id,
                "Sensor": hlt.sensor,
                "Mash_Tun": mash_tun_id,
                "Temp": _format_temp(sparge_temp),
                "Timer": str(sp_min),
                "Notification": "",
            },
            "status_text": "",
            "status": "I",
            "type": sparge,
        }
        steps = steps[:boil_at] + [sparge_step] + steps[boil_at:]

        # Ensure Mash Out precedes Sparge if missing
        steps, added_mash_out = self._add_mash_out(steps)

        # Update existing Heat strike water (BrewStart) target & HLT water volume
        hlt_vol = strike_water_step.hlt_water(self.cbpi, mn)
        for s in steps:
            if s.get("type") == strike_water_step.TYPE:
                props = dict(s.get("props") or {})
                props["Ready_Temp"] = strike_u
                if hlt_vol is not None:
                    props["Volume"] = hlt_vol
                    props["Volume_Unit"] = "gal" if unit == "F" else "L"
                s["props"] = props

        out["steps"] = steps
        summary = {
            "mash_l": round(mash_l, 3),
            "sparge_l": round(sparge_l, 3),
            "total_l": round(total_l, 3),
            "mash_gal": round(mash_l / GAL_L, 2),
            "sparge_gal": round(sparge_l / GAL_L, 2),
            "total_gal": round(total_l / GAL_L, 2),
            "ratio_qt_lb": round(qt_per_lb, 2),
            "ratio_l_kg": round(l_per_kg, 2),
            "strike_f": round(strike_f, 1),
            "strike_c": round(strike_c, 1),
            "added_mash_out": bool(added_mash_out),
            "added_sparge": True,
            "sparge_minutes": sp_min,
        }
        return out, summary
