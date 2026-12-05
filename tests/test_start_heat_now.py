"""START NOW: POST /step2/start with {"heat_now": true} (StepController.start's heat_now).

The brew-day screen's held START NOW heats the strike water and begins the brew in one press: step 1, a BrewStart, has
its day, date and time cleared for this brew - the loaded step's, never the Recipe Book's - and the recipe starts, so
BrewStart 1.3.0.post18 heats at once. These check that:
- clearing and starting are one command: the time is cleared and step 1 started; should the start fail, or not start
  it, the time is put back as it was;
- nothing starts, with nothing changed, when step 1 isn't a BrewStart START would start, when BrewStart is older than
  1.3.0.post18, or when a step runs already; the steps START was pressed on are still checked first;
- the endpoint passes heat_now on, answers 409 with the reason and a sentence for the brewer, and 400 for a heat_now
  that isn't true or false.
"""

import asyncio
import json
import types
from unittest import mock

import pytest

from cbpi.api.dataclasses import Props, Step, StepState
from cbpi.controller.step_controller import StartRefused, StepController
from cbpi.http_endpoints.http_step import StepHttpEndpoints

TIMED = {"Timing": "Ready by", "Mode": "Date", "StartDate": "2026-12-06", "StartTime": "07:00", "Ready_Temp": 163.7}


class BrewStart:
    HEATS_WITHOUT_A_TIME = True


class OldBrewStart:
    """BrewStart before 1.3.0.post18: a blank time is an error."""


def loaded(first_type="BrewStart", brewstart=BrewStart, props=None, started="ACTIVE"):
    """Brew steps with Heat strike water and MashIn loaded, on a server stand-in. start_step marks the step `started`
    (a StepState name), or raises it when it is an exception."""
    steps = StepController.__new__(StepController)
    steps.profile = [
        Step("hsw", "Heat strike water", type=first_type, status=StepState.INITIAL,
             props=Props(dict(TIMED if props is None else props))),
        Step("mi", "MashIn", type="MashInStep", status=StepState.INITIAL, props=Props({"Temp": 152}))]
    steps.basic_data = {"name": "Goldilocks"}
    steps.types = {"BrewStart": {"class": brewstart}} if brewstart else {}
    steps.cbpi = types.SimpleNamespace(push_update=mock.Mock(), notify=mock.Mock())
    steps.cbpi.step = steps
    steps.save = mock.AsyncMock()
    steps.push_udpate = mock.Mock()
    steps._held_instead = mock.AsyncMock(return_value=False)
    steps.seen = []

    async def start_step(step, by_brewer=True):
        steps.seen.append({k: step.props[k] for k in ("Mode", "StartDate", "StartTime") if k in step.props})
        if isinstance(started, Exception):
            raise started
        step.status = StepState[started]

    steps.start_step = start_step
    return steps


def time_of(step):
    return {k: step.props[k] for k in ("Mode", "StartDate", "StartTime") if k in step.props}


def test_heat_now_clears_step_1s_time_and_starts_it_in_one_command():
    steps = loaded()
    asyncio.run(steps.start(heat_now=True))
    first = steps.profile[0]
    assert first.status == StepState.ACTIVE and steps.seen == [{"Mode": "", "StartDate": "", "StartTime": ""}]
    assert time_of(first) == {"Mode": "", "StartDate": "", "StartTime": ""}
    assert (first.props["Timing"], first.props["Ready_Temp"]) == ("Ready by", 163.7)
    assert steps.profile[1].status == StepState.INITIAL


def test_with_the_steps_it_was_pressed_on_too():
    steps = loaded()
    asyncio.run(steps.start(steps=["hsw", "mi"], heat_now=True))
    assert steps.profile[0].status == StepState.ACTIVE
    with pytest.raises(StartRefused) as refused:
        asyncio.run(loaded().start(steps=["mi", "hsw"], heat_now=True))
    assert refused.value.reason == "recipe_changed"


@pytest.mark.parametrize("started", [RuntimeError("the step wouldn't start"), "INITIAL"], ids=["raised", "not started"])
def test_a_start_that_fails_puts_the_time_back(started):
    steps = loaded(started=started)
    if isinstance(started, Exception):
        with pytest.raises(RuntimeError):
            asyncio.run(steps.start(heat_now=True))
    else:
        asyncio.run(steps.start(heat_now=True))
    assert time_of(steps.profile[0]) == {k: TIMED[k] for k in ("Mode", "StartDate", "StartTime")}
    assert steps.save.await_count >= 1


def test_a_time_that_wasnt_there_is_not_left_behind():
    steps = loaded(props={"Timing": "Ready by", "Ready_Temp": 163.7}, started="INITIAL")
    asyncio.run(steps.start(heat_now=True))
    assert time_of(steps.profile[0]) == {}


@pytest.mark.parametrize("kwargs, reason", [
    (dict(first_type="MashInStep"), "no_brewstart_first"),
    (dict(brewstart=OldBrewStart), "brewstart_too_old"),
], ids=["step 1 isn't a BrewStart", "an older BrewStart"])
def test_nothing_starts_and_nothing_changes_when_it_cant(kwargs, reason):
    steps = loaded(**kwargs)
    with pytest.raises(StartRefused) as refused:
        asyncio.run(steps.start(heat_now=True))
    assert refused.value.reason == reason and refused.value.detail.endswith("Nothing was started.")
    assert steps.seen == [] and time_of(steps.profile[0]) == {k: TIMED[k] for k in ("Mode", "StartDate", "StartTime")}


def test_step_1_done_is_no_brewstart_to_start():
    steps = loaded()
    steps.profile[0].status = StepState.DONE
    with pytest.raises(StartRefused) as refused:
        asyncio.run(steps.start(heat_now=True))
    assert refused.value.reason == "no_brewstart_first" and steps.seen == []


def test_a_step_running_already_refuses_it():
    steps = loaded()
    steps.profile[0].status = StepState.ACTIVE
    with pytest.raises(StartRefused) as refused:
        asyncio.run(steps.start(heat_now=True))
    assert refused.value.reason == "already_running" and time_of(steps.profile[0])["StartTime"] == "07:00"


class Request:
    def __init__(self, raw):
        self.raw = raw

    async def read(self):
        return self.raw or b""


def endpoint(controller):
    ep = StepHttpEndpoints.__new__(StepHttpEndpoints)
    ep.controller = controller
    return ep


def test_the_endpoint_passes_heat_now_on():
    controller = types.SimpleNamespace(start=mock.AsyncMock())
    res = asyncio.run(endpoint(controller).http_start(Request(b'{"heat_now": true, "steps": ["hsw", "mi"]}')))
    assert res.status == 200
    controller.start.assert_awaited_once_with(steps=["hsw", "mi"], heat_now=True)
    asyncio.run(endpoint(controller).http_start(Request(b'{"heat_now": false}')))
    controller.start.assert_awaited_with()


def test_the_endpoint_refuses_with_the_reason_and_a_sentence():
    res = asyncio.run(endpoint(loaded(first_type="MashInStep")).http_start(Request(b'{"heat_now": true}')))
    body = json.loads(res.text)
    assert res.status == 409 and body["error"] == "no_brewstart_first" and body["steps"] == ["hsw", "mi"]
    assert body["detail"].startswith("START NOW heats the strike water first")
    res = asyncio.run(endpoint(loaded()).http_start(Request(b'{"heat_now": "yes"}')))
    assert res.status == 400 and json.loads(res.text)["error"] == "bad_body"
