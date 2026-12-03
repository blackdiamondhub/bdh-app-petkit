from bdh_sdk import INFO, Status

from . import worker
from .service import snapshot


def status(mode=None):
    # The hub's hook timeout is 5.5 s, including the wake.
    worker.refresh(3.5)
    current = snapshot()
    device = current["device"]
    if current["error"] or current["stale"] or device is None:
        text = current["error"] or "PETKIT status unavailable"
    elif device["online"] is False:
        text = f'{device["name"]}: offline'
    elif device["food_low"] is True:
        text = f'{device["name"]}: food low'
    else:
        meal = device["next_meal"]
        text = (f'{device["name"]}: next meal {meal["time"]}' if meal
                else f'{device["name"]}: no upcoming meal listed')
    return Status(text, level=INFO, refresh=60)
