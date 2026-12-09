import asyncio
import inspect
import logging
from abc import ABCMeta

from cbpi.api.base import CBPiBase
from cbpi.api.extension import CBPiExtension


class CBPiKettleLogic(CBPiBase, metaclass=ABCMeta):
    """A kettle's AUTO: what drives its element, and its agitator, toward its target.

    A logic may define clock_moved(self, seconds): told, while it runs, that the
    brewing clock's now() has just jumped by `seconds` - on a simulator whose
    speed changed, which takes the clock back to the computer's time
    (CraftBeerPi.brewing_clock; never on a rig). It moves whatever it keeps on
    now() by as much, and runs on. A running logic without it is stopped and
    started again instead, as AUTO off and on would (KettleController.
    restart_after_clock_reset): kept times on a clock that went back would hold
    a PID's output until the clock caught up.
    """

    def __init__(self, cbpi, id, props):
        self.cbpi = cbpi
        self.id = id
        self.props = props
        self.state = False
        self.running = False

    def init(self):
        pass

    @classmethod
    def blank_defaults(cls, unit):
        """What this logic uses for each of its settings left empty, in `unit`:
        {setting label: value}.

        A setting can be left empty, and the logic then uses a value of its
        own. A setting's declared default_value is only what a new kettle form
        starts with: it can be missing, or wrong, and it can't follow the
        temperature unit. This says what an empty setting really becomes, so
        the kettle form and a settings file can show it, and fill it in, before
        the kettle is saved.

        - `unit` is the configured temperature unit, "C" or "F". A value that
          depends on it is given in it.
        - One entry for each declared setting whose empty value the logic
          replaces with a value of its own: that value, exactly as the logic
          uses it - a number, or one of a choice's options. Read it from the
          same table or function the logic itself reads when it runs, so the
          two can't drift apart.
        - Left out: a setting whose empty value means something other than a
          value - "use another setting", "find it another way", "leave
          something as it is" - because filling it in would change what the
          logic does; a setting whose value depends on another setting, not
          only on the unit; and links to a sensor, actor, kettle or fermenter.
        - Values are finite numbers, text or true/false, so they can be sent
          as JSON.
        - It is asked on the class, with no kettle and no running logic, so
          it must not touch CraftBeerPi. It shouldn't raise.

        KettleController.get_types() sends it with each logic, in the
        configured unit. An entry it can't use is left out, and a hook that
        raises counts as {}.

        This one knows nothing about the settings: {}.
        """
        return {}

    async def on_start(self):
        pass

    async def actor_on(self, id, power=100, output=None):
        """CBPiBase.actor_on, unless this is the mash tun's AUTO and the brewer hasn't said the strike water is in it:
        then its wort pump and the heat it sends through the coil stay off, and he is told
        (StepController.strike_move_refuses). And a pump - any kettle's agitator - starts only once the brewer has
        started it: until then it stays off, and he is asked for it (StepController.may_start_pump)."""
        stepper = getattr(self.cbpi, "step", None)
        refuses = getattr(stepper, "strike_move_refuses", None)
        if inspect.iscoroutinefunction(refuses):
            try:
                if await refuses(id, logic_kettle=self.id) is True:
                    return
            except Exception as e:  # noqa: BLE001 - not knowing is no permission
                logging.getLogger(type(self).__name__).warning(
                    "Could not tell whether %s may switch %s on, so it stays off: %s", self.id, id, e)
                return
        may_start = getattr(stepper, "may_start_pump", None)
        if inspect.iscoroutinefunction(may_start) and await may_start(id, quiet=True) is not True:
            return
        await super().actor_on(id, power, output)

    async def on_stop(self):
        pass

    async def run(self):
        pass

    async def _run(self):
        crashed = None
        try:
            await self.on_start()
            self.cancel_reason = await self.run()
        except asyncio.CancelledError:
            pass
        except Exception as e:  # noqa: BLE001
            crashed = e
            logging.getLogger(type(self).__name__).exception(
                "Kettle logic %s crashed: %s", self.id, e
            )
        finally:
            self.running = False
            self.state = False
            try:
                await self.on_stop()
            except Exception as e:  # noqa: BLE001
                logging.getLogger(type(self).__name__).exception(
                    "Kettle logic %s on_stop failed: %s", self.id, e
                )
            if crashed is not None:
                await self._after_crash(crashed)

    def _withdraw_pump_ask(self, kettle=None):
        """Take down any pending prompt asking the brewer to start this kettle's pump."""
        withdraw = getattr(getattr(self.cbpi, "step", None), "withdraw_pump_ask", None)
        if kettle is None:
            try:
                kettle = self.cbpi.kettle.find_by_id(self.id)
            except Exception:  # noqa: BLE001
                kettle = None
        if callable(withdraw) and getattr(kettle, "agitator", None):
            try:
                withdraw(kettle.agitator)
            except Exception as e:  # noqa: BLE001
                logging.getLogger(type(self).__name__).warning(
                    "Kettle logic %s could not withdraw pump ask: %s", self.id, e
                )

    async def _after_crash(self, error):
        """De-energize the kettle, drop AUTO, and alert the brewer after an unhandled error."""
        log = logging.getLogger(type(self).__name__)
        kettle = None
        try:
            kettle = self.cbpi.kettle.find_by_id(self.id)
        except Exception as e:  # noqa: BLE001
            log.warning("Kettle logic %s could not look up kettle after crash: %s", self.id, e)

        heater = getattr(kettle, "heater", None)
        if heater:
            try:
                await self.actor_off(heater)
            except Exception as e:  # noqa: BLE001
                log.error(
                    "Kettle logic %s could not switch heater %s off after crash: %s",
                    self.id, heater, e,
                )

        self._withdraw_pump_ask(kettle)

        kettle_name = getattr(kettle, "name", None) or self.id
        try:
            from cbpi.api.dataclasses import NotificationType

            self.cbpi.notify(
                "{} AUTO stopped".format(kettle_name),
                "{} control logic crashed ({}: {}). AUTO was stopped and the heater was switched off.".format(
                    kettle_name, type(error).__name__, error
                ),
                NotificationType.ERROR,
            )
        except Exception as e:  # noqa: BLE001
            log.warning("Kettle logic %s could not notify after crash: %s", self.id, e)

        kettle_ctrl = getattr(self.cbpi, "kettle", None)
        if kettle_ctrl is not None:
            log_auto = getattr(kettle_ctrl, "_log_auto", None)
            if callable(log_auto):
                try:
                    log_auto(self.id)
                except Exception as e:  # noqa: BLE001
                    log.warning("Kettle logic %s could not log AUTO off after crash: %s", self.id, e)
            push = getattr(kettle_ctrl, "push_udpate", None)
            if callable(push):
                try:
                    await push()
                except Exception as e:  # noqa: BLE001
                    log.warning("Kettle logic %s could not push update after crash: %s", self.id, e)

    def get_state(self):
        return dict(running=self.state)

    def log_data(self, series, value):
        """Write a control signal to the log store, under its own series name.

        CBpiActor and CBpiSensor both have log_data(); this is the kettle
        logic's, so a control signal can be recorded and a PID evaluated after
        the fact. The temperature log shows what a logic produced, not the
        duty it asked for - and those two curves are what separate "badly
        tuned" from "undersized element" from "laggy probe", which look alike
        from the temperature alone.

        `series` is appended to this kettle's id, so one logic can record
        several signals - duty, setpoint, and for a cascade an inner pair -
        without colliding with the kettle's own sensor. The resulting name is
        just an id as far as the log store is concerned, so the existing
        rotation, batching, retention and charting all apply with no new
        plumbing: /log/<kettleid>.<series> returns it like any sensor.

        Deliberately not gated here. Whether to log at all is a policy question
        that belongs to the caller, which knows whether the brewer asked for
        it; a base class that silently dropped writes would be worse than one
        that just writes.
        """
        try:
            series_id = "{}.{}".format(self.id, series)
            # Not log_data(): that resolves the id to a registered sensor to
            # get a display name and silently returns when it cannot, so every
            # control write would be dropped without a word.
            self.cbpi.log.log_control_data(series_id, value, series_id)
        except Exception as e:  # noqa: BLE001 - telemetry never breaks control
            logging.getLogger(type(self).__name__).warning(
                "Could not log %s for %s: %s", series, self.id, e
            )

    def pid_logging_enabled(self):
        """Has the brewer asked for control signals to be recorded?

        Read every call rather than cached, so switching it on mid-brew starts
        recording without a restart - which is the point of a knob. It is a
        dictionary lookup against the config cache, not a file read.
        """
        try:
            return str(self.cbpi.config.get("PID_LOGGING", "No")) == "Yes"
        except Exception:  # noqa: BLE001
            return False

    async def start(self):

        self.state = True

    async def stop(self):
        self.running = False
        task = getattr(self, "task", None)
        crashed = False
        if task is not None:
            if not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as e:  # noqa: BLE001
                crashed = True
                logging.getLogger(type(self).__name__).error(
                    "Kettle logic %s failed before stop: %s", self.id, e
                )
        self.state = False
        kettle = None
        try:
            kettle = self.cbpi.kettle.find_by_id(self.id)
        except Exception:  # noqa: BLE001
            kettle = None
        if crashed and getattr(kettle, "heater", None):
            try:
                await self.actor_off(kettle.heater)
            except Exception as e:  # noqa: BLE001
                logging.getLogger(type(self).__name__).error(
                    "Kettle logic %s could not switch heater %s off during stop: %s",
                    self.id, kettle.heater, e,
                )
        # Nothing here wants its kettle's pump any more: a prompt asking for it comes down.
        self._withdraw_pump_ask(kettle)
