import asyncio
import inspect
import logging
import math
import time
from abc import abstractmethod

import cbpi
from cbpi.api import clock
from cbpi.api import presence
from cbpi.api import readings
from cbpi.api.base import CBPiBase

__all__ = ["StepResult", "StepState", "StepMove", "CBPiStep", "CBPiFermentationStep"]

from enum import Enum

logging.basicConfig(
    format="%(asctime)s,%(msecs)d %(levelname)-8s [%(filename)s:%(lineno)d] %(message)s",
    datefmt="%Y-%m-%d:%H:%M:%S",
    level=logging.INFO,
)


class StepResult(Enum):
    STOP = 1
    NEXT = 2
    DONE = 3
    ERROR = 4


class StepState(Enum):
    INITIAL = "I"
    DONE = "D"
    ACTIVE = "A"
    ERROR = "E"
    STOP = "S"


class StepMove(Enum):
    UP = -1
    DOWN = 1


class _TargetArrival:
    """Arrival within instrument tolerance, for brewing AND fermentation steps.

    CBPiFermentationStep does not derive from CBPiStep, and both call these:
    a fermentation step that has to WARM the beer, or a ramp, would otherwise
    die on its first comparison with an AttributeError, leaving the step
    ACTIVE on a dead task: no timer, no next step, one log line. Shared here
    so neither base is without them.
    """

    def target_reached(self, sensor_value, target):
        """Has the vessel arrived at `target`, within instrument tolerance?

        This was a bare `sensor_value >= target`, and it can hang a brew.

        Observed on the rig, mid-mash: Mash Out waiting on 168.8 with the mash
        sitting at 168.79. The PID had settled - HLT at 173.84, element at 31%,
        pump running - and it was never going to climb the last hundredth of a
        degree, because that is what "settled" means. The step waited forever,
        and would have waited all night.

        A controller holds *near* a setpoint, not exactly on it: it has a
        steady-state offset, the probe quantises (a DS18B20 steps in 0.0625 C
        and is spec'd to half a degree), and the reading is rounded for
        transport. Demanding equality against any of those is demanding
        something the physical system does not promise.

        The tolerance is deliberately far below brewing significance - nobody
        can taste a third of a degree in a mash out - and far above sensor
        resolution and float noise. Starting a rest a fraction early is
        harmless; not starting it at all ruins the day.

        Expressed in the configured unit, because a tolerance in degrees is
        not unit-free.
        """
        try:
            value = float(sensor_value)
            goal = float(target)
        except (TypeError, ValueError):
            return False
        # Only a finite reading arrives. NaN never compares true, but -inf
        # is below every target: a probe fault read as -inf would complete a
        # cooling step on the spot.
        if not (math.isfinite(value) and math.isfinite(goal)):
            return False
        return value >= goal - self._target_tolerance()

    def cooled_to(self, sensor_value, target):
        """Has the vessel come DOWN to `target`, within instrument tolerance?

        target_reached()'s mirror, for cooling. An exact `sensor_value <=
        target` is not enough: a fermenter's cooler is meant to switch off
        ABOVE its target - CoolerOffsetOff - so a well-tuned fermenter hovers a
        few tenths over the setpoint and never reads it, and the step would
        wait forever: a cold crash that never finishes, a cold hold that never
        begins.
        """
        try:
            value = float(sensor_value)
            goal = float(target)
        except (TypeError, ValueError):
            return False
        # Only a finite reading arrives. NaN never compares true, but -inf
        # is below every target: a probe fault read as -inf would complete a
        # cooling step on the spot.
        if not (math.isfinite(value) and math.isfinite(goal)):
            return False
        return value <= goal + self._target_tolerance()

    @staticmethod
    def reading_usable(value):
        """A reading a step can start from: a finite number below the 900 sentinel.

        Waiting with `value > 900` raises on a None - the reading before a
        probe's first sample - and would kill the step before it began. NaN
        and infinities wait too.
        """
        try:
            v = float(value)
        except (TypeError, ValueError):
            return False
        return math.isfinite(v) and v < 900

    def _target_tolerance(self):
        """How close counts as arrived, in the configured unit."""
        try:
            unit = self.cbpi.config.get("TEMP_UNIT", "C")
        except Exception:  # noqa: BLE001
            unit = "C"
        return 0.5 if str(unit).upper().startswith("F") else 0.3


class CBPiStep(_TargetArrival, CBPiBase):

    def _float_prop(self, name, default):
        """A numeric property, without truncating the fraction away.

        `int(self.props.get("Temp", 0))` silently turned a 152.6 F rest into a
        152 F one. The brewer typed 152.6 and is entitled to get it, and the
        error is systematic: it applied to every step on every brew.

        This lives on the base class because the first fix only reached
        MashInStep. MashStep - the step that runs every mash rest, and the one
        that matters most for fermentability - kept truncating, as did
        CooldownStep and MashInStep's own no-grain fallback. A helper that one
        subclass owns is a helper the others will not use.

        Never raises. A malformed value warns and falls back, because a step
        that throws here takes the whole profile down mid-brew.
        """
        try:
            value = self.props.get(name, None)
            if value in (None, ""):
                return float(default)
            return float(value)
        except (TypeError, ValueError):
            logging.warning(
                "%s: could not read %s=%r, using %s", self.name, name,
                self.props.get(name, None), default
            )
            return float(default)

    def _int_prop(self, name, default):
        """A whole-number property, tolerant of a value written as a decimal.

        Timers are read with int(), which raises ValueError on "2.5" rather
        than rounding it - and a recipe import or a hand-edited profile can
        easily produce that. An exception here happens at step start, which is
        the worst moment: the profile stops with a kettle possibly already
        heating.
        """
        try:
            value = self.props.get(name, None)
            if value in (None, ""):
                return int(default)
            return int(float(value))
        except (TypeError, ValueError):
            logging.warning(
                "%s: could not read %s=%r, using %s", self.name, name,
                self.props.get(name, None), default
            )
            return int(default)

    # Props key holding how many seconds of this step have already run. Written
    # periodically so a restart can pick up where the step left off rather than
    # beginning a sixty minute rest again from zero. Underscored because it is
    # runtime bookkeeping, not something a user configures.
    ELAPSED_PROP = "_elapsed_seconds"

    # Props keys that let a step carry on by itself when a restart interrupts
    # it: until when, in seconds on the brewing clock (cbpi.api.clock.now()),
    # and the name of the step that allowed it. Without them a step that was
    # running when the server stopped waits for the brewer ("Resume brew?").
    # Written by StepController.allow_resume() - for a step that has made a
    # promise about time, such as BrewStart's "hot water by 07:00" - and
    # cleared by a reset. Underscored: runtime bookkeeping, like ELAPSED_PROP.
    RESUME_UNTIL_PROP = "_resume_until"
    RESUME_BY_PROP = "_resume_by"

    # How often elapsed time is written, in BREWING seconds. Every second would
    # mean a JSON write per second for the length of a brew, which is needless SD
    # card wear; thirty bounds what a power cut can lose to half a minute against
    # a rest measured in tens of minutes.
    ELAPSED_SAVE_INTERVAL = 30

    # ...but never more often than this in REAL seconds. The two exist because the
    # interval above is a brewing quantity and card wear is a wall-clock one. On a
    # real rig they are identical. On an accelerated simulation thirty brewing
    # seconds can be half a real second, and writing that fast would be pointless
    # thrash; conversely, without the brewing-time interval a fast run would never
    # write at all, and nothing could be resumed.
    ELAPSED_SAVE_MIN_REAL_INTERVAL = 0.5

    # A heat-up that makes no measurable progress for this long is not heating.
    # Ten minutes of BREWING time is comfortably longer than any real element
    # needs to move a vessel a fraction of a degree, so a working rig never trips
    # it, while a dead element or a probe lying on the bench is caught within one
    # window. Brewing time rather than wall clock so an accelerated simulation
    # reports the stall at the same point in the brew that a real rig would.
    HEAT_STALL_WINDOW = 600

    # What counts as progress. This is deliberately tiny and unit-agnostic: the
    # question is whether the temperature is moving at all, not how fast. A
    # working element clears this in seconds.
    HEAT_STALL_MIN_RISE = 0.5

    # How close to target counts as arrived. Inside this band the watch stays
    # quiet, because a vessel being held on setpoint by a working controller is
    # not rising and must not be reported as stalled.
    #
    # This matters more than it looks. A step waits for `sensor_value >= Temp`
    # before starting its rest, so a mash settling a hundredth of a degree below
    # target sits in the waiting state indefinitely - with a controller holding
    # it there perfectly. Without this band the watch fires on the best-behaved
    # rig in the fleet, and an alert that cries wolf is worse than no alert.
    HEAT_STALL_NEAR_TARGET = 1.0

    def __init__(self, cbpi, id, name, props, on_done) -> None:
        self.name = name
        self.cbpi = cbpi
        self.id = id
        self.timer = None
        self._done_callback = on_done
        self.props = props
        self.cancel_reason: StepResult = None
        self.summary = ""
        self.summary2 = None
        self.task = None
        self.running: bool = False
        # Whether the brewer started this step - Start, Resume, or the button
        # on a step the profile is holding for them - rather than the profile
        # moving on by itself. Set by StepController.start_step each time the
        # step starts. A step that may not heat unattended (BoilStep) reads it.
        self.started_by_brewer = False
        # Whether the brewer's press - NEXT, or his answer to its question - asked this step to move on (next).
        self._next_pressed = False
        self.logger = logging.getLogger(__name__)
        self._elapsed_saved_at = 0.0
        self._elapsed_saved_real_at = 0.0
        # The time run so far, as last seen by note_progress - written on Stop.
        self._elapsed_now = None
        self._stall_anchor_value = None
        self._stall_anchor_at = 0.0
        self._stall_reported = False
        # "Heating is not working", while it is up: its notification's id.
        self._stall_prompt = None

    def _elapsed_seconds(self):
        """Seconds of this step already run, as recorded by a previous run."""
        try:
            return max(0.0, float(self.props.get(self.ELAPSED_PROP, 0) or 0))
        except (TypeError, ValueError):
            return 0.0

    def remaining_for(self, total_seconds):
        """Timer duration for this step, honouring any elapsed time on record.

        Without this a step interrupted near its end restarts from full duration -
        a mash rest broken at minute fifty-five would run another sixty. Never
        returns less than one second, so a step that was almost over still gets a
        tick in which to finish properly rather than being skipped.
        """
        total = max(0.0, float(total_seconds))
        elapsed = self._elapsed_seconds()
        if elapsed <= 0:
            return total
        remaining = total - elapsed
        if remaining < 1:
            remaining = 1
        self.logger.info(
            "Step %s resuming with %.0fs of %.0fs remaining", self.name, remaining, total
        )
        return remaining

    async def note_progress(self, remaining_seconds, total_seconds):
        """Record progress so an interrupted step can resume where it stopped.

        Called from the per-second timer update each step already has. Throttled
        on two clocks at once - see ELAPSED_SAVE_INTERVAL - because the point is
        to survive a power cut without writing the file continuously, and those
        are a brewing-time concern and a wall-clock concern respectively.
        """
        try:
            elapsed = max(0.0, float(total_seconds) - float(remaining_seconds))
        except (TypeError, ValueError):
            return
        self._elapsed_now = elapsed
        brewing_now = clock.now()
        real_now = time.time()
        if brewing_now - self._elapsed_saved_at < self.ELAPSED_SAVE_INTERVAL:
            return
        if real_now - self._elapsed_saved_real_at < self.ELAPSED_SAVE_MIN_REAL_INTERVAL:
            return
        self._elapsed_saved_at = brewing_now
        self._elapsed_saved_real_at = real_now
        self.props[self.ELAPSED_PROP] = round(elapsed)
        try:
            # save() is a coroutine; calling it without awaiting silently does
            # nothing, which would have made this whole feature a no-op.
            await self.cbpi.step.save()
        except Exception as e:
            self.logger.warning("Could not record step progress: %s", e)

    def clear_progress(self):
        """Forget recorded progress, so the step starts fresh next time."""
        self._elapsed_saved_at = 0.0
        self._elapsed_saved_real_at = 0.0
        self._elapsed_now = None
        self.reset_heat_watch()
        if self.ELAPSED_PROP in self.props:
            try:
                del self.props[self.ELAPSED_PROP]
            except Exception:
                self.props[self.ELAPSED_PROP] = 0

    def clock_moved(self, seconds):
        """The brewing clock's now() has just jumped by `seconds`: a simulator's
        speed changed, and CraftBeerPi's clock went back to the computer's time
        (CraftBeerPi.brewing_clock). Move what this step keeps on now() with it,
        so the step carries on as if nothing had happened: when progress was
        last written, and where the stalled-heating watch began.

        Its timer moves itself (Timer.clock_moved_all), and the brewing-clock
        times in its props are moved by StepController.clock_moved. A step that
        keeps more times on now() moves them too, calling this first. Never
        called on a rig."""
        if getattr(self, "_elapsed_saved_at", 0.0):
            self._elapsed_saved_at += seconds
        if getattr(self, "_stall_anchor_value", None) is not None:
            self._stall_anchor_at += seconds

    async def record(self, key, value):
        """Keep a fact about this run with the step, on disk now.

        For what a step has already done - reached strike, given a hop
        reminder - so that Stop and Start, or a restart, carry on from it
        rather than doing it again. Keys are underscored,
        like ELAPSED_PROP: runtime bookkeeping the form does not show, cleared
        by a reset and never carried into a recipe. Never raises.
        """
        self.props[key] = value
        try:
            await self.cbpi.step.save()
        except Exception as e:  # noqa: BLE001
            logging.getLogger(__name__).warning(
                "Could not record %s for %s: %s", key, getattr(self, "name", "?"), e)

    def reset_heat_watch(self):
        """Forget what the stall watch has seen so far, and take down what it
        said, if that is still up."""
        self._stall_anchor_value = None
        self._stall_anchor_at = 0.0
        self._stall_reported = False
        self._retire_stall_prompt()

    def _retire_stall_prompt(self):
        """Take "Heating is not working" down from every page: it no longer
        applies. The pages are told it was withdrawn, so the brew-day screen's
        line for it says "no longer needed"."""
        prompt = getattr(self, "_stall_prompt", None)
        self._stall_prompt = None
        if prompt is None:
            return
        retire = getattr(getattr(self.cbpi, "notification", None), "retire", None)
        if retire is None:
            return
        try:
            retire(prompt)
        except Exception as e:  # noqa: BLE001 - never the reason a step fails
            logging.getLogger(__name__).debug(
                "%s: could not take the stalled-heating alert down: %s", getattr(self, "name", "?"), e)

    def _heat_is_available(self):
        """Can the vessel's heat source actually deliver right now?

        Only the kettle logic knows. A HERMS mash tun has no element: it is
        heated through a coil in the HLT, so when the HLT is at or below the mash
        no heat can flow however hard the element is driven. A directly heated
        vessel has no such state, and its logic simply does not answer - which is
        read as "yes", leaving those rigs exactly as they were.

        Deliberately forgiving. Anything unexpected here means the watch stays
        quiet, because a missed alarm costs a brew and a false one costs the
        brewer's trust in every alarm afterwards.
        """
        kettle = getattr(self, "kettle", None)
        if kettle is None:
            return True
        instance = getattr(kettle, "instance", None)
        if instance is None:
            return True
        available = getattr(instance, "heat_available", None)
        if available is None:
            return True
        try:
            return bool(available)
        except Exception:  # noqa: BLE001
            return True

    def note_heat_progress(self, sensor_value, target=None):
        """Warn if a heat-up has stopped making progress.

        Steps that wait for a target temperature loop with no upper bound, so a
        failed element, a dead SSR or a probe that has fallen out of its
        thermowell leaves the rig commanding heat indefinitely with nobody told.

        The window restarts whenever the temperature actually rises, so this
        measures time since the last progress rather than time in the step - a
        legitimately slow heat-up on a cold day keeps re-anchoring and never
        trips. Reports once per stall, not once per second.

        The report waits on every page, open now or opened later, until Keep
        waiting or Stop the profile is pressed, the wort warms again (a rise,
        or near target), or the step is stopped or ends, so a page reloaded
        while it waits still has the buttons, and a phone opened later is told
        the element has stopped heating the wort.

        Returns True if a stall was reported on this call.
        """
        try:
            value = float(sensor_value)
        except (TypeError, ValueError):
            # No usable reading. Sensor freshness is a separate concern; leave
            # the anchor alone so a brief dropout does not look like progress.
            return False

        now = clock.now()

        # Nothing can warm from something colder than itself.
        #
        # On a HERMS the mash tun has no element: it is heated through a coil in
        # the HLT, and at every step change the target jumps while the HLT is
        # still where the last rest left it. The mash then drifts DOWN for a
        # while, flattens, and only starts to climb once the HLT has rebuilt the
        # gradient. That turning point is exactly where a naive watch fires -
        # at the moment the system is working hardest and is about to succeed:
        # 21.5 F short of a 168.8 F target, say, with the step reaching target
        # thirty-two brewing minutes later, having climbed all the way.
        #
        # Only the kettle logic knows whether it can deliver heat right now, so
        # it is asked. A logic that does not answer is assumed able, so a
        # directly-heated vessel is always watched.
        #
        # A report already up stays up: the wort has not warmed, and the HLT
        # falling to the mash is what a dead HLT element looks like.
        if not self._heat_is_available():
            self._stall_anchor_value = value
            self._stall_anchor_at = now
            self._stall_reported = False
            return False

        # Already there. A controller holding a vessel on setpoint produces no
        # rise at all, which is exactly what a dead element looks like to this
        # watch - so proximity to target, not movement, decides. Re-anchor while
        # we are here, so drifting away from target later starts a fresh window
        # rather than inheriting a stale one.
        if target is not None:
            try:
                if float(target) - value <= self.HEAT_STALL_NEAR_TARGET:
                    self._stall_anchor_value = value
                    self._stall_anchor_at = now
                    self._stall_reported = False
                    self._retire_stall_prompt()
                    return False
            except (TypeError, ValueError):
                pass

        if self._stall_anchor_value is None:
            self._stall_anchor_value = value
            self._stall_anchor_at = now
            return False

        if value >= self._stall_anchor_value + self.HEAT_STALL_MIN_RISE:
            self._stall_anchor_value = value
            self._stall_anchor_at = now
            self._stall_reported = False
            self._retire_stall_prompt()
            return False

        if self._stall_reported:
            return False

        if now - self._stall_anchor_at < self.HEAT_STALL_WINDOW:
            return False

        self._stall_reported = True
        minutes = int(self.HEAT_STALL_WINDOW // 60)
        if target is not None:
            detail = "still {:.1f} below the {:.1f} target".format(
                float(target) - value, float(target)
            )
        else:
            detail = "sitting at {:.1f}".format(value)
        message = (
            "'{}' has not warmed measurably in {} minutes - {}. Check the element, "
            "the SSR and that the probe is actually in the liquid.".format(
                self.name, minutes, detail
            )
        )
        self.logger.warning(message)
        try:
            # Imported here, not at module scope: cbpi.api.dataclasses imports
            # StepState from this module, so a top-level import is a cycle that
            # breaks startup outright.
            from cbpi.api.dataclasses import NotificationAction, NotificationType

            notify = self.cbpi.notify
            kept = {}
            try:
                params = inspect.signature(notify).parameters
                has_varkw = any(p.kind is p.VAR_KEYWORD for p in params.values())
                if "keep" in params or has_varkw:
                    kept["keep"] = True
                if isinstance(getattr(self, "id", None), str) and self.id.strip() and ("step_id" in params or has_varkw):
                    kept["step_id"] = self.id.strip()
            except (TypeError, ValueError):
                kept = {}
            self._retire_stall_prompt()
            prompt = notify(
                "Heating is not working",
                message,
                NotificationType.WARNING,
                action=[
                    NotificationAction("Keep waiting"),
                    NotificationAction("Stop the profile", self.cbpi.step.stop),
                ],
                **kept,
            )
            # Handed to the step controller, which takes it down once the step
            # is no longer running: paused, its buttons do nothing. Start again
            # gives a fresh window (start), so a kettle still cold is reported
            # again. One at a time: a new report takes the last one down.
            self._stall_prompt = prompt
            keep = getattr(getattr(self.cbpi, "step", None), "keep_step_prompt", None)
            if prompt is not None and callable(keep):
                keep(self.id, "heat", prompt)
        except Exception as e:
            self.logger.warning("Could not raise the stalled-heating alert: %s", e)
        return True

    def _done(self, task):
        if self._done_callback is None:
            return
        try:
            result = task.result()
        except asyncio.CancelledError:
            # Stopped deliberately. StepController.stop() owns that transition, so
            # reporting it here as well would fight with it.
            return
        except Exception as e:
            # Only logging it would leave the controller untold and the step
            # ACTIVE with a completed, failed task behind it - a dead end, where
            # Next re-awaits the failed task and raises the same exception again.
            self.logger.error(
                "Step %s failed: %s", self.name, e, exc_info=True
            )
            result = StepResult.ERROR
        try:
            self._done_callback(self, result)
        except Exception as e:
            self.logger.error(e)

    async def start(self):
        self.logger.info("Start {}".format(self.name))
        # A fresh window each time the step starts. Stop takes "Heating is not
        # working" down (note_heat_progress), so a step started again with the
        # kettle still cold must be able to say so again, a full window later.
        self.reset_heat_watch()
        self.running = True
        self._next_pressed = False
        self.task = asyncio.create_task(self._run())
        self.task.add_done_callback(self._done)

    async def next(self):
        # A step that holds the water for the brewer (BrewStart, a MashIn on the HLT) moves on only on his press:
        # NEXT, or his answer to its question. Asked by itself, it carries on holding, and the step controller says
        # so (StepController.refuses_self_next). Whether it was his press goes with the step to the controller,
        # which checks again as the step ends (done), for a step that moves on some other way.
        by_person = presence.pressed() is not None
        refuses = getattr(getattr(self.cbpi, "step", None), "refuses_self_next", None)
        if not by_person and callable(refuses) and refuses(self) is True:
            return
        self._next_pressed = by_person
        self.running = False
        self.cancel_reason = StepResult.NEXT
        # A step can be ACTIVE with no task behind it - that is what a profile
        # restored from disk after a restart looks like. Cancelling None would
        # raise AttributeError - an HTTP 500 from the Next button - and leave
        # the profile stuck with no way forward short of editing JSON.
        if self.task is None:
            self.logger.warning(
                "Step %s was asked to advance but has no running task", self.name
            )
            return
        self.task.cancel()
        await self.task

    async def stop(self):
        try:
            self.running = False
            if self.task is not None and self.task.done() is False:
                self.cancel_reason = StepResult.STOP
                self.task.cancel()
                await self.task
        except Exception as e:
            logging.error(e)
        # The time run so far, exactly. note_progress writes it only every
        # thirty brewing seconds, so a Stop between two writes would leave up
        # to 29 seconds out - run again once the step is rebuilt (its settings
        # changed while stopped, or a restart), and a rest stopped in its first
        # half minute would run in full. Whoever stops a step saves the profile
        # afterwards: Stop and shutdown both do.
        try:
            elapsed = getattr(self, "_elapsed_now", None)
            if elapsed is not None:
                self.props[self.ELAPSED_PROP] = round(elapsed)
        except Exception as e:  # noqa: BLE001 - never the reason a Stop fails
            logging.warning("Could not record how far %s had got: %s",
                            getattr(self, "name", "?"), e)

    async def reset(self):
        pass

    async def on_props_saved(self):
        """Called when the brewer has saved this step's settings.

        After the step is added to the profile or edited in the mash profile
        editor and written to disk, on the instance built from what was saved -
        so self.props is what the brewer just chose. Not called when a profile
        is loaded or a recipe imported, nor when a running step records its own
        progress. A step that wants to tell the brewer something about their
        settings the moment they choose them, rather than at brew time, does it
        here. Whatever it raises is logged and never undoes the save.
        """

    async def on_props_update(self, props):
        self.props = {**self.props, **props}

    async def save_props(self):
        await self.cbpi.step.save()

    async def push_update(self):
        self.cbpi.step.push_udpate()

    async def on_start(self):
        pass

    async def on_stop(self):
        pass

    async def _run(self):
        try:
            await self.on_start()
            await self.run()
            self.cancel_reason = StepResult.DONE
        except asyncio.CancelledError as e:
            pass
        finally:
            await self.on_stop()

        return self.cancel_reason

    @abstractmethod
    async def run(self):
        pass

    def __str__(self):
        return "name={} props={}, type={}".format(
            self.name, self.props, self.__class__.__name__
        )


class CBPiFermentationStep(_TargetArrival, CBPiBase):

    def __init__(self, cbpi, fermenter, step, props, on_done) -> None:
        self.fermenter = fermenter
        self.name = step.get("name")
        self.cbpi = cbpi
        self.id = step.get("id")
        self.timer = None
        self._done_callback = on_done
        self.props = props
        self.endtime = int(step.get("endtime"))
        self.cancel_reason: StepResult = None
        self.summary = ""
        self.task = None
        self.running: bool = False
        self.logger = logging.getLogger(__name__)
        self.step = step
        self.update_key = "fermenterstepupdate"

    def _done(self, task):
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            # The profile is now stuck on this step: ACTIVE, with no task, no
            # timer and no next step. One log line is not enough: an unattended
            # schedule would simply stop. The fermenter's logic still
            # holds the current target - the beer is safe - but somebody has to
            # know the schedule is not moving.
            self.logger.error("Fermentation step %s failed: %s", self.name, error,
                              exc_info=error)
            try:
                from cbpi.api.dataclasses import NotificationType

                self.cbpi.notify(
                    "{}: {}".format(getattr(self.fermenter, "name", None) or "Fermenter",
                                    self.name),
                    "Step failed ({}: {}). The profile is stopped on this step; "
                    "temperature control holds the current target.".format(
                        type(error).__name__, error),
                    NotificationType.ERROR,
                )
            except Exception as e:  # noqa: BLE001
                self.logger.error("Could not notify about step %s: %s", self.name, e)
            return
        if self._done_callback is not None:
            try:
                result = task.result()
                logging.info(result)
                logging.info(self.fermenter.id)
                fermenter = self.fermenter.id
                self._done_callback(self, result, fermenter)
            except Exception as e:
                self.logger.error(e)

    def current_reading(self, sensor_id):
        """The sensor's latest value if control may act on it, else None - never raises.

        get_sensor_value() returns None for a sensor that is missing, deleted or
        failing, so get_sensor_value(id).get("value") raises AttributeError,
        which would end the step and leave the profile ACTIVE on a dead step.
        None is what target_reached() and cooled_to() already treat as "not
        yet".

        Judged exactly as the fermenter logic judges it (cbpi.api.readings):
        finite, proven fresh, and a temperature a fermenter can have. A ramp
        that took a DS18B20's 85 C power-on value as its starting point would
        go on commanding targets from it after the probe recovered, and the
        logic would heat a beer that was being cold-crashed.
        """
        try:
            state = self.get_sensor_value(sensor_id)
        except Exception:  # noqa: BLE001
            return None
        value, _ = readings.assess(state, unit=readings.temp_unit(self.cbpi))
        return value

    async def first_usable_reading(self, sensor_id):
        """Wait for a reading a step can start from, and return THAT reading.

        The steps waited for a usable value, then read the sensor a second time
        for their starting temperature - a read that could be None by then, and
        `target >= None` raised.
        """
        while True:
            value = self.current_reading(sensor_id)
            if value is not None:
                return value
            await asyncio.sleep(1)

    async def start(self):
        self.logger.info("Start {}".format(self.name))
        self.running = True
        self.task = asyncio.create_task(self._run())
        self.task.add_done_callback(self._done)

    async def next(self, fermenter=None):
        if fermenter is None:
            self.running = False
            self.cancel_reason = StepResult.NEXT
            self.task.cancel()
            await self.task
        else:
            await self.cbpi.fermenter.next(fermenter)

    async def stop(self):
        try:
            self.running = False
            if self.task is not None and self.task.done() is False:
                self.cancel_reason = StepResult.STOP
                logging.info(self.cancel_reason)
                self.task.cancel()
                await self.task
        except Exception as e:
            logging.error(e)

    async def reset(self):
        pass

    async def on_props_update(self, props):
        self.props = {**self.props, **props}

    async def update_endtime(self):
        await self.cbpi.fermenter.update_endtime(
            self.fermenter.id, self.id, self.endtime
        )

    async def save_props(self):
        self.cbpi.fermenter.save()

    async def push_update(self):
        self.cbpi.fermenter.push_update(self.update_key)

    async def on_start(self):
        pass

    async def on_stop(self):
        pass

    async def _run(self):
        try:
            await self.on_start()
            await self.run()
            self.cancel_reason = StepResult.DONE
        except asyncio.CancelledError as e:
            pass
        finally:
            await self.on_stop()

        return self.cancel_reason

    @abstractmethod
    async def run(self):
        pass

    def __str__(self):
        return "name={} props={}, type={}".format(
            self.name, self.props, self.__class__.__name__
        )
