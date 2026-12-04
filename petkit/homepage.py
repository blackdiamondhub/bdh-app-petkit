from bdh_sdk import INFO, Status

from . import domain, worker
from .service import selected_id, snapshot

# What guests see on the hub tile. Setup steps live in admin settings, not here.
NOT_SET_UP = "Not set up"
UNAVAILABLE = "Status unavailable"
NBSP = "\u00a0"


def status(mode=None):
    # The hub's hook timeout is 5.5 s, including the wake.
    worker.refresh(3.5)
    current = snapshot()
    return Status(subtitle(current, configured=current["configured"] and bool(selected_id())),
                  level=INFO, refresh=60)


def subtitle(current, configured=True, twelve=None):
    """``"Fresh Element Solo · Next meal 5:22 PM"``, in the hub's time format."""
    if not configured:
        return NOT_SET_UP
    device = current["device"]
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
    twelve = domain.twelve_hour() if twelve is None else twelve
    return together(name, f"Next meal {domain.clock_text(meal['seconds'], twelve)}")


def together(name, state):
    """Join name and state; the state never splits over two lines, so a narrow tile breaks at the dot."""
    return f"{name} · {state.replace(' ', NBSP)}"
