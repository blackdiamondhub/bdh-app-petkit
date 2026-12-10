"""PetKit 0.3.0b2's extension, verbatim (84d7163 petkit/connector/contract.py): what MI's feeder is bound to today.

The one-hold build must differ from it by exactly one new control (plan-feed-one-hold B r3).
"""

from bdh_sdk.appliance_contracts import NUM, ControlDef, Extension, SensorDef

ID = "petkit.feeder/1"
BASE = "pet_feeder/1"

#: One schedule change against the revision the admin was looking at.
_CHANGE = {
    "operation": {"type": "enum", "values": ["add", "edit", "remove", "pause"], "required": True},
    "day": {"type": "int", "min": 1, "max": 7, "required": True},
    "original_seconds": {"type": "int", "min": 0, "max": 86399},
    "time": {"type": "str", "max_length": 5},
    "portions": {"type": "int", "min": 1, "max": 5},
    "name": {"type": "str", "max_length": 32},
    "paused": {"type": "bool"},
}

PETKIT_FEEDER = Extension(
    ID, "PetKit feeder", extends=BASE, owner="petkit",
    rate={"appliance_cap": "20/h"},
    sensors={
        "petkit_desiccant_days": SensorDef(NUM, "d"),
    },
    controls={
        "petkit_schedule_edit": ControlDef(
            type="object", kind="action", label="Change the feeding schedule",
            fields={
                "change": {"type": "object", "required": True, "fields": _CHANGE},
                "revision": {"type": "str", "max_length": 64, "required": True},
            },
            observe=None, confirm="screen", guest=False,
            rate={"admin": "20/h", "cap": "30/h"},
        ),
    },
)
