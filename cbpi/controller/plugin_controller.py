import importlib
import logging
import os
import pkgutil
import re
from importlib import import_module

from cbpi.api import *
from cbpi.utils.utils import load_config
from importlib_metadata import metadata, version

logger = logging.getLogger(__name__)


class PluginController:
    modules = {}
    types = {}

    def __init__(self, cbpi):
        self.cbpi = cbpi
        # Every extension registered (CBPiExtension), in the order they were: so CraftBeerPi.brewing_clock can tell
        # each that holds brewing-clock times when a simulator sets the clock back.
        self.extensions = []
        # The names the extensions were registered under, each once it was made without an error, and whether the
        # installed plugins have been loaded yet (load_plugins_from_evn): what brewscribe answers from.
        self.extension_names = set()
        self.plugins_loaded = False

    #: The name BrewScribe registers its extension under (cbpi4_BrewScribe's setup).
    BREWSCRIBE = "BrewScribe"

    @property
    def brewscribe(self):
        """Whether the BrewScribe plugin loaded: True or False once the installed plugins have been loaded, None before.
        The screens show BrewScribe's tab, ask it for readings and name it in their words only where it did."""
        if not getattr(self, "plugins_loaded", False):
            return None
        return self.BREWSCRIBE in getattr(self, "extension_names", ())

    def load_plugins(self):

        this_directory = os.sep.join(os.path.abspath(__file__).split(os.sep)[:-1])
        for filename in os.listdir(os.path.join(this_directory, "../extension")):
            if (
                os.path.isdir(os.path.join(this_directory, "../extension/") + filename)
                is False
                or filename == "__pycache__"
            ):
                continue
            try:
                logger.info("Trying to load plugin %s" % filename)
                data = load_config(
                    os.path.join(
                        this_directory, "../extension/%s/config.yaml" % filename
                    )
                )
                if data.get("active") is True and data.get("version") == 4:
                    self.modules[filename] = import_module(
                        "cbpi.extension.%s" % (filename)
                    )
                    self.modules[filename].setup(self.cbpi)
                    # logger.info("Plugin %s loaded successful" % filename)
                else:
                    logger.warning("Plugin %s is not supporting version 4" % filename)

            except Exception as e:

                logger.error(e)

    def load_plugins_from_evn(self):

        discovered_plugins = {
            name: importlib.import_module(name)
            for finder, name, ispkg in pkgutil.iter_modules()
            if name.startswith("cbpi") and len(name) > 4
        }

        self._warn_about_undiscoverable_plugins(discovered_plugins)

        for key, value in discovered_plugins.items():
            from importlib.metadata import version

            try:
                logger.info("Try to load plugin:  {} == {} ".format(key, version(key)))
                value.setup(self.cbpi)
                logger.info("Plugin {} loaded successfully".format(key))
            except Exception as e:
                logger.error("FAILED to load plugin {} ".format(key))
                logger.error(e)
        self.plugins_loaded = True
        logger.info("BrewScribe %s", "loaded" if self.brewscribe else "not loaded")

    def _warn_about_undiscoverable_plugins(self, discovered_plugins):
        """Report cbpi plugins that pip has installed but pkgutil cannot see.

        Plugin discovery walks pkgutil.iter_modules(), which does not pick up
        editable installs (pip install -e). Such a plugin is installed, shows up in
        pip list, and is simply never loaded - with nothing in the log to say so.
        Name them instead, along with the fix.
        """
        try:
            from importlib.metadata import distributions

            # The server itself ships as the 'cbpi4' distribution but imports as the
            # 'cbpi' module, so it never appears in discovery and must not be
            # reported as a missing plugin.
            core_distributions = {"cbpi4"}

            installed = {}
            for dist in distributions():
                name = (dist.metadata["Name"] or "").strip()
                if (
                    name.lower().startswith("cbpi")
                    and len(name) > 4
                    and name.lower() not in core_distributions
                ):
                    try:
                        top = (dist.read_text("top_level.txt") or "").split()
                    except Exception:  # noqa: BLE001 - optional metadata
                        top = []
                    installed[name] = top
        except Exception as e:
            logger.debug("Could not enumerate installed distributions: {}".format(e))
            return

        # Compared as pip compares names: a distribution and the package it
        # installs need not be spelled alike. cbpi4-BrewScribe installs
        # cbpi4_BrewScribe, and compared as written it would be reported "not
        # discovered" on every start while it loaded perfectly well.
        def normalise(name):
            return re.sub(r"[-_.]+", "-", name).lower()

        seen = {normalise(m) for m in discovered_plugins}
        missing = sorted(
            name for name, top in installed.items()
            if normalise(name) not in seen
            and not any(normalise(t) in seen for t in top)
        )
        for name in missing:
            logger.warning(
                "Plugin '%s' is installed but was not discovered, so it will not be "
                "loaded. This usually means it was installed with 'pip install -e' - "
                "reinstall it normally ('pip install %s') to make it discoverable.",
                name,
                name,
            )


    def register(self, name, clazz) -> None:
        """
        Register a new actor type
        :param name: actor name
        :param clazz: actor class
        :return: None
        """
        logger.debug("Register %s Class %s" % (name, clazz.__name__))

        if issubclass(clazz, CBPiActor):
            self.cbpi.actor.types[name] = self._parse_step_props(clazz, name)

        if issubclass(clazz, CBPiKettleLogic):
            self.cbpi.kettle.types[name] = self._parse_step_props(clazz, name)

        if issubclass(clazz, CBPiFermenterLogic):
            self.cbpi.fermenter.types[name] = self._parse_step_props(clazz, name)

        if issubclass(clazz, CBPiSensor):
            self.cbpi.sensor.types[name] = self._parse_step_props(clazz, name)

        if issubclass(clazz, CBPiStep):
            self.cbpi.step.types[name] = self._parse_step_props(clazz, name)

        if issubclass(clazz, CBPiFermentationStep):
            self.cbpi.fermenter.steptypes[name] = self._parse_step_props(clazz, name)

        if issubclass(clazz, CBPiExtension):
            self.c = clazz(self.cbpi)
            self.__dict__.setdefault("extensions", []).append(self.c)
            self.__dict__.setdefault("extension_names", set()).add(name)

    def _parse_property_object(self, p):
        result = self._parse_property_fields(p)
        # Emitted only when declared, so every property written before these
        # existed is described exactly as it was.
        if result is not None:
            for extra in ("show_if", "display_label"):
                value = getattr(p, extra, None)
                if value:
                    result[extra] = value
        return result

    def _parse_property_fields(self, p):
        # Date and Time are Texts underneath, so they are told apart first.
        if isinstance(p, (Property.Date, Property.Time)):
            return {
                "label": p.label,
                "type": "date" if isinstance(p, Property.Date) else "time",
                "configurable": p.configurable,
                "default_value": p.default_value,
                "description": p.description,
            }
        if isinstance(p, Property.Number):
            # min/max/step/unit are optional and may be absent entirely on a
            # Property.Number built by an older plugin or constructed by hand,
            # so they are read with getattr rather than attribute access. An
            # AttributeError here would take out the whole type listing and
            # every plugin would vanish from the interface.
            return {
                "label": p.label,
                "type": "number",
                "configurable": p.configurable,
                "description": p.description,
                "default_value": p.default_value,
                "unit": getattr(p, "unit", ""),
                "min": getattr(p, "min", None),
                "max": getattr(p, "max", None),
                "step": getattr(p, "step", None),
            }
        elif isinstance(p, Property.Text):
            return {
                "label": p.label,
                "type": "text",
                "configurable": p.configurable,
                "default_value": p.default_value,
                "description": p.description,
            }
        elif isinstance(p, Property.Select):
            result = {
                "label": p.label,
                "type": "select",
                "configurable": True,
                "options": p.options,
                "description": p.description,
            }
            # Only when declared - so a select without one is described as it
            # always was - for a new step's form to start from it.
            if getattr(p, "default_value", None) is not None:
                result["default_value"] = p.default_value
            return result
        elif isinstance(p, Property.Actor):
            return {
                "label": p.label,
                "type": "actor",
                "configurable": p.configurable,
                "description": p.description,
            }
        elif isinstance(p, Property.Sensor):
            return {
                "label": p.label,
                "type": "sensor",
                "configurable": p.configurable,
                "description": p.description,
            }
        elif isinstance(p, Property.Kettle):
            return {
                "label": p.label,
                "type": "kettle",
                "configurable": p.configurable,
                "description": p.description,
            }
        elif isinstance(p, Property.Fermenter):
            return {
                "label": p.label,
                "type": "fermenter",
                "configurable": p.configurable,
                "description": p.description,
            }

    def _parse_step_props(self, cls, name):

        result = {"name": name, "class": cls, "properties": [], "actions": []}

        if hasattr(cls, "cbpi_parameters"):
            parameters = []
            for p in cls.cbpi_parameters:
                parameters.append(self._parse_property_object(p))
            result["properties"] = parameters
        for method_name, method in cls.__dict__.items():
            if hasattr(method, "action"):
                key = method.__getattribute__("key")
                parameters = []
                for p in method.__getattribute__("parameters"):
                    parameters.append(self._parse_property_object(p))
                result["actions"].append(
                    {"method": method_name, "label": key, "parameters": parameters}
                )

        return result

    def _parse_props(self, cls):

        name = cls.__name__

        result = {"name": name, "class": cls, "properties": [], "actions": []}

        tmpObj = cls(cbpi=None, managed_fields=None)
        members = [
            attr
            for attr in dir(tmpObj)
            if not callable(getattr(tmpObj, attr)) and not attr.startswith("__")
        ]
        for m in members:
            if isinstance(tmpObj.__getattribute__(m), Property.Number):
                t = tmpObj.__getattribute__(m)
                result["properties"].append(
                    {
                        "name": m,
                        "label": t.label,
                        "type": "number",
                        "configurable": t.configurable,
                        "description": t.description,
                        "default_value": t.default_value,
                    }
                )
            elif isinstance(tmpObj.__getattribute__(m), Property.Text):
                t = tmpObj.__getattribute__(m)
                result["properties"].append(
                    {
                        "name": m,
                        "label": t.label,
                        "type": "text",
                        "configurable": t.configurable,
                        "default_value": t.default_value,
                        "description": t.description,
                    }
                )
            elif isinstance(tmpObj.__getattribute__(m), Property.Select):
                t = tmpObj.__getattribute__(m)
                result["properties"].append(
                    {
                        "name": m,
                        "label": t.label,
                        "type": "select",
                        "configurable": True,
                        "options": t.options,
                        "description": t.description,
                    }
                )
            elif isinstance(tmpObj.__getattribute__(m), Property.Actor):
                t = tmpObj.__getattribute__(m)
                result["properties"].append(
                    {
                        "name": m,
                        "label": t.label,
                        "type": "actor",
                        "configurable": t.configurable,
                        "description": t.description,
                    }
                )
            elif isinstance(tmpObj.__getattribute__(m), Property.Sensor):
                t = tmpObj.__getattribute__(m)
                result["properties"].append(
                    {
                        "name": m,
                        "label": t.label,
                        "type": "sensor",
                        "configurable": t.configurable,
                        "description": t.description,
                    }
                )
            elif isinstance(tmpObj.__getattribute__(m), Property.Kettle):
                t = tmpObj.__getattribute__(m)
                result["properties"].append(
                    {
                        "name": m,
                        "label": t.label,
                        "type": "kettle",
                        "configurable": t.configurable,
                        "description": t.description,
                    }
                )
            elif isinstance(tmpObj.__getattribute__(m), Property.Fermenter):
                t = tmpObj.__getattribute__(m)
                result["properties"].append(
                    {
                        "name": m,
                        "label": t.label,
                        "type": "fermenter",
                        "configurable": t.configurable,
                        "description": t.description,
                    }
                )

        for method_name, method in cls.__dict__.items():
            if hasattr(method, "action"):
                key = method.__getattribute__("key")
                parameters = method.__getattribute__("parameters")
                result["actions"].append(
                    {"method": method_name, "label": key, "parameters": parameters}
                )

        return result

    async def load_plugin_list(self, filter="cbpi"):
        result = []
        try:
            discovered_plugins = {
                name: importlib.import_module(name)
                for finder, name, ispkg in pkgutil.iter_modules()
                if name.startswith(filter) and len(name) > 4
            }
            for key, module in discovered_plugins.items():
                from importlib.metadata import version

                try:
                    from importlib.metadata import (distribution, metadata,
                                                    version)

                    meta = metadata(key)
                    result.append({row: meta[row] for row in list(metadata(key))})
                except Exception as e:
                    logger.error("FAILED to load plugin {} ".format(key))
                    logger.error(e)

        except Exception as e:
            logger.error(e)
            return []
        return result

    async def load_plugin_names(self, filter="cbpi"):
        result = []
        result.append(dict(label="All", value="All"))
        result.append(dict(label="craftbeerpi", value="craftbeerpi"))
        result.append(dict(label="steps", value="steps"))
        try:
            discovered_plugins = {
                name: importlib.import_module(name)
                for finder, name, ispkg in pkgutil.iter_modules()
                if name.startswith("cbpi") and len(name) > 4
            }
            for key, module in discovered_plugins.items():
                try:
                    meta = metadata(key)
                    if (
                        meta["Name"] != "cbpi4gui"
                        and meta["Keywords"] == "globalsettings"
                    ):
                        result.append(dict(label=meta["Name"], value=meta["Name"]))
                except Exception as e:
                    logging.info("FAILED to read metadata for plugin {}: {}".format(key,e))
        except Exception as e:
            logger.error(e)
            return result
        return result
