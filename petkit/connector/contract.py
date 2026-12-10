"""PetKit's extension of ``pet_feeder/1`` (seam S1): what only a PetKit feeder adds.

The base type carries feeding (``feed``, ``last_fed_at``...). This adds the
desiccant countdown and the schedule edit, which is admin-only and needs a
hold on the hub's screen like a feed.
"""

from bdh_sdk.appliance_contracts import BASE as _BASES
from bdh_sdk.appliance_contracts import NUM, ControlDef, Extension, SensorDef

ID = "petkit.feeder/1"
BASE = "pet_feeder/1"
_FEED = _BASES[BASE].controls["feed"]
#: The most portions verified on a PetKit feeder; the worker describes ``feed`` to the same number.
MAX_PORTIONS = 5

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
        # The page's one-hold feed: base ``feed`` without the hub's sheet (the hold on the page is the
        # deliberate act), admin only, and no rate of its own. The connector lets one feed be in flight
        # per feeder (``gate``), shared with base ``feed``, until it settles.
        "petkit_feed": ControlDef(
            type="int", kind="action", unit="portions", min=1, max=MAX_PORTIONS,
            label="Feed now (hold)", observe=dict(_FEED.observe), confirm=None, guest=False,
        ),
    },
)
