import asyncio
import logging
import math
from collections.abc import Mapping

from cbpi.api import clock, kettle_measures, kettle_probes, presence
from cbpi.api.dataclasses import Kettle, Props
from cbpi.controller import kettle_file
from cbpi.controller.basic_controller2 import BasicController
from tabulate import tabulate


class KettleController(BasicController):

    def __init__(self, cbpi):
        super(KettleController, self).__init__(cbpi, Kettle, "kettle.json")
        self.update_key = "kettleupdate"
        self.autostart = False
        self._change_sweep = None

    async def init(self):
        await super().init()
        # Started last of the controllers, so the switches are loaded too.
        self._change_sweep = asyncio.create_task(self._sweep_changes())

    async def shutdown(self, app=None):
        if self._change_sweep is not None:
            self._change_sweep.cancel()
            self._change_sweep = None
        await super().shutdown(app)

    async def _sweep_changes(self):
        # Brewing time, so a simulator at any speed logs a change within one
        # brewing second of it.
        while True:
            await clock.sleep(1)
            try:
                self.log_changes()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - telemetry never breaks control
                logging.debug("Could not log what changed: %s", e)

    def log_changes(self):
        """Log each kettle's target and AUTO, and each switch's level, where
        they differ from what was last logged (LogController.log_change), for
        the brew-day screen's graphs.

        Each brewing second, from what the controllers hold, so that what
        changes them by any path reaches the logs. The steps set a kettle's
        target directly, not through set_target_temp, so logging only there
        would miss the target a recipe sets, and a graph loaded mid-recipe would
        draw the last one set by hand. And the first look after a start-up logs
        every kettle's AUTO and every switch as they are then, off: otherwise
        nothing logs them going off at a restart or a power cut, and the target
        and the element's level drawn from before it would run on through it.
        """
        log = getattr(self.cbpi, "log", None)
        if log is None or not hasattr(log, "log_change"):
            return
        for item in list(self.data):
            try:
                target = float(item.target_temp)
            except (TypeError, ValueError):
                target = None
            if target is not None and math.isfinite(target):
                log.log_change("{}.target".format(item.id), target)
            self._log_auto(item.id)
        actors = getattr(self.cbpi, "actor", None)
        log_out = getattr(actors, "_log_out", None)
        if callable(log_out):
            for actor in list(getattr(actors, "data", None) or []):
                log_out(actor)

    def create(self, data):
        return Kettle(
            data.get("id"),
            data.get("name"),
            type=data.get("type"),
            props=Props(data.get("props", {})),
            sensor=data.get("sensor"),
            heater=data.get("heater"),
            agitator=data.get("agitator"),
            target_temp=data.get("target_temp", 0),
            props_by_type=self._stored_settings(data.get("props_by_type")),
            **self.measures(data),
            **self.probes(data, sensor=data.get("sensor")),
        )

    @staticmethod
    def measures(data, kept=None):
        """{field: value} of the kettle measurements (kettle_measures.FIELDS) in `data`, as kettle.json keeps them
        (kettle_measures.stored). One `data` doesn't have is the kettle `kept`'s, or blank: a kettle saved by a page
        that doesn't know them keeps its own. Never raises: an odd value is kept as given, or blank."""
        data = data if isinstance(data, Mapping) else {}
        return {
            field: kettle_measures.stored(field, data[field]) if field in data else getattr(kept, field, None)
            for field in kettle_measures.FIELDS
        }

    @staticmethod
    def probes(data, kept=None, sensor=None):
        """{field: value} of where the kettle's own probe sits and its info-only probe (kettle_probes.FIELDS) in
        `data`, as kettle.json keeps them (kettle_probes.stored). One `data` doesn't have is the kettle `kept`'s, or
        blank, as measures() does. An info-only probe that is `sensor`, the kettle's own probe, is dropped: one probe
        can't be both, and the kettle's own is the one its logic reads. A request that sets both to the same probe is
        refused before this (kettle_probes.refused); this is a page that doesn't know info_sensor choosing the info
        probe as the kettle's own, or a hand-edited kettle.json. Never raises."""
        data = data if isinstance(data, Mapping) else {}
        found = {
            field: kettle_probes.stored(field, data[field]) if field in data else getattr(kept, field, None)
            for field in kettle_probes.FIELDS
        }
        if found["info_sensor"] and found["info_sensor"] == sensor:
            logging.info("Kettle %s: %s is its own probe now, so it has no info-only probe",
                         getattr(kept, "name", None) or data.get("name") or "", sensor)
            found["info_sensor"] = None
        return found

    async def save_measures(self, id, data):
        """Save only what kettle `id` measures, where its probe sits and its info-only probe, from `data` (PUT
        /kettle/{id}/vessel): each field it has, as measures() and probes() keep it; one it leaves out stays. Nothing
        else about the kettle changes, and its logic is neither stopped nor started, unlike update(): AUTO goes on
        heating as it was, so a pot's size can be put right mid-brew, and an info-only probe chosen, as nothing in
        control reads it. Saved and sent to every page. -> the kettle, or None for an unknown id."""
        item = self.find_by_id(id)
        if item is None:
            return None
        for field, value in self.measures(data, kept=item).items():
            setattr(item, field, value)
        for field, value in self.probes(data, kept=item, sensor=item.sensor).items():
            setattr(item, field, value)
        await self.save()
        return item

    @staticmethod
    def _stored_settings(value):
        """{logic name: settings} as read from kettle.json, or {} if unusable.

        An older kettle.json has no such key, and a hand-edited
        one may hold anything. Neither may stop the kettle loading.
        """
        if not isinstance(value, dict):
            return {}
        return {
            str(logic): dict(settings)
            for logic, settings in value.items()
            if isinstance(settings, dict)
        }

    async def update(self, item):
        """Save an edited kettle, keeping each logic's settings to itself.

        A kettle's props are its logic's configuration, and two logics can
        declare settings of the same name that mean different things: an HLT
        switched from PID_HERMS to PIDBoil that kept every PID_HERMS setting
        would have PIDBoil read PID_HERMS's P 2 / I 0.005 - the mash loop's
        gains, in degrees of HLT offset - as gains for the element, wind its
        integral up during the heat-up, and still be asking for 90% at a 152 F
        target.

        So when the logic changes, the old logic's settings are put aside in
        props_by_type, where switching back finds them, and a brewer whose new
        logic arrives still holding the old logic's values is told which ones.
        The new settings themselves are saved as sent: whether a value was kept
        on purpose is the brewer's call, and the interface starts a logic
        from its own settings rather than another's.
        """
        old = self.find_by_id(item.id)
        if old is not None:
            try:
                item.props_by_type = self._settings_by_logic(old, item)
                self._warn_if_settings_carried_over(old, item)
            except Exception as e:  # noqa: BLE001 - an edit must never fail on this
                logging.warning("Kettle %s: could not keep logic settings: %s", item.id, e)
        return await super().update(item)

    @staticmethod
    def _settings_by_logic(old, item):
        kept = KettleController._stored_settings(getattr(old, "props_by_type", None))
        if old.type and item.type != old.type:
            kept[old.type] = old.props.to_dict()
        # The active logic's settings live in props; a stale copy here would be
        # what switching away and back restored instead of the latest.
        kept.pop(item.type, None)
        return kept

    def _warn_if_settings_carried_over(self, old, item):
        """Tell the brewer when the new logic arrived holding the old one's settings.

        The signature is settings only the OLD logic declares still being in
        the new save - HLT_P arriving with PIDBoil - which happens only when
        the old set was carried over wholesale: an interface from before
        props_by_type, or an API client. The interface starts a logic
        from its own settings, so re-entering a value that happens to equal
        the old one (D 0, Max_Output 100) does not trip this. A warning that
        fires on correct input is one the brewer learns to ignore.
        """
        if not old.type or not item.type or item.type == old.type:
            return
        new_labels = self._declared(item.type)
        old_only = set(self._declared(old.type)) - set(new_labels)
        before, after = old.props.to_dict(), item.props.to_dict()
        if not any(label in after for label in old_only):
            return
        carried = [
            label for label in new_labels
            if label in before and label in after
            and before[label] not in (None, "") and after[label] == before[label]
        ]
        if not carried:
            return
        message = (
            "'{}' changed from {} to {} still holding {}'s settings: {}. The "
            "same setting can mean something else in {} - check them before "
            "starting it.".format(
                getattr(item, "name", item.id), old.type, item.type, old.type,
                ", ".join("{} {}".format(label, after[label]) for label in carried),
                item.type,
            )
        )
        logging.warning("Kettle: %s", message)
        try:
            from cbpi.api.dataclasses import NotificationType

            self.cbpi.notify("Logic changed", message, NotificationType.WARNING)
        except Exception:  # noqa: BLE001
            self.cbpi.notify("Logic changed", message)

    def _declared(self, logic):
        """The setting names a registered logic declares, in its own order."""
        labels = []
        for p in (self.types.get(logic) or {}).get("properties") or []:
            label = p.get("label") if isinstance(p, dict) else None
            if label and label not in labels:
                labels.append(label)
        return labels

    def get_types(self):
        """The kettle logics as BasicController gives them, each with its
        blank_defaults: what it uses for each setting left empty, in the
        configured temperature unit (CBPiKettleLogic.blank_defaults)."""
        result = super().get_types()
        unit = self.temp_unit()
        for name, entry in result.items():
            entry["blank_defaults"] = self.blank_defaults(name, unit)
        return result

    def temp_unit(self):
        """The configured temperature unit: "F", or "C" for anything else."""
        try:
            unit = self.cbpi.config.get("TEMP_UNIT", "C")
        except Exception:  # noqa: BLE001 - a unit is always given
            unit = "C"
        return "F" if str(unit or "").strip().upper() == "F" else "C"

    def blank_defaults(self, logic, unit=None):
        """{setting label: value}: what the registered logic `logic` uses for
        each setting left empty, in `unit`, the configured one if not given.

        {} for a logic that says nothing, and for one whose blank_defaults()
        raises or gives something other than settings and values: one plugin's
        mistake mustn't cost the other logics their types. An entry that can't
        be used is left out (kettle_file.usable_blank_defaults): a setting the
        logic doesn't declare, a link, a value that isn't a finite number, text
        or true/false, or one its own setting rules out. Each such mistake is
        logged once.
        """
        registered = (self.types or {}).get(logic) if logic else None
        hook = getattr((registered or {}).get("class"), "blank_defaults", None)
        if not callable(hook):
            return {}
        try:
            given = hook(self.temp_unit() if unit is None else unit)
        except Exception as e:  # noqa: BLE001 - one plugin's mistake stays its own
            self._blank_defaults_mistake(logic, "raised {}: {}, so it counts as none".format(type(e).__name__, e))
            return {}
        if not isinstance(given, Mapping):
            self._blank_defaults_mistake(
                logic, "gave {}, not settings and values, so it counts as none".format(type(given).__name__))
            return {}
        usable, unusable = kettle_file.usable_blank_defaults(given, kettle_file.declared(self.types, logic))
        for label, value, why in unusable:
            self._blank_defaults_mistake(logic, "gave {!r} for {!r}, which {}, so it is left out".format(
                value, label, why))
        return usable

    def _blank_defaults_mistake(self, logic, what):
        """Log a plugin's blank_defaults() mistake once, not at every page load."""
        logged = self.__dict__.setdefault("_blank_defaults_logged", set())
        # Bounded, so a mistake worded differently each time can't grow it without end.
        if (logic, what) in logged or len(logged) >= 1000:
            return
        logged.add((logic, what))
        logging.warning("Kettle logic %s: blank_defaults() %s.", logic, what)

    async def start(self, id, preset=None):
        # Two kettle logics driving one heater fight each other.
        #
        # On a HERMS it is normal and correct for two kettles to name the same
        # heating element: the HLT element heats the mash through a coil, so the
        # HLT and the mash tun genuinely share it. What is not correct is for
        # both logics to be RUNNING at once. PID_HERMS drives that element from
        # the mash temperature while PIDBoil or Hysteresis drives it from the
        # HLT's own target, and every second one of them undoes the other.
        #
        # The dangerous direction is specific: the HLT logic holds its own
        # setpoint, which may be left over from an earlier step, so it can hold
        # the element on while the cascade is trying to ease it off - and the
        # mash overshoots.
        #
        # Auto-handoff: stop any other running kettle logic on the same heater
        # before starting this one, and tell the brewer clearly. Wrapped in
        # try/except so a failure stopping or checking can never stop the
        # requested kettle from starting.
        try:
            await self._stop_shared_heaters(id)
        except Exception as e:  # noqa: BLE001
            logging.debug("shared-heater handoff skipped: %s", e)
        # The brewer switching the mash tun's AUTO on himself (POST /kettle/{id}/on or /toggle): he is there, and
        # says the strike water is in it, so its wort pump may run (StepController.strike_move_refuses). A step or
        # a plugin switching it on says nothing of the sort.
        if presence.pressed() == "auto":
            stepper = getattr(self.cbpi, "step", None)
            confirm = getattr(stepper, "confirm_strike_moved", None)
            roles = getattr(stepper, "_kettle_roles", None)
            try:
                mt = roles().get("mt") if callable(roles) else None
                if callable(confirm) and mt is not None and mt.id == id:
                    await confirm("auto")
            except Exception as e:  # noqa: BLE001
                logging.warning("Could not note the mash tun's AUTO pressed: %s", e)
        await super().start(id, preset=preset)
        self._log_auto(id)
        # Tell every page, as stop() and toggle() do. Started through here -
        # POST /kettle/{id}/on, which the brew-day screen's AUTO sends, or a
        # step starting its kettle - every open page would otherwise go on
        # showing the kettle in MANUAL while its logic ran: a tap on its element
        # would switch it off, and the logic the screen did not show would
        # switch it straight back on. The logic is running by now, so
        # a failure to tell the pages is logged, never the reason a start
        # fails: the screen would say DID NOT START for a kettle that did.
        try:
            await self.push_udpate()
        except Exception as e:  # noqa: BLE001
            logging.warning("Kettle %s started, but the pages could not be told: %s", id, e)

    async def _stop_shared_heaters(self, id):
        item = self.find_by_id(id)
        heater = getattr(item, "heater", None)
        if not heater:
            return
        clashes = []
        for other in self.data:
            if other.id == item.id or getattr(other, "heater", None) != heater:
                continue
            instance = getattr(other, "instance", None)
            if instance is not None and getattr(instance, "running", False):
                clashes.append(other)
        if not clashes:
            return

        stopped, failed = [], []
        for other in clashes:
            try:
                await self.stop(other.id)
            except Exception as e:  # noqa: BLE001
                logging.error(
                    "Kettle: could not stop '%s' on shared heater: %s",
                    getattr(other, "name", other.id), e,
                )
            instance = getattr(other, "instance", None)
            if instance is not None and getattr(instance, "running", False):
                failed.append(other)
            else:
                stopped.append(other)

        starting = getattr(item, "name", id)
        if stopped:
            names = ", ".join("'{}'".format(getattr(k, "name", k.id)) for k in stopped)
            verb = "was" if len(stopped) == 1 else "were"
            message = (
                "{} AUTO {} stopped because '{}' shares the same heater."
                .format(names, verb, starting)
            )
            logging.info("Kettle: %s", message)
            try:
                from cbpi.api.dataclasses import NotificationType

                self.cbpi.notify("Shared heater", message, NotificationType.INFO)
            except Exception:  # noqa: BLE001
                self.cbpi.notify("Shared heater", message)

        if failed:
            names = ", ".join("'{}'".format(getattr(k, "name", k.id)) for k in failed)
            message = (
                "Could not stop {} AUTO before starting '{}' on the same "
                "heater. Stop whichever one you do not want controlling it."
                .format(names, starting)
            )
            logging.warning("Kettle: %s", message)
            try:
                from cbpi.api.dataclasses import NotificationType

                self.cbpi.notify("Shared heater", message, NotificationType.WARNING)
            except Exception:  # noqa: BLE001
                self.cbpi.notify("Shared heater", message)

    async def toggle(self, id):

        try:
            item = self.find_by_id(id)

            if item.instance is None or item.instance.state == False:
                await self.start(id)
            else:
                await item.instance.stop()
                self._log_auto(id)
            await self.push_udpate()
        except Exception as e:
            logging.error("Failed to switch on KettleLogic {} {}".format(id, e))

    def _log_auto(self, id):
        """Whether the kettle's AUTO is on, 1 or 0, for the brew-day screen's graphs: they draw the target only
        while AUTO holds it. Logged when it changes (LogController.log_change)."""
        try:
            item = self.find_by_id(id)
            on = item is not None and item.instance is not None and bool(getattr(item.instance, "state", False))
            self.cbpi.log.log_change("{}.auto".format(id), 1 if on else 0)
        except Exception as e:  # noqa: BLE001 - telemetry never breaks control
            logging.debug("Could not log kettle %s's AUTO: %s", id, e)

    async def set_target_temp(self, id, target_temp):
        try:
            item = self.find_by_id(id)
            item.target_temp = target_temp
            try:
                # For the brew-day screen's graphs (LogController.log_change).
                self.cbpi.log.log_change("{}.target".format(id), float(target_temp))
            except Exception as e:  # noqa: BLE001 - telemetry never breaks control
                logging.debug("Could not log kettle %s's target: %s", id, e)
            await self.save()
        except Exception as e:
            logging.error("Failed to set Target Temp {} {}".format(id, e))

    async def stop(self, id):
        try:
            logging.info("Stop Kettle {}".format(id))
            item = self.find_by_id(id)
            if item.instance:
                await item.instance.stop()
            self._log_auto(id)
            await self.push_udpate()
        except Exception as e:
            logging.error("Failed to switch off KettleLogic {} {}".format(id, e))

    #: What a step tells a running logic about its vessel (MashInStep): carried
    #: to the logic started again across a clock reset (restart_after_clock_reset),
    #: as a step starting one hands them over (start's preset).
    CARRIED = ("grain_present", "pump_hold")

    def clock_moved(self, seconds):
        """The brewing clock's now() has just jumped by `seconds` (CraftBeerPi.
        brewing_clock). A running logic that keeps times on now() moves them
        itself in its clock_moved(seconds), and runs on. One without it can't
        be told: a PID whose last sample is a time ahead of the clock waits for
        the clock to catch up before it samples again, holding its output
        meanwhile. Returns the ids of the running ones without it, for
        restart_after_clock_reset. Never raises."""
        restart = []
        for item in list(self.data):
            instance = getattr(item, "instance", None)
            if instance is None or not getattr(instance, "state", False):
                continue
            moved = getattr(instance, "clock_moved", None)
            if not callable(moved):
                restart.append(item.id)
                continue
            try:
                moved(seconds)
            except Exception as e:  # noqa: BLE001 - started again instead
                logging.warning("Kettle %s's logic could not move its times with the clock, so it starts again: %s",
                                getattr(item, "name", item.id), e)
                restart.append(item.id)
        return restart

    async def restart_after_clock_reset(self, ids):
        """Stop each of these kettles' logics and start a new one, as AUTO off
        and on would, so it starts with no time from before the clock was reset.
        What a step told the old one about the vessel (CARRIED) the new one has
        from its first moment. Returns the ids started again."""
        started = []
        for kettle_id in ids:
            item = self.find_by_id(kettle_id)
            instance = getattr(item, "instance", None) if item is not None else None
            if instance is None or not getattr(instance, "state", False):
                continue
            preset = {name: getattr(instance, name) for name in self.CARRIED if hasattr(instance, name)}
            logging.info("Kettle %s's logic starts again: the brewing clock was reset", getattr(item, "name", kettle_id))
            await self.stop(kettle_id)
            await self.start(kettle_id, preset=preset or None)
            started.append(kettle_id)
        return started

    # A kettle's settings as a file of its own (kettle_file): the Hardware
    # page's "Save to file..." and "Load from file...".

    def _things(self):
        """What a kettle's links can name: {kind: [(id, name), ...]}."""
        def pairs(controller):
            return [
                (item.id, str(getattr(item, "name", "") or ""))
                for item in (getattr(controller, "data", None) or [])
                if getattr(item, "id", None)
            ]

        return {
            "sensor": pairs(getattr(self.cbpi, "sensor", None)),
            "actor": pairs(getattr(self.cbpi, "actor", None)),
            "kettle": pairs(self),
            "fermenter": pairs(getattr(self.cbpi, "fermenter", None)),
        }

    def settings_file(self, id):
        """(file name, contents) of kettle `id`'s settings file. NoSuchKettle if there is none."""
        item = self.find_by_id(id)
        if item is None:
            raise kettle_file.NoSuchKettle(id)
        version = getattr(self.cbpi, "version", None)
        if not version:
            from cbpi import __version__ as version
        data = kettle_file.export(item, self.types, self._things(), version)
        return kettle_file.file_name(item.name), data

    @staticmethod
    def auto_on(item):
        """Whether the kettle's AUTO is on: its logic started, or its loop still running."""
        instance = getattr(item, "instance", None)
        if instance is None:
            return False
        task = getattr(instance, "task", None)
        return bool(getattr(instance, "state", False)) or (task is not None and not task.done())

    @staticmethod
    def _auto_refusal(item):
        return (
            "{}'s AUTO is running. Loading settings into a running controller isn't safe, so switch "
            "AUTO off first.".format(getattr(item, "name", None) or "This kettle")
        )

    def _plan(self, item, text, fill):
        data = kettle_file.parse(text)
        defaults = self.blank_defaults(data["logic"])
        return data, defaults, kettle_file.plan(item, data, self.types, self._things(), defaults, fill)

    def preview_file(self, id, text, fill=False):
        """What loading the file `text` into kettle `id` would change - into a new
        kettle when `id` is None - as kettle_file.plan() works it out, plus whether
        the kettle's AUTO is on and so stops it being loaded now. Changes nothing.

        `fill`: fill in each setting loading would leave empty with what the
        logic uses for it (blank_defaults()), rather than leave it empty.

        NoSuchKettle for an unknown id; KettleFileError, saying why, for a file
        that can't be loaded.
        """
        item = None
        if id is not None:
            item = self.find_by_id(id)
            if item is None:
                raise kettle_file.NoSuchKettle(id)
        _data, _defaults, result = self._plan(item, text, fill)
        result["auto"] = item is not None and self.auto_on(item)
        result["blocked"] = self._auto_refusal(item) if result["auto"] else None
        return result

    async def load_file(self, id, text, token, fill=False):
        """Load the file `text` into kettle `id`, doing what preview_file(id, text,
        fill) showed. `token` is that preview's: the kettle must be as the preview
        found it. -> (the kettle, the plan).

        Refused (KettleFileRefused, saying why) while the kettle's AUTO is on -
        the logic would go on running on settings that were changing under it -
        or if the kettle has changed since the preview. A KettleFileError for a
        token from a preview made the other way about filling in. A plan that
        changes nothing changes nothing.
        """
        item = self.find_by_id(id)
        if item is None:
            raise kettle_file.NoSuchKettle(id)
        data, defaults, result = self._plan(item, text, fill)
        # Checked here, with nothing awaited between the check and update(),
        # so AUTO can't be switched on in between.
        if self.auto_on(item):
            raise kettle_file.KettleFileRefused(self._auto_refusal(item), "auto")
        if token != result["token"]:
            other = kettle_file.plan(item, data, self.types, self._things(), defaults, not fill)
            if token == other["token"]:
                raise kettle_file.KettleFileError(
                    "These changes were worked out {} the logic's own values filled in. Load the file the same "
                    "way, {}.".format("with" if not fill else "without", "with fill=1" if not fill else "without fill")
                )
            raise kettle_file.KettleFileRefused(
                "{} has changed since this file's changes were worked out - on another screen, perhaps. "
                "Look at the changes again before loading.".format(item.name or "This kettle"),
                "changed",
            )
        if not result["changes"]:
            return item, result
        after = result["after"]
        logging.info(
            "Kettle %s: loading %d changes from a settings file saved from %s",
            item.name, result["changes"], result["file"]["kettle"],
        )
        loaded = await self.update(Kettle(
            id=item.id,
            name=item.name,
            type=after["type"],
            props=Props(after["props"]),
            sensor=after["sensor"],
            heater=after["heater"],
            agitator=after["agitator"],
            target_temp=item.target_temp,
            props_by_type=dict(getattr(item, "props_by_type", None) or {}),
            **self.measures(after.get("measurements"), kept=item),
            **self.probes({}, kept=item, sensor=after["sensor"]),
        ))
        return loaded, result
