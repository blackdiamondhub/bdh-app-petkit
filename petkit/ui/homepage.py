from bdh_sdk import INFO, Status

from ..connector import reads

# What guests see on the hub tile. Setup steps live in admin settings, not here.
NOT_SET_UP = "Not set up"
UNAVAILABLE = "Status unavailable"
NBSP = "\u00a0"


def default_feeder(current):
    """The default feeder (the ``device_id`` setting), else the first one on the account."""
    try:
        selected = str(reads.config.setting("device_id", "") or "")
    except reads.AppError:
        selected = ""
    feeders = current["feeders"]
    return next((f for f in feeders if f["id"] == selected), feeders[0] if feeders else None)


def status(mode=None):
    # The hub's hook timeout is 5.5 s, including the wake.
    reads.refresh(3.5)
    try:
        current = reads.status()
    except reads.AppError:
        return Status(UNAVAILABLE, level=INFO, refresh=60)
    return Status(subtitle(current, default_feeder(current)), level=INFO, refresh=60)


def subtitle(current, device, twelve=None):
    """``"Fresh Element Solo · Next meal 5:22 PM"``, in the hub's time format."""
    if current["account"] == "not_configured":
        return NOT_SET_UP
    if current["error"] or current["stale"] or device is None:
        return UNAVAILABLE
    name = device["name"]
    if device["online"] is False:
        return together(name, "Offline")
    if device["food_low"] is True:
        return together(name, "Food low")
    meal = device["next_meal"]
    if not meal:
        return together(name, "No meals scheduled")
    twelve = reads.domain.twelve_hour() if twelve is None else twelve
    return together(name, f"Next meal {reads.domain.clock_text(meal['seconds'], twelve)}")


def together(name, state):
    """Join name and state; the state never splits over two lines, so a narrow tile breaks at the dot."""
    return f"{name} · {state.replace(' ', NBSP)}"
