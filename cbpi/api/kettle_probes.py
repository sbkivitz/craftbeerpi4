"""Where a kettle's own probe sits, and a second probe that is only shown, kept with the kettle (kettle.json, GET and
PUT /kettle, PUT /kettle/{id}/vessel), as its measurements are (cbpi.api.kettle_measures).

- probe_at: where the kettle's own probe sits, on a HERMS mash tun: "herms_outlet", in the wort coming back from the
  HERMS coil, or "tun_outlet", in the wort leaving the tun through its bottom valve. Blank means "herms_outlet".
- info_sensor: the id of a second probe at the other place, only shown: Brew Day draws its reading, COMPARE PROBES
  lists it and a phone shows it in a line. Blank means none.

The kettle's own probe (its sensor) is its control probe, as it always was: its logic heats to it, its steps' timers
start on it and the safety stops watch it. Nothing in control reads info_sensor or probe_at - no kettle logic, step,
plugin or safety stop - so a missing, unplugged or frozen info probe changes nothing, and nothing ever falls back to it
when the control probe fails. Only the strike water helper's forecast reads probe_at, for where the model's mash probe
sits, in place of config/strike_plant.json's probe. A kettle without these fields, kettle.json from before them
included, is as it always was: its probe at the HERMS outlet, and no info probe.

Saving only these (PUT /kettle/{id}/vessel) leaves the kettle's AUTO running, as its measurements do. What a request may
not set is refused() rather than kept: a probe_at that isn't one of PLACES, an info_sensor that isn't a sensor id, and
an info_sensor that is the kettle's own sensor, since one probe can't be both. What kettle.json holds is never refused:
an odd value there counts as blank (place(), info_sensor()).
"""

FIELDS = ("probe_at", "info_sensor")
PLACES = ("herms_outlet", "tun_outlet")
DEFAULT_PLACE = "herms_outlet"


def _place_word(text):
    """`text` as one of PLACES, matched without regard to case, spaces around it, or a space or hyphen for the
    underscore; None for any other."""
    word = "_".join(text.strip().lower().replace("-", " ").split())
    return word if word in PLACES else None


def stored(field, value):
    """`value` as kettle.json keeps `field`: None for blank (None, or text of only spaces); a place as its name in
    PLACES when it is one; any other text as it is, trimmed. Anything else - a number, true, a list - is blank. Never
    raises."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if field == "probe_at":
        return _place_word(text) or text
    return text


def place(item):
    """Where `item`'s (a Kettle's, or anything with its probe_at) own probe sits: one of PLACES, DEFAULT_PLACE when it
    has none or an odd one."""
    value = getattr(item, "probe_at", None)
    return (_place_word(value) if isinstance(value, str) else None) or DEFAULT_PLACE


def info_sensor(item):
    """The id of `item`'s info-only probe, or None: blank, or the kettle's own sensor, count as none."""
    value = stored("info_sensor", getattr(item, "info_sensor", None))
    return value if value and value != getattr(item, "sensor", None) else None


def refused(data, sensor):
    """Why a request's `data` can't set these fields on a kettle whose own sensor will be `sensor`, or None.

    Only the fields `data` has are looked at: blank (null or "") is always fine. -> None, or {"error", "field",
    "detail"}, the body of a 400 answer, as PUT /config refuses a setting it hasn't got."""
    if not isinstance(data, dict):
        return None
    if "probe_at" in data:
        value = data["probe_at"]
        if not (value is None or (isinstance(value, str) and (not value.strip() or _place_word(value)))):
            return {"error": "bad_probe_at", "field": "probe_at",
                    "detail": "probe_at is {!r}: it can be herms_outlet, tun_outlet, or empty for herms_outlet. "
                              "Nothing was saved.".format(value)}
    if "info_sensor" in data:
        value = data["info_sensor"]
        if value is not None and not isinstance(value, str):
            return {"error": "bad_info_sensor", "field": "info_sensor",
                    "detail": "info_sensor is {!r}: it can be a probe's id, or empty for none. Nothing was saved."
                              .format(value)}
        given = stored("info_sensor", value)
        if given and sensor and given == sensor:
            return {"error": "info_sensor_is_control", "field": "info_sensor",
                    "detail": "info_sensor {} is the kettle's own probe, the one AUTO reads, and a probe can't be "
                              "both. Choose another, or none. Nothing was saved.".format(given)}
    return None
