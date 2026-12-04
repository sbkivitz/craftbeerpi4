"""The mash pH reminder's words (StepController._run_mash_ph_reminder): its title, "Check mash pH", by which BrewScribe
finds the reminder and Brew Day puts RECORD pH beside it, and its body in the brewer's approved words."""

import asyncio
from unittest import mock

from cbpi.api.dataclasses import Props, Step, StepState
from cbpi.controller.step_controller import StepController

TITLE = "Check mash pH"
WORDS = "It's 15 minutes since you confirmed mash-in. Pressing OK doesn't save a pH or change the brew."


def controller_with_reminder_due():
    """A StepController whose reminder for MashIn's confirmation has come (status "shown" after a restart rebuilds the
    same question), with the MashIn it belongs to done."""
    controller = StepController.__new__(StepController)
    controller.cbpi = mock.Mock()
    controller.profile = [Step("mash-in", "MashIn", props=Props({}), type="MashInStep", status=StepState.DONE)]
    controller.basic_data = {StepController.MASH_PH_REMINDER_KEY: dict(
        version=1, run_id="run", status="shown", step_id="mash-in", confirmed_at=0.0, due_at=900.0)}
    controller._mash_ph_prompt_id = None
    controller.save = mock.AsyncMock()
    return controller


def test_the_reminder_keeps_its_title_and_says_it_in_the_approved_words():
    controller = controller_with_reminder_due()
    asyncio.run(controller._run_mash_ph_reminder("run"))
    title, body = controller.cbpi.notify.call_args.args[:2]
    assert title == TITLE
    assert body == WORDS
    assert [a.label for a in controller.cbpi.notify.call_args.kwargs["action"]] == ["OK"]
    assert controller.cbpi.notify.call_args.kwargs["keep"] is True
