import asyncio
import glob
import json
import logging
import os
import random
import shutil
import threading
import time
from unittest.mock import MagicMock, patch

import yaml
from aiohttp import web
from cbpi import __version__
from cbpi.api import *
from cbpi.api import level_warnings, timefmt
from cbpi.api.base import CBPiBase
from cbpi.api.config import ConfigType

logger = logging.getLogger(__name__)


class ConfigUpdate(CBPiExtension):

    def __init__(self, cbpi):
        self.cbpi = cbpi
        self._task = asyncio.create_task(self.run())

    def append_to_yaml(self, file_path, data_to_append):

        with open(file_path[0], "a+") as file:
            file.seek(0)
            yaml.dump(data_to_append, file, default_flow_style=False)

    async def run(self):
        logging.info("Check Config for required changes")

        # check is default steps are config parameters

        TEMP_UNIT = self.cbpi.config.get("TEMP_UNIT", "C")
        default_boil_temp = 99 if TEMP_UNIT == "C" else 212
        default_cool_temp = 20 if TEMP_UNIT == "C" else 68
        default_whirlpool_temp = 80 if TEMP_UNIT == "C" else 176
        boil_temp = self.cbpi.config.get("steps_boil_temp", None)
        cooldown_sensor = self.cbpi.config.get("steps_cooldown_sensor", None)
        cooldown_actor = self.cbpi.config.get("steps_cooldown_actor", None)
        boil_actor = self.cbpi.config.get("steps_boil_actor", None)
        boil_lid_alert = self.cbpi.config.get("steps_boil_lid_alert", None)
        cooldown_temp = self.cbpi.config.get("steps_cooldown_temp", None)
        whirlpool_temp = self.cbpi.config.get("steps_whirlpool_temp", None)
        mashin_step = self.cbpi.config.get("steps_mashin", None)
        mash_step = self.cbpi.config.get("steps_mash", None)
        sparge_step = self.cbpi.config.get("steps_sparge", None)
        mashout_step = self.cbpi.config.get("steps_mashout", None)
        boil_step = self.cbpi.config.get("steps_boil", None)
        cooldown_step = self.cbpi.config.get("steps_cooldown", None)
        max_dashboard_number = self.cbpi.config.get("max_dashboard_number", None)
        current_dashboard_number = self.cbpi.config.get(
            "current_dashboard_number", None
        )
        logfiles = self.cbpi.config.get("CSVLOGFILES", None)
        influxdb = self.cbpi.config.get("INFLUXDB", None)
        influxdbaddr = self.cbpi.config.get("INFLUXDBADDR", None)
        influxdbname = self.cbpi.config.get("INFLUXDBNAME", None)
        influxdbuser = self.cbpi.config.get("INFLUXDBUSER", None)
        influxdbpwd = self.cbpi.config.get("INFLUXDBPWD", None)
        influxdbcloud = self.cbpi.config.get("INFLUXDBCLOUD", None)
        influxdbport = self.cbpi.config.get("INFLUXDBPORT", None)
        influxdbmeasurement = self.cbpi.config.get("INFLUXDBMEASUREMENT", None)
        mqttupdate = self.cbpi.config.get("MQTTUpdate", None)
        PRESSURE_UNIT = self.cbpi.config.get("PRESSURE_UNIT", None)
        SENSOR_LOG_BACKUP_COUNT = self.cbpi.config.get("SENSOR_LOG_BACKUP_COUNT", None)
        SENSOR_LOG_MAX_BYTES = self.cbpi.config.get("SENSOR_LOG_MAX_BYTES", None)
        slow_pipe_animation = self.cbpi.config.get("slow_pipe_animation", None)
        NOTIFY_ON_ERROR = self.cbpi.config.get("NOTIFY_ON_ERROR", None)
        PID_LOGGING = self.cbpi.config.get("PID_LOGGING", None)
        PLAY_BUZZER = self.cbpi.config.get("PLAY_BUZZER", None)
        BoilAutoTimer = self.cbpi.config.get("BoilAutoTimer", None)
        ActorInterlock = self.cbpi.config.get("ACTOR_INTERLOCK_GROUPS", None)
        ActorInterlockMode = self.cbpi.config.get("ACTOR_INTERLOCK_MODE", None)
        ConfirmBeforeBoil = self.cbpi.config.get("CONFIRM_BEFORE_BOIL", None)
        BrewdayOverrideActor = self.cbpi.config.get("BREWDAY_OVERRIDE_ACTOR", None)
        HltPumpWithHeat = self.cbpi.config.get("HLT_PUMP_WITH_HEAT", None)
        MASH_TUN = self.cbpi.config.get("MASH_TUN", None)
        AutoMode = self.cbpi.config.get("AutoMode", None)
        AddMashIn = self.cbpi.config.get("AddMashInStep", None)
        AddMashOut = self.cbpi.config.get("AddMashOutStep", None)
        AddSparge = self.cbpi.config.get("AddSpargeStep", None)
        GrainAbsorption = self.cbpi.config.get("GRAIN_ABSORPTION", None)
        ClockFormat = self.cbpi.config.get(timefmt.SETTING, None)
        bfuserid = self.cbpi.config.get("brewfather_user_id", None)
        bfapikey = self.cbpi.config.get("brewfather_api_key", None)
        bflistlength = self.cbpi.config.get("brewfather_list_length", None)
        RecipeCreationPath = self.cbpi.config.get("RECIPE_CREATION_PATH", None)
        BoilKettle = self.cbpi.config.get("BoilKettle", None)
        CONFIG_STATUS = self.cbpi.config.get("CONFIG_STATUS", None)
        self.version = __version__
        current_grid = self.cbpi.config.get("current_grid", None)
        mqtt_offset = self.cbpi.static_config.get("mqtt_offset", None)
        MIN_MEMORY = self.cbpi.config.get("MIN_MEMORY", None)


        if boil_temp is None:
            logger.info("INIT Boil Temp Setting")
            try:
                await self.cbpi.config.add(
                    "steps_boil_temp",
                    default_boil_temp,
                    type=ConfigType.NUMBER,
                    description="Default Boil Temperature for Recipe Creation",
                    source="steps",
                )
            except:
                logger.warning("Unable to update database")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                await self.cbpi.config.add(
                    "steps_boil_temp",
                    boil_temp,
                    type=ConfigType.NUMBER,
                    description="Default Boil Temperature for Recipe Creation",
                    source="steps",
                )

        if cooldown_sensor is None:
            logger.info("INIT Cooldown Sensor Setting")
            try:
                await self.cbpi.config.add(
                    "steps_cooldown_sensor",
                    "",
                    type=ConfigType.SENSOR,
                    description="Alternative Sensor to monitor temperature durring cooldown (if not selected, Kettle Sensor will be used)",
                    source="steps",
                )
            except:
                logger.warning("Unable to update database")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                await self.cbpi.config.add(
                    "steps_cooldown_sensor",
                    cooldown_sensor,
                    type=ConfigType.SENSOR,
                    description="Alternative Sensor to monitor temperature durring cooldown (if not selected, Kettle Sensor will be used)",
                    source="steps",
                )

        if cooldown_actor is None:
            logger.info("INIT Cooldown Actor Setting")
            try:
                await self.cbpi.config.add(
                    "steps_cooldown_actor",
                    "",
                    type=ConfigType.ACTOR,
                    description="Actor to trigger cooldown water on and off (default: None)",
                    source="steps",
                )
            except:
                logger.warning("Unable to update database")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                await self.cbpi.config.add(
                    "steps_cooldown_actor",
                    cooldown_actor,
                    type=ConfigType.ACTOR,
                    description="Actor to trigger cooldown water on and off (default: None)",
                    source="steps",
                )

        if boil_actor is None:
            logger.warning("INIT Boil Actor Setting")
            try:
                await self.cbpi.config.add(
                    "steps_boil_actor",
                    "",
                    type=ConfigType.ACTOR,
                    description="Actor that can be toggled with lid alert to activate exhaust or steam condensor (default: None)",
                    source="steps",
                )
            except:
                logger.warning("Unable to update database")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                await self.cbpi.config.add(
                    "steps_boil_actor",
                    boil_actor,
                    type=ConfigType.ACTOR,
                    description="Actor that can be toggled with lid alert to activate exhaust or steam condensor (default: None)",
                    source="steps",
                )

        # What the boil step's lid alert says - for a rig with a steam
        # condenser, whose lid stays on for the whole boil.
        lid_alert_description = (
            "What the boil step says as the wort nears boiling, when its LidAlert "
            "is Yes. With a steam condenser on the lid, say to turn it on instead."
        )
        if boil_lid_alert is None:
            logger.info("INIT Boil Lid Alert Setting")
            try:
                await self.cbpi.config.add(
                    "steps_boil_lid_alert",
                    "Please remove lid!",
                    type=ConfigType.STRING,
                    description=lid_alert_description,
                    source="steps",
                )
            except:
                logger.warning("Unable to update database")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                await self.cbpi.config.add(
                    "steps_boil_lid_alert",
                    boil_lid_alert,
                    type=ConfigType.STRING,
                    description=lid_alert_description,
                    source="steps",
                )

        if cooldown_temp is None:
            logger.info("INIT Cooldown Temp Setting")
            try:
                await self.cbpi.config.add(
                    "steps_cooldown_temp",
                    default_cool_temp,
                    type=ConfigType.NUMBER,
                    description="Cooldown temp will send notification when this temeprature is reached",
                    source="steps",
                )
            except:
                logger.warning("Unable to update database")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                await self.cbpi.config.add(
                    "steps_cooldown_temp",
                    cooldown_temp,
                    type=ConfigType.NUMBER,
                    description="Cooldown temp will send notification when this temeprature is reached",
                    source="steps",
                )

        whirlpool_description = (
            "Whirlpool temperature for recipe creation: cool the wort to this "
            "before the whirlpool hops go in, when the recipe gives none "
            "(BeerXML files never do)"
        )
        if whirlpool_temp is None:
            logger.info("INIT Whirlpool Temp Setting")
            try:
                await self.cbpi.config.add(
                    "steps_whirlpool_temp",
                    default_whirlpool_temp,
                    type=ConfigType.NUMBER,
                    description=whirlpool_description,
                    source="steps",
                )
            except:
                logger.warning("Unable to update database")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                await self.cbpi.config.add(
                    "steps_whirlpool_temp",
                    whirlpool_temp,
                    type=ConfigType.NUMBER,
                    description=whirlpool_description,
                    source="steps",
                )

        if cooldown_step is None:
            logger.info("INIT Cooldown Step Type")
            try:
                await self.cbpi.config.add(
                    "steps_cooldown",
                    "",
                    type=ConfigType.STEP,
                    description="Cooldown step type",
                    source="steps",
                )
            except:
                logger.warning("Unable to update database")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                await self.cbpi.config.add(
                    "steps_cooldown",
                    cooldown_step,
                    type=ConfigType.STEP,
                    description="Cooldown step type",
                    source="steps",
                )

        if mashin_step is None:
            logger.info("INIT MashIn Step Type")
            try:
                await self.cbpi.config.add(
                    "steps_mashin",
                    "",
                    type=ConfigType.STEP,
                    description="MashIn step type",
                    source="steps",
                )
            except:
                logger.warning("Unable to update database")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                await self.cbpi.config.add(
                    "steps_mashin",
                    mashin_step,
                    type=ConfigType.STEP,
                    description="MashIn step type",
                    source="steps",
                )

        if mash_step is None:
            logger.info("INIT Mash Step Type")
            try:
                await self.cbpi.config.add(
                    "steps_mash",
                    "",
                    type=ConfigType.STEP,
                    description="Mash step type",
                    source="steps",
                )
            except:
                logger.warning("Unable to update database")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                await self.cbpi.config.add(
                    "steps_mash",
                    mash_step,
                    type=ConfigType.STEP,
                    description="Mash step type",
                    source="steps",
                )

        # The type a recipe's sparge step comes in as: SpargeStep heats the HLT
        # and leaves the pumps to the brewer; MashStep keeps the sparge as a
        # mash rest.
        sparge_description = (
            "Sparge step type for recipe creation: SpargeStep heats the HLT to the "
            "sparge temperature and leaves both pumps to you, for a fly or a batch "
            "sparge; MashStep runs the sparge as a mash rest, as before"
        )
        if sparge_step is None:
            logger.info("INIT Sparge Step Type")
            try:
                await self.cbpi.config.add(
                    "steps_sparge",
                    "SpargeStep",
                    type=ConfigType.STEP,
                    description=sparge_description,
                    source="steps",
                )
            except:
                logger.warning("Unable to update database")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                await self.cbpi.config.add(
                    "steps_sparge",
                    sparge_step,
                    type=ConfigType.STEP,
                    description=sparge_description,
                    source="steps",
                )

        if mashout_step is None:
            logger.info("INIT MashOut Step Type")
            try:
                await self.cbpi.config.add(
                    "steps_mashout",
                    "",
                    type=ConfigType.STEP,
                    description="MashOut step type",
                    source="steps",
                )
            except:
                logger.warning("Unable to update database")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                await self.cbpi.config.add(
                    "steps_mashout",
                    mashout_step,
                    type=ConfigType.STEP,
                    description="MashOut step type",
                    source="steps",
                )

        if boil_step is None:
            logger.info("INIT Boil Step Type")
            try:
                await self.cbpi.config.add(
                    "steps_boil",
                    "",
                    type=ConfigType.STEP,
                    description="Boil step type",
                    source="steps",
                )
            except:
                logger.warning("Unable to update database")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                await self.cbpi.config.add(
                    "steps_boil",
                    boil_step,
                    type=ConfigType.STEP,
                    description="Boil step type",
                    source="steps",
                )

        if max_dashboard_number is None:
            logger.info("INIT Max Dashboard Numbers for multiple dashboards")
            try:
                await self.cbpi.config.add(
                    "max_dashboard_number",
                    4,
                    type=ConfigType.SELECT,
                    description="Max Number of Dashboards",
                    source="craftbeerpi",
                    options=[
                        {"label": "1", "value": 1},
                        {"label": "2", "value": 2},
                        {"label": "3", "value": 3},
                        {"label": "4", "value": 4},
                        {"label": "5", "value": 5},
                        {"label": "6", "value": 6},
                        {"label": "7", "value": 7},
                        {"label": "8", "value": 8},
                        {"label": "9", "value": 9},
                        {"label": "10", "value": 10},
                    ],
                )

            except:
                logger.warning("Unable to update database")

        if current_dashboard_number is None:
            logger.info("INIT Current Dashboard Number")
            try:
                await self.cbpi.config.add(
                    "current_dashboard_number",
                    1,
                    type=ConfigType.NUMBER,
                    description="Number of current Dashboard",
                    source="hidden",
                )
            except:
                logger.warning("Unable to update database")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                await self.cbpi.config.add(
                    "current_dashboard_number",
                    current_dashboard_number,
                    type=ConfigType.NUMBER,
                    description="Number of current Dashboard",
                    source="hidden",
                )

        ## Check if AtuoMode for Steps is in config

        if AutoMode is None:
            logger.info("INIT AutoMode")
            try:
                await self.cbpi.config.add(
                    "AutoMode",
                    "Yes",
                    type=ConfigType.SELECT,
                    description="Use AutoMode in steps",
                    source="steps",
                    options=[
                        {"label": "Yes", "value": "Yes"},
                        {"label": "No", "value": "No"},
                    ],
                )

            except:
                logger.warning("Unable to update config")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                await self.cbpi.config.add(
                    "AutoMode",
                    AutoMode,
                    type=ConfigType.SELECT,
                    description="Use AutoMode in steps",
                    source="steps",
                    options=[
                        {"label": "Yes", "value": "Yes"},
                        {"label": "No", "value": "No"},
                    ],
                )

        ## Check if AddMashInStep for Steps is in config

        if AddMashIn is None:
            logger.info("INIT AddMashInStep")
            try:
                await self.cbpi.config.add(
                    "AddMashInStep",
                    "Yes",
                    type=ConfigType.SELECT,
                    description="Add MashIn Step automatically if not defined in recipe",
                    source="steps",
                    options=[
                        {"label": "Yes", "value": "Yes"},
                        {"label": "No", "value": "No"},
                    ],
                )

            except:
                logger.warning("Unable to update config")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                await self.cbpi.config.add(
                    "AddMashInStep",
                    AddMashIn,
                    type=ConfigType.SELECT,
                    description="Add MashIn Step automatically if not defined in recipe",
                    source="steps",
                    options=[
                        {"label": "Yes", "value": "Yes"},
                        {"label": "No", "value": "No"},
                    ],
                )

        # ImportAssist adds a Mash Out before sparge or boil when the recipe has
        # mash steps and no mash-out or rest already at 168 F / 76 C.
        mash_out_description = (
            "Yes: when an imported recipe has mash steps and no Mash Out (or rest at 168 °F / 76 °C), "
            "add one: the mash heated to 168 °F (76 °C) and held 10 minutes, right before the sparge "
            "(or before the boil when there is no sparge step). No: only the recipe's own steps")
        if AddMashOut is None or CONFIG_STATUS is None or CONFIG_STATUS != self.version:
            if AddMashOut is None:
                logger.info("INIT AddMashOutStep")
            try:
                await self.cbpi.config.add(
                    "AddMashOutStep",
                    AddMashOut if AddMashOut is not None else "Yes",
                    type=ConfigType.SELECT,
                    description=mash_out_description,
                    source="steps",
                    options=[
                        {"label": "Yes", "value": "Yes"},
                        {"label": "No", "value": "No"},
                    ],
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("Unable to update config: %s", e)

        # ImportAssist adds a Sparge step on the HLT before Boil Step when an
        # imported recipe omits sparge and its own water numbers show mash water
        # is less than boil volume. Full-volume no-sparge files get a notice instead.
        sparge_add_description = (
            "Yes: on a HERMS, when an imported recipe has mash and boil steps without a sparge step and "
            "its mash water is less than its boil volume, add a Sparge step on the HLT at 168 °F (76 °C) "
            "for 40 minutes. Full-volume no-sparge files are left no-sparge with a notice. No: never add a sparge step")
        if AddSparge is None or CONFIG_STATUS is None or CONFIG_STATUS != self.version:
            if AddSparge is None:
                logger.info("INIT AddSpargeStep")
            try:
                await self.cbpi.config.add(
                    "AddSpargeStep",
                    AddSparge if AddSparge is not None else "Yes",
                    type=ConfigType.SELECT,
                    description=sparge_add_description,
                    source="steps",
                    options=[
                        {"label": "Yes", "value": "Yes"},
                        {"label": "No", "value": "No"},
                    ],
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("Unable to update config: %s", e)

        # On a HERMS the strike water heats in the HLT before MashIn, which a
        # recipe file has no step for: a Heat strike water step, a BrewStart,
        # goes first (cbpi/controller/strike_water_step.py). Description and
        # options refreshed with each version.
        AddStrikeWater = self.cbpi.config.get("AddStrikeWaterStep", None)
        strike_water_description = (
            "Yes: on a HERMS, where the mash is heated through the HLT, a recipe starts with Heat strike water, a "
            "BrewStart that heats the strike water in the HLT and holds it until you press NEXT. Every import adds "
            "it, LOAD adds it to a recipe that has no BrewStart and no MashIn on the HLT, and the Recipe Book's "
            "recipes got it once, a copy of the book kept beside it. With no time, it heats as soon as its step "
            "starts. Set a time on Brew Day to have the water ready later. No: recipes as they are")
        if AddStrikeWater is None or CONFIG_STATUS is None or CONFIG_STATUS != self.version:
            if AddStrikeWater is None:
                logger.info("INIT AddStrikeWaterStep")
            try:
                await self.cbpi.config.add(
                    "AddStrikeWaterStep",
                    AddStrikeWater if AddStrikeWater is not None else "Yes",
                    type=ConfigType.SELECT,
                    description=strike_water_description,
                    source="steps",
                    options=[
                        {"label": "Yes", "value": "Yes"},
                        {"label": "No", "value": "No"},
                    ],
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("Unable to update config: %s", e)

        # What the grain keeps of the water, which a BeerXML file has no field
        # for: with a recipe's volume before the boil, the HLT's water for a new
        # BrewStart (the recipe pages work it out). In the brewery's units. The
        # description is refreshed with each version; a saved value is kept.
        if TEMP_UNIT == "F":
            default_grain_absorption = 0.12
            grain_absorption_description = (
                "Water the grain keeps, in gallons per pound of grain: 0.12 to start with. With a recipe's "
                "volume before the boil, from its BeerSmith file, it gives the HLT's water for a new BrewStart. "
                "BeerSmith keeps yours in its equipment profile, as Grain Absorption in fl oz per oz: divide "
                "that by 8.")
        else:
            default_grain_absorption = 1.0
            grain_absorption_description = (
                "Water the grain keeps, in litres per kilogram of grain: 1.0 to start with. With a recipe's "
                "volume before the boil, from its BeerSmith file, it gives the HLT's water for a new BrewStart.")
        if GrainAbsorption is None or CONFIG_STATUS is None or CONFIG_STATUS != self.version:
            if GrainAbsorption is None:
                logger.info("INIT GRAIN_ABSORPTION")
            try:
                await self.cbpi.config.add(
                    "GRAIN_ABSORPTION",
                    GrainAbsorption if GrainAbsorption is not None else default_grain_absorption,
                    type=ConfigType.NUMBER,
                    description=grain_absorption_description,
                    source="steps",
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("Unable to update config: %s", e)

        # How the times of day CraftBeerPi writes for people are shown
        # (cbpi.api.timefmt). The description and options are refreshed with
        # each version; a saved value is kept.
        if ClockFormat is None or CONFIG_STATUS is None or CONFIG_STATUS != self.version:
            if ClockFormat is None:
                logger.info("INIT CLOCK_FORMAT")
            try:
                await self.cbpi.config.add(
                    timefmt.SETTING,
                    ClockFormat if ClockFormat is not None else timefmt.DEFAULT,
                    type=ConfigType.SELECT,
                    description=timefmt.DESCRIPTION,
                    source="craftbeerpi",
                    options=[{"label": f, "value": f} for f in timefmt.FORMATS],
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("Unable to update config: %s", e)

        ## Check if Brewfather UserID is in config

        if bfuserid is None:
            logger.info("INIT Brewfather User ID")
            try:
                await self.cbpi.config.add(
                    "brewfather_user_id",
                    "",
                    type=ConfigType.STRING,
                    description="Brewfather User ID",
                    source="craftbeerpi",
                )
            except:
                logger.warning("Unable to update config")

        ## Check if Brewfather API Key is in config

        if bfapikey is None:
            logger.info("INIT Brewfather API Key")
            try:
                await self.cbpi.config.add(
                    "brewfather_api_key",
                    "",
                    type=ConfigType.STRING,
                    description="Brewfather API Key",
                    source="craftbeerpi",
                )
            except:
                logger.warning("Unable to update config")

        ## Check if Brewfather API Key is in config

        if bflistlength is None:
            logger.info("INIT Brewfather Recipe List Length")
            try:
                await self.cbpi.config.add(
                    "brewfather_list_length",
                    50,
                    type=ConfigType.SELECT,
                    description="Brewfather Recipe List length",
                    source="craftbeerpi",
                    options=[
                        {"label": "5", "value": 5},
                        {"label": "10", "value": 10},
                        {"label": "25", "value": 25},
                        {"label": "50", "value": 50},
                        {"label": "100", "value": 100},
                    ],
                )
            except:
                logger.warning("Unable to update config")

        ## Check if Brewfather API Key is in config

        if RecipeCreationPath is None:
            logger.info("INIT Recipe Creation Path")
            try:
                await self.cbpi.config.add(
                    "RECIPE_CREATION_PATH",
                    "upload",
                    type=ConfigType.STRING,
                    description="API path to creation plugin. Default: upload . CHANGE ONLY IF USING A RECIPE CREATION PLUGIN",
                    source="craftbeerpi",
                )
            except:
                logger.warning("Unable to update config")

        ## Check if  Kettle for Boil, Whirlpool and Cooldown is in config

        if BoilKettle is None:
            logger.info("INIT BoilKettle")
            try:
                await self.cbpi.config.add(
                    "BoilKettle",
                    "",
                    type=ConfigType.KETTLE,
                    description="Define Kettle that is used for Boil, Whirlpool and Cooldown. If not selected, MASH_TUN will be used",
                    source="steps",
                )
            except:
                logger.warning("Unable to update config")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                await self.cbpi.config.add(
                    "BoilKettle",
                    BoilKettle,
                    type=ConfigType.KETTLE,
                    description="Define Kettle that is used for Boil, Whirlpool and Cooldown. If not selected, MASH_TUN will be used",
                    source="steps",
                )

        if MASH_TUN is None:
            logger.info("INIT MASH_TUN")
            try:
                await self.cbpi.config.add(
                    "MASH_TUN",
                    "",
                    type=ConfigType.KETTLE,
                    description="Default Mash Tun",
                    source="steps",
                )
            except:
                logger.warning("Unable to update config")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                await self.cbpi.config.add(
                    "MASH_TUN",
                    MASH_TUN,
                    type=ConfigType.KETTLE,
                    description="Default Mash Tun",
                    source="steps",
                )

        ## Check if CSV logfiles is on config
        if logfiles is None:
            logger.info("INIT CSV logfiles")
            try:
                await self.cbpi.config.add(
                    "CSVLOGFILES",
                    "Yes",
                    type=ConfigType.SELECT,
                    description="Write sensor data to csv logfiles (enabling requires restart)",
                    source="craftbeerpi",
                    options=[
                        {"label": "Yes", "value": "Yes"},
                        {"label": "No", "value": "No"},
                    ],
                )
            except:
                logger.warning("Unable to update config")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                try:
                    await self.cbpi.config.add(
                        "CSVLOGFILES",
                        logfiles,
                        type=ConfigType.SELECT,
                        description="Write sensor data to csv logfiles (enabling requires restart)",
                        source="craftbeerpi",
                        options=[
                            {"label": "Yes", "value": "Yes"},
                            {"label": "No", "value": "No"},
                        ],
                    )
                except:
                    logger.warning("Unable to update config")

        ## Check if influxdb is on config
        if influxdb is None:
            logger.info("INIT Influxdb")
            try:
                await self.cbpi.config.add(
                    "INFLUXDB",
                    "No",
                    type=ConfigType.SELECT,
                    description="Write sensor data to influxdb (enabling requires restart)",
                    source="craftbeerpi",
                    options=[
                        {"label": "Yes", "value": "Yes"},
                        {"label": "No", "value": "No"},
                    ],
                )
            except:
                logger.warning("Unable to update config")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                try:
                    await self.cbpi.config.add(
                        "INFLUXDB",
                        influxdb,
                        type=ConfigType.SELECT,
                        description="Write sensor data to influxdb (enabling requires restart)",
                        source="craftbeerpi",
                        options=[
                            {"label": "Yes", "value": "Yes"},
                            {"label": "No", "value": "No"},
                        ],
                    )
                except:
                    logger.warning("Unable to update config")

        ## Check if influxdbport is in config and remove it as it is obsolete
        if influxdbport is not None:
            logger.warning("Remove obsolete Influxdbport config parameter")
            try:
                await self.cbpi.config.remove("INFLUXDBPORT")
            except:
                logger.warning("Unable to update config")

        ## Check if influxdbaddr is in config
        if influxdbaddr is None:
            logger.info("INIT Influxdbaddr")
            try:
                await self.cbpi.config.add(
                    "INFLUXDBADDR",
                    "http://localhost:8086",
                    type=ConfigType.STRING,
                    description="URL Address of your influxdb server incl. http:// and port, e.g. http://localhost:8086 (If INFLUXDBCLOUD set to Yes use URL Address of your influxdb cloud server)",
                    source="craftbeerpi",
                )
            except:
                logger.warning("Unable to update config")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                try:
                    await self.cbpi.config.add(
                        "INFLUXDBADDR",
                        influxdbaddr,
                        type=ConfigType.STRING,
                        description="URL Address of your influxdb server incl. http:// and port, e.g. http://localhost:8086 (If INFLUXDBCLOUD set to Yes use URL Address of your influxdb cloud server)",
                        source="craftbeerpi",
                    )
                except:
                    logger.warning("Unable to update config")

        ## Check if influxdbname is in config
        if influxdbname is None:
            logger.info("INIT Influxdbname")
            try:
                await self.cbpi.config.add(
                    "INFLUXDBNAME",
                    "cbpi4",
                    type=ConfigType.STRING,
                    description="Name of your influxdb database name (If INFLUXDBCLOUD set to Yes use bucket of your influxdb cloud database)",
                    source="craftbeerpi",
                )
            except:
                logger.warning("Unable to update config")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                try:
                    await self.cbpi.config.add(
                        "INFLUXDBNAME",
                        influxdbname,
                        type=ConfigType.STRING,
                        description="Name of your influxdb database name (If INFLUXDBCLOUD set to Yes use bucket of your influxdb cloud database)",
                        source="craftbeerpi",
                    )
                except:
                    logger.warning("Unable to update config")

        ## Check if influxduser is in config
        if influxdbuser is None:
            logger.info("INIT Influxdbuser")
            try:
                await self.cbpi.config.add(
                    "INFLUXDBUSER",
                    " ",
                    type=ConfigType.STRING,
                    description="User name for your influxdb database (only if required)(If INFLUXDBCLOUD set to Yes use organisation of your influxdb cloud database)",
                    source="craftbeerpi",
                )
            except:
                logger.warning("Unable to update config")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                try:
                    await self.cbpi.config.add(
                        "INFLUXDBUSER",
                        influxdbuser,
                        type=ConfigType.STRING,
                        description="User Name for your influxdb database (only if required)(If INFLUXDBCLOUD set to Yes use organisation of your influxdb cloud database)",
                        source="craftbeerpi",
                    )
                except:
                    logger.warning("Unable to update config")

        ## Check if influxdpwd is in config
        if influxdbpwd is None:
            logger.info("INIT Influxdbpwd")
            try:
                await self.cbpi.config.add(
                    "INFLUXDBPWD",
                    " ",
                    type=ConfigType.STRING,
                    description="Password for your influxdb database (only if required)(If INFLUXDBCLOUD set to Yes use token of your influxdb cloud database)",
                    source="craftbeerpi",
                )
            except:
                logger.warning("Unable to update config")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                try:
                    await self.cbpi.config.add(
                        "INFLUXDBPWD",
                        influxdbpwd,
                        type=ConfigType.STRING,
                        description="Password for your influxdb database (only if required)(If INFLUXDBCLOUD set to Yes use token of your influxdb cloud database)",
                        source="craftbeerpi",
                    )
                except:
                    logger.warning("Unable to update config")

        ## Check if influxdb cloud is on config
        if influxdbcloud is None:
            logger.info("INIT influxdbcloud")
            try:
                await self.cbpi.config.add(
                    "INFLUXDBCLOUD",
                    "No",
                    type=ConfigType.SELECT,
                    description="Write sensor data to influxdb cloud (INFLUXDB must set to Yes)",
                    source="craftbeerpi",
                    options=[
                        {"label": "Yes", "value": "Yes"},
                        {"label": "No", "value": "No"},
                    ],
                )
            except:
                logger.warning("Unable to update config")

                ## Check if influxdbname is in config
        if influxdbmeasurement is None:
            logger.info("INIT Influxdb measurementname")
            try:
                await self.cbpi.config.add(
                    "INFLUXDBMEASUREMENT",
                    "measurement",
                    type=ConfigType.STRING,
                    description="Name of the measurement in your INFLUXDB database (default: measurement)",
                    source="craftbeerpi",
                )
            except:
                logger.warning("Unable to update config")

        if mqttupdate is None:
            logger.info("INIT MQTT update frequency for Kettles and Fermenters")
            try:
                await self.cbpi.config.add(
                    "MQTTUpdate",
                    0,
                    type=ConfigType.SELECT,
                    description="Forced MQTT Update frequency in s for Kettle and Fermenter (no changes in payload required). Restart required after change",
                    source="craftbeerpi",
                    options=[
                        {"label": "30", "value": 30},
                        {"label": "60", "value": 60},
                        {"label": "120", "value": 120},
                        {"label": "300", "value": 300},
                        {"label": "Never", "value": 0},
                    ],
                )
            except:
                logger.warning("Unable to update database")

        ## Check if PRESSURE_UNIT is in config
        if PRESSURE_UNIT is None:
            logger.info("INIT PRESSURE_UNIT")
            try:
                await self.cbpi.config.add(
                    "PRESSURE_UNIT",
                    "kPa",
                    type=ConfigType.SELECT,
                    description="Set unit for pressure",
                    source="craftbeerpi",
                    options=[
                        {"label": "kPa", "value": "kPa"},
                        {"label": "PSI", "value": "PSI"},
                    ],
                )
            except:
                logger.warning("Unable to update config")

        # check if SENSOR_LOG_BACKUP_COUNT exists in config
        if SENSOR_LOG_BACKUP_COUNT is None:
            logger.info("INIT SENSOR_LOG_BACKUP_COUNT")
            try:
                await self.cbpi.config.add(
                    "SENSOR_LOG_BACKUP_COUNT",
                    3,
                    type=ConfigType.NUMBER,
                    description="Max. number of backup logs",
                    source="craftbeerpi",
                )
            except:
                logger.warning("Unable to update database")

        # check if SENSOR_LOG_MAX_BYTES exists in config
        if SENSOR_LOG_MAX_BYTES is None:
            logger.info("Init maximum size of sensor logfiles")
            try:
                await self.cbpi.config.add(
                    "SENSOR_LOG_MAX_BYTES",
                    100000,
                    type=ConfigType.NUMBER,
                    description="Max. number of bytes in sensor logs",
                    source="craftbeerpi",
                )
            except:
                logger.warning("Unable to update database")

        # Check if slow_pipe_animation is in config
        if slow_pipe_animation is None:
            logger.info("INIT slow_pipe_animation")
            try:
                await self.cbpi.config.add(
                    "slow_pipe_animation",
                    "Yes",
                    type=ConfigType.SELECT,
                    description="Slow down dashboard pipe animation taking up close to 100% of the CPU's capacity",
                    source="craftbeerpi",
                    options=[
                        {"label": "Yes", "value": "Yes"},
                        {"label": "No", "value": "No"},
                    ],
                )
            except:
                logger.warning("Unable to update config")

        ## Check if NOTIFY_ON_ERROR is in config
        if PID_LOGGING is None:
            logger.info("INIT PID_LOGGING")
            try:
                await self.cbpi.config.add(
                    "PID_LOGGING",
                    "No",
                    type=ConfigType.SELECT,
                    description=(
                        "Record what the control logics ask for - element duty "
                        "and setpoint - alongside the temperatures, so a PID "
                        "can be judged after the brew. Off by default; it "
                        "writes extra log data."
                    ),
                    source="craftbeerpi",
                    options=[
                        {"label": "Yes", "value": "Yes"},
                        {"label": "No", "value": "No"},
                    ],
                )
            except:
                logger.warning("Unable to update config")

        if NOTIFY_ON_ERROR is None:
            logger.info("INIT NOTIFY_ON_ERROR")
            try:
                await self.cbpi.config.add(
                    "NOTIFY_ON_ERROR",
                    "No",
                    type=ConfigType.SELECT,
                    description="Send Notification on Logging Error",
                    source="craftbeerpi",
                    options=[
                        {"label": "Yes", "value": "Yes"},
                        {"label": "No", "value": "No"},
                    ],
                )
            except:
                logger.warning("Unable to update config")

        ## Check if PLAY_BUZZER is in config
        if PLAY_BUZZER is None:
            logger.info("INIT PLAY_BUZZER")
            try:
                await self.cbpi.config.add(
                    "PLAY_BUZZER",
                    "No",
                    type=ConfigType.SELECT,
                    description="Play buzzer sound in Web interface on Notifications",
                    source="craftbeerpi",
                    options=[
                        {"label": "Yes", "value": "Yes"},
                        {"label": "No", "value": "No"},
                    ],
                )
            except:
                logger.warning("Unable to update config")

        if ConfirmBeforeBoil is None:
            logging.info("INIT CONFIRM_BEFORE_BOIL")
            try:
                await self.cbpi.config.add(
                    "CONFIRM_BEFORE_BOIL",
                    "Yes",
                    type=ConfigType.SELECT,
                    description="Ask before heating the boil kettle. A mash step "
                                "advances the moment its timer ends, which can "
                                "energize the boil element before the wort has "
                                "been transferred.",
                    source="steps",
                    options=[
                        {"label": "Yes", "value": "Yes"},
                        {"label": "No", "value": "No"},
                    ],
                )
                ConfirmBeforeBoil = self.cbpi.config.get("CONFIRM_BEFORE_BOIL", "Yes")
            except Exception:
                logging.warning("Unable to update database")

        # The HLT pump runs while BrewStart heats the strike water, and is asked
        # for when anything else heats the HLT before the sparge, so the water
        # does not stratify. See cbpi/extension/hltpump. Description
        # and options refreshed with each version; the saved value is kept.
        if HltPumpWithHeat is None or CONFIG_STATUS is None or CONFIG_STATUS != self.version:
            if HltPumpWithHeat is None:
                logging.info("INIT HLT_PUMP_WITH_HEAT")
            try:
                await self.cbpi.config.add(
                    "HLT_PUMP_WITH_HEAT",
                    HltPumpWithHeat if HltPumpWithHeat is not None else "Yes",
                    type=ConfigType.SELECT,
                    description="While BrewStart heats the strike water, start "
                                "the HLT pump (the HLT kettle's agitator) with "
                                "the heat, so the water does not settle into hot "
                                "and cool layers; nobody may be there, so a "
                                "BrewStart step that waits for its time asks you "
                                "to check the pump and its valves. When anything else starts "
                                "heating the HLT before the sparge - its AUTO "
                                "under another step, or the mash tun's HERMS - "
                                "you are asked to start the HLT pump instead, "
                                "once a step. Never for the HLT element switched "
                                "on by hand: the pump may not be primed, or its "
                                "hoses in place. It is left running when the "
                                "heating stops, and you can still stop it. No: "
                                "nothing starts the HLT pump or asks for it.",
                    source="steps",
                    options=[
                        {"label": "Yes", "value": "Yes"},
                        {"label": "No", "value": "No"},
                    ],
                )
            except Exception:
                logging.warning("Unable to update database")

        # The brew-day screen warns that a pump it switched off may still run
        # when the rig has an override switch for it, which CraftBeerPi cannot
        # see: on the rig, the HLT pump, Recirc_PUMP.
        if BrewdayOverrideActor is None:
            logging.info("INIT BREWDAY_OVERRIDE_ACTOR")
            try:
                await self.cbpi.config.add(
                    "BREWDAY_OVERRIDE_ACTOR",
                    "",
                    type=ConfigType.ACTOR,
                    description="Brew-day screen: a switch with its own override "
                                "switch on the rig, which can run it whatever "
                                "CraftBeerPi says. The screen then warns that "
                                "it may still run after it is switched off. "
                                "(default: None)",
                    source="craftbeerpi",
                )
            except Exception:
                logging.warning("Unable to update database")

        # The names the brew-day screen offers for a timer. TimersController reads it.
        # Added only when it isn't there: config.get() takes a blank setting for a missing one,
        # and adding it again would put the usual names back over a blank list.
        if "BREWDAY_TIMER_NAMES" not in self.cbpi.config.cache:
            logging.info("INIT BREWDAY_TIMER_NAMES")
            try:
                await self.cbpi.config.add(
                    "BREWDAY_TIMER_NAMES",
                    "Hop stand, Yeast, Vorlauf",
                    type=ConfigType.STRING,
                    description="Brew-day screen: names to pick with one tap "
                                "when you add or change a timer, separated by "
                                "commas, up to 24 characters each. The first "
                                "six show, in this order. You can still type "
                                "any name on brew day. Blank shows none. "
                                "(default: Hop stand, Yeast, Vorlauf)",
                    source="craftbeerpi",
                )
            except Exception:
                logging.warning("Unable to update database")

        # The timers' alarm sound, chosen in Settings. The brew-day screen plays it (brewday/alarm.js).
        # Added when missing; its description and choices are brought up to date with each version.
        alarm_options = [
            {"label": "Kitchen timer", "value": "kitchen"},
            {"label": "Alarm", "value": "alarm"},
            {"label": "High beep", "value": "high"},
            {"label": "Soft ping", "value": "soft"},
        ]
        alarm_entry = self.cbpi.config.cache.get("BREWDAY_ALARM_SOUND")
        alarm_now = getattr(alarm_entry, "value", None)
        if alarm_entry is None or CONFIG_STATUS is None or CONFIG_STATUS != self.version:
            if alarm_entry is None:
                logging.info("INIT BREWDAY_ALARM_SOUND")
            try:
                await self.cbpi.config.add(
                    "BREWDAY_ALARM_SOUND",
                    alarm_now if alarm_now in [o["value"] for o in alarm_options] else "kitchen",
                    type=ConfigType.SELECT,
                    description="Brew-day screen: the sound of a timer that has run out, played every 3 seconds "
                                "until you answer it; a new message plays its first two beeps. Kitchen timer: four "
                                "quick, bright beeps. Alarm: a fuller, lower tone, three beeps then two. High beep: "
                                "three high, pure beeps, the soft ping at full strength. Soft ping: the first sound, "
                                "quiet. Switching SOUND on at the screen makes no sound. (default: Kitchen timer)",
                    source="craftbeerpi",
                    options=alarm_options,
                )
            except Exception:
                logging.warning("Unable to update database")

        # The liquid in each vessel on the brew-day screen's drawing (design/brewday LEVELS.md). Added when missing,
        # as Yes; its description and choices are brought up to date with each version, the saved value kept.
        levels_entry = self.cbpi.config.cache.get("BREWDAY_LEVELS")
        levels_now = getattr(levels_entry, "value", None)
        if levels_entry is None or CONFIG_STATUS is None or CONFIG_STATUS != self.version:
            if levels_entry is None:
                logging.info("INIT BREWDAY_LEVELS")
            try:
                await self.cbpi.config.add(
                    "BREWDAY_LEVELS",
                    levels_now if levels_now in ("Yes", "No") else "Yes",
                    type=ConfigType.SELECT,
                    description="Brew-day screen: show the liquid in each vessel, a faint tint in the drawing worked "
                                "out from the recipe and its steps, or a volume typed into BrewScribe, marked READ. "
                                "No draws nothing for it and doesn't ask BrewScribe for the volumes. (default: Yes)",
                    source="craftbeerpi",
                    options=[
                        {"label": "Yes", "value": "Yes"},
                        {"label": "No", "value": "No"},
                    ],
                )
            except Exception:
                logging.warning("Unable to update database")

        # The warnings about liquid levels (cbpi.api.level_warnings): Yes says them, No says none, for a brew day where
        # the brewer watches the vessels himself. Added when missing, as Yes; kept as BREWDAY_LEVELS is.
        warn_entry = self.cbpi.config.cache.get(level_warnings.SETTING)
        warn_now = getattr(warn_entry, "value", None)
        if warn_entry is None or CONFIG_STATUS is None or CONFIG_STATUS != self.version:
            if warn_entry is None:
                logging.info("INIT %s", level_warnings.SETTING)
            try:
                await self.cbpi.config.add(
                    level_warnings.SETTING,
                    warn_now if warn_now in ("Yes", "No") else "Yes",
                    type=ConfigType.SELECT,
                    description="Warn about liquid levels: HLT water that leaves the HLT under its least water or is "
                                "less than the mash water, a recipe that needs more than a vessel holds, and MIN in "
                                "the brew-day screen's drawing. No says none of them and draws no MIN; nothing is "
                                "refused either way. (default: Yes)",
                    source="craftbeerpi",
                    options=[
                        {"label": "Yes", "value": "Yes"},
                        {"label": "No", "value": "No"},
                    ],
                )
            except Exception:
                logging.warning("Unable to update database")

        if ActorInterlock is None:
            logging.info("INIT ACTOR_INTERLOCK_GROUPS")
            try:
                await self.cbpi.config.add(
                    "ACTOR_INTERLOCK_GROUPS",
                    "",
                    type=ConfigType.STRING,
                    description="Advanced. Only needed if ACTOR_INTERLOCK_MODE "
                                "cannot express your rig. Actor NAMES that must "
                                "never be on together, e.g. 'HLT Heater,Boil "
                                "Heater'; separate groups with ';'. Renaming an "
                                "actor silently breaks this, so prefer the mode "
                                "setting above.",
                    source="craftbeerpi",
                )
                ActorInterlock = self.cbpi.config.get("ACTOR_INTERLOCK_GROUPS", "")
            except Exception:
                logging.warning("Unable to update database")

        if ActorInterlockMode is None:
            logging.info("INIT ACTOR_INTERLOCK_MODE")
            try:
                await self.cbpi.config.add(
                    "ACTOR_INTERLOCK_MODE",
                    "Off",
                    type=ConfigType.SELECT,
                    description="Prevent two heating elements running at once. "
                                "'One heating element at a time' uses the "
                                "heaters your kettles already name, so there is "
                                "nothing to type and renaming an actor cannot "
                                "break it. Leave 'Off' if your supply can run "
                                "both elements together.",
                    source="craftbeerpi",
                    options=[
                        {"label": "Off", "value": "Off"},
                        {
                            "label": "One heating element at a time",
                            "value": "One heating element at a time",
                        },
                    ],
                )
                ActorInterlockMode = self.cbpi.config.get(
                    "ACTOR_INTERLOCK_MODE", "Off"
                )
            except Exception:
                logging.warning("Unable to update database")

        if BoilAutoTimer is None:
            logging.info("INIT BoilAutoTimer")
            try:
                await self.cbpi.config.add(
                    "BoilAutoTimer",
                    "No",
                    type=ConfigType.SELECT,
                    description="Start Boil timer automatically if Temp does not change for 5 Minutes and is above 95C/203F",
                    source="steps",
                    options=[
                        {"label": "Yes", "value": "Yes"},
                        {"label": "No", "value": "No"},
                    ],
                )

                BoilAutoTimer = self.cbpi.config.get("BoilAutoTimer", "No")
            except:
                logging.warning("Unable to update database")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                await self.cbpi.config.add(
                    "BoilAutoTimer",
                    BoilAutoTimer,
                    type=ConfigType.SELECT,
                    description="Start Boil timer automatically if Temp does not change for 5 Minutes and is above 95C/203F",
                    source="steps",
                    options=[
                        {"label": "Yes", "value": "Yes"},
                        {"label": "No", "value": "No"},
                    ],
                )

        if current_grid is None:
            logger.info("INIT Current Dashboard Number")
            try:
                await self.cbpi.config.add(
                    "current_grid",
                    5,
                    type=ConfigType.NUMBER,
                    description="Dashboard Grid Width",
                    source="hidden",
                )
            except:
                logger.warning("Unable to update database")
        else:
            if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
                await self.cbpi.config.add(
                    "current_grid",
                    current_grid,
                    type=ConfigType.NUMBER,
                    description="Dashboard Grid Width",
                    source="hidden",
                )

        # Check if CustomSVG props are correct for latest functionality (Widget dependent on acxtor state -> UI >= 0.3.14.a8)
        plugin_list = await self.cbpi.plugin.load_plugin_list("cbpi4gui")
        try:
            version = plugin_list[0].get("Version", "not detected")
        except:
            version = "not detected"

        logging.info(f"GUI Version: {version}")
        try:
            dashboard_files = glob.glob(
                self.cbpi.config_folder.get_dashboard_path("cbpi_dashboard*.json")
            )
            write = False

            for dashboard_file in dashboard_files:
                with open(dashboard_file, "r") as file:
                    data = json.load(file)

                for id in data["elements"]:
                    if id["type"] == "CustomSVG":
                        try:
                            testoff = id["props"]["WidgetOff"]
                        except:
                            id["props"]["WidgetOff"] = id["props"]["name"]
                            write = True
                        try:
                            teston = id["props"]["WidgetOn"]
                        except:
                            try:
                                id["props"]["WidgetOn"] = id["props"]["nameon"]
                                write = True
                            except:
                                pass

                if write:
                    with open(dashboard_file, "w") as outfile:
                        json.dump(data, outfile, indent=4, sort_keys=True)
        except Exception as e:
            logging.error(e)

        if mqtt_offset is None:
            logging.info("INIT MQTT Offset in static config")
            try:
                static_config_file = glob.glob(
                    self.cbpi.config_folder.get_file_path("config.yaml")
                )
                data_to_append = {"mqtt_offset": False}
                self.append_to_yaml(static_config_file, data_to_append)
                pass
            except Exception as e:
                logging.error(e)
                logging.warning("Unable to update database")

        ## Check if influxdbname is in config
        if CONFIG_STATUS is None or CONFIG_STATUS != self.version:
            logger.warning("Setting Config Status")
            try:
                await self.cbpi.config.add(
                    "CONFIG_STATUS",
                    self.version,
                    type=ConfigType.STRING,
                    description="Status of the config file. Internal use for maintenance",
                    source="hidden",
                )
            except:
                logger.warning("Unable to update config")
        
        if MIN_MEMORY is None:
            logger.info("INIT MIN_MEMORY")
            try:
                await self.cbpi.config.add(
                    "MIN_MEMORY",
                    200,
                    type=ConfigType.NUMBER,
                    description="Minimum required memory in MB for CraftBeerPi to run properly",
                    source="craftbeerpi",
                )
            except:
                logger.warning("Unable to update database")


def setup(cbpi):
    cbpi.plugin.register("ConfigUpdate", ConfigUpdate)
    pass
