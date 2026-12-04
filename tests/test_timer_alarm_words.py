"""A timer's alarm (TimersController._ring): a prompt titled with the timer's name, worded "15:00 timer done", with OK,
kept until answered. Brew Day ties the alarm to its timer by these words, and the phone alert plugin sends it as a
timer's alert, repeating until answered."""

from unittest import mock

from cbpi.api.dataclasses import NotificationType
from cbpi.controller.timers_controller import Timer, TimersController


def rung(seconds):
    controller = TimersController.__new__(TimersController)
    controller.cbpi = mock.Mock()
    controller._ring(Timer(1, "Hop stand", seconds))
    return controller.cbpi.notify.call_args


def test_the_alarm_says_the_timer_s_own_time_then_timer_done():
    call = rung(15 * 60)
    assert call.args[:3] == ("Hop stand", "15:00 timer done", NotificationType.WARNING)
    assert [a.label for a in call.kwargs["action"]] == [TimersController.OK_LABEL]
    assert call.kwargs["keep"] is True


def test_an_hour_or_more_has_its_hours():
    assert rung(90 * 60).args[1] == "1:30:00 timer done"
