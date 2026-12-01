"""Whether CraftBeerPi warns about liquid levels: the setting WATER_LEVEL_WARNINGS, Yes or No, Yes by default.

The warnings it covers, each said only while it is Yes:
- the strike water helper's hlt_low ("Leaves 0.5 gal in the HLT, under its 3.0 gal minimum.") and hlt_under ("Less
  than the 19.5 gal of mash water."), in its state and in its commands' answers;
- a recipe import's "More than the HLT holds", "More than the mash tun holds" and "More than the Boil Kettle holds";
- BrewStart's same two warnings when its water is changed, and the brew-day screen's own copies of them and its MIN mark.

No is for a brew day where the brewer watches the vessels himself. Either way nothing is refused and nothing switches:
the warnings were never more than words.
"""

SETTING = "WATER_LEVEL_WARNINGS"


def on(cbpi):
    """Whether the liquid level warnings are said: anything but "No" is Yes, a CraftBeerPi without the setting too.
    Never raises."""
    try:
        return str(cbpi.config.get(SETTING, "Yes")).strip() != "No"
    except Exception:  # noqa: BLE001 - no settings to read: warn, as before the setting
        return True
