from dataclasses import dataclass, field
from enum import Enum
from typing import Any, List

from cbpi.api.config import ConfigType
from cbpi.api.step import StepState



class Props:

    def __init__(self, data={}):
        super(Props, self).__setattr__("__data__", {})
        for key, value in data.items():
            self.__setattr__(key, value)

    def __getattr__(self, name):
        return self.__data__.get(name)

    def __setattr__(self, name, value):
        self.__data__[name] = value

    def __str__(self):
        return self.__data__.__str__()

    def __getitem__(self, key):
        return self.__data__[key]

    def __setitem__(self, key, value):
        self.__data__[key] = value

    def __contains__(self, key):
        return key in self.__data__

    def __delitem__(self, key):
        # The step controller uses `del props[key]` to clear recorded progress
        # on reset, inside a try/except that turns a failure into a warning.
        # Without deletion that clearing would fail silently, and a sixty
        # minute rest interrupted at minute forty-five, then reset, would come
        # back as a fifteen minute rest.
        del self.__data__[key]

    def get(self, key, d=None):
        if key in self.__data__ and self.__data__[key] != "":
            return self.__data__[key]
        else:
            return d

    def to_dict(self):
        def parse_object(value):
            if isinstance(value, Props):
                return value.to_dict()
            elif isinstance(value, list):
                return list(map(parse_object, value))
            else:
                return value

        return dict(
            (key, parse_object(value)) for (key, value) in self.__data__.items()
        )


@dataclass
class Actor:
    id: str = None
    name: str = None
    props: Props = field(default_factory=Props)
    state: bool = False
    power: int = 100
    maxoutput: int = 100
    output: int = maxoutput
    timer: int = 0
    type: str = None
    instance: str = None
    # The level the brewer set, used when it is switched on without one. `power`
    # is the level it runs at now, which a kettle logic changes every cycle
    # (cbpi/api/automation.py). None: not known yet, so `power`.
    manual_power: int = None

    def __str__(self):
        return "name={} props={}, state={}, type={}, power={}, output={}, maxoutput={}, timer={}".format(
            self.name,
            self.props,
            self.state,
            self.type,
            self.power,
            self.output,
            self.maxoutput,
            self.timer,
        )

    def to_dict(self):
        if self.instance is not None:
            state = self.instance.get_state()
            actortype = self.type
        else:
            state = False
            actortype = self.type  # !!! MISSING TYPE !!!
        return dict(
            id=self.id,
            name=self.name,
            type=actortype,
            props=self.props.to_dict(),
            state=state,
            power=self.power,
            manual_power=self.power if self.manual_power is None else self.manual_power,
            output=self.output,
            maxoutput=self.maxoutput,
            timer=self.timer,
        )


class DataType(Enum):
    VALUE = "value"
    DATETIME = "datetime"
    STRING = "string"


@dataclass
class Sensor:
    id: str = None
    name: str = None
    props: Props = field(default_factory=Props)
    state: bool = False
    type: str = None
    instance: str = None
    datatype: DataType = DataType.VALUE
    inrange: bool = True
    temp_range: float = 0

    def __str__(self):
        return "name={} props={}, state={}".format(self.name, self.props, self.state)

    def to_dict(self):
        return dict(
            id=self.id,
            name=self.name,
            type=self.type,
            props=self.props.to_dict(),
            state=self.state,
        )


@dataclass
class Kettle:
    id: str = None
    name: str = None
    props: Props = field(default_factory=Props)
    instance: str = None
    agitator: Actor = None
    heater: Actor = None
    sensor: Sensor = None
    type: str = None
    target_temp: float = 0
    # The settings each OTHER logic last had on this kettle, by logic name.
    # The active logic's settings are `props`. See KettleController.update.
    props_by_type: dict = field(default_factory=dict)
    # What the kettle measures, each None while unknown (cbpi.api.kettle_measures): how much it holds, the least water
    # that covers its element, what it weighs empty, what it's made of, and with "other", its specific heat.
    capacity: object = None
    min_water: object = None
    empty_weight: object = None
    material: object = None
    specific_heat: object = None
    # What is fitted to it, each None when nothing is: a steam condenser on its lid ("fitted"), and its name.
    condenser: object = None
    condenser_name: object = None
    # Where its own probe, the one its logic reads, sits ("herms_outlet" or "tun_outlet"), and a second probe that is
    # only shown, each None when not given (cbpi.api.kettle_probes). Nothing in control reads them.
    probe_at: object = None
    info_sensor: object = None

    def __str__(self):
        return "name={} props={} temp={}".format(
            self.name, self.props, self.target_temp
        )

    def to_dict(self):

        if self.instance is not None:

            state = self.instance.state

        else:
            state = False
        return dict(
            id=self.id,
            name=self.name,
            state=state,
            target_temp=self.target_temp,
            heater=self.heater,
            agitator=self.agitator,
            sensor=self.sensor,
            type=self.type,
            props=self.props.to_dict(),
            props_by_type={
                logic: dict(settings)
                for logic, settings in (self.props_by_type or {}).items()
                if isinstance(settings, dict)
            },
            capacity=self.capacity,
            min_water=self.min_water,
            empty_weight=self.empty_weight,
            material=self.material,
            specific_heat=self.specific_heat,
            condenser=self.condenser,
            condenser_name=self.condenser_name,
            probe_at=self.probe_at,
            info_sensor=self.info_sensor,
        )


@dataclass
class Step:
    id: str = None
    name: str = None
    props: Props = field(default_factory=Props)
    type: str = None
    status: StepState = StepState.INITIAL
    instance: str = None

    def __str__(self):
        return "name={} props={}, type={}, instance={}".format(
            self.name, self.props, self.type, self.instance
        )

    def to_dict(self):

        msg = self.instance.summary if self.instance is not None else ""
        msg2 = (
            self.instance.summary2
            if ((self.instance is not None) and (self.instance.summary2 is not None))
            else None
        )
        return dict(
            id=self.id,
            name=self.name,
            state_text=msg,
            state_text2=msg2,
            type=self.type,
            status=self.status.value,
            props=self.props.to_dict(),
        )


@dataclass
class Fermenter:
    id: str = None
    name: str = None
    sensor: Sensor = None
    pressure_sensor: Sensor = None
    heater: Actor = None
    cooler: Actor = None
    valve: Actor = None
    brewname: str = None
    description: str = None
    props: Props = field(default_factory=Props)
    target_temp: float = 0
    target_pressure: float = 0
    type: str = None
    steps: List[Step] = field(default_factory=list)
    instance: str = None

    def __str__(self):
        return "name={} props={} temp={}".format(
            self.name, self.props, self.target_temp, self.target_pressure
        )

    def to_dict(self):

        if self.instance is not None:

            state = self.instance.state

        else:
            state = False

        steps = list(map(lambda item: item.to_dict(), self.steps))
        return dict(
            id=self.id,
            name=self.name,
            state=state,
            sensor=self.sensor,
            pressure_sensor=self.pressure_sensor,
            heater=self.heater,
            cooler=self.cooler,
            valve=self.valve,
            brewname=self.brewname,
            description=self.description,
            props=self.props.to_dict() if self.props is not None else None,
            target_temp=self.target_temp,
            target_pressure=self.target_pressure,
            type=self.type,
            steps=steps,
        )


@dataclass
class FermenterStep:
    id: str = None
    name: str = None
    fermenter: Fermenter = None
    props: Props = field(default_factory=Props)
    type: str = None
    status: StepState = StepState.INITIAL
    endtime: int = 0  # endtime if step is active and timer is running
    instance: str = None
    step: dict = None

    def __str__(self):
        return "name={} props={}, type={}, instance={}".format(
            self.name, self.props, self.type, self.instance
        )

    def to_dict(self):
        msg = self.instance.summary if self.instance is not None else ""
        return dict(
            id=self.id,
            name=self.name,
            state_text=msg,
            type=self.type,
            status=self.status.value,
            endtime=self.endtime,
            props=self.props.to_dict(),
        )


class ConfigType(Enum):
    STRING = "string"
    ACTOR = "actor"
    SENSOR = "sensor"
    KETTLE = "kettle"
    NUMBER = "number"
    SELECT = "select"
    STEP = "step"
    FERMENTER = "fermenter"


@dataclass
class Config:

    name: str = None
    value: Any = None
    description: str = None
    type: ConfigType = ConfigType.STRING
    source: str = None
    options: Any = None

    def __str__(self):
        return "....name={} value={}".format(self.name, self.value)

    def to_dict(self):
        return dict(
            name=self.name,
            value=self.value,
            type=self.type.value,
            description=self.description,
            source=self.source,
            options=self.options,
        )


@dataclass
class NotificationAction:
    label: str
    method: Any = None
    id: str = None

    def to_dict(self):
        return dict(id=self.id, label=self.label)


class NotificationType(Enum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    SUCCESS = "success"

    def __str__(self):
        return self.value
