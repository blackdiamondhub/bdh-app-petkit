"""Read-only facade over the connector, for the pages, tile, voice tools and settings.

The rest of the app imports only this module from ``connector/`` (``bdh_sdk.lint``
enforces it). Nothing here writes to PetKit: feeding and schedule changes go
through the hub, which calls ``connector.write.execute``.
"""

import time

from . import cloud, config, domain, gate, snapshot
from .errors import AppError

# The pages format with ``domain``, read settings through ``config`` and catch ``AppError``.
__all__ = ["MAX_AGE", "SIGNED_OUT", "AppError", "account_state", "config", "domain", "feed_defaults", "local_id",
           "parse_local_id", "refresh", "status", "values"]

MAX_AGE = 300
SIGNED_OUT = cloud.SIGNED_OUT


def values(device):
    """``pet_feeder/1`` + ``petkit.feeder/1`` readings for one feeder in a status snapshot."""
    fed_at, fed_portions = domain.last_fed(device)
    return {
        "online": device.get("online") is True,
        "feeding": device.get("feeding"),
        "food_low": device.get("food_low"),
        "last_fed_at": fed_at,
        "last_fed_portions": fed_portions,
        "petkit_desiccant_days": device.get("desiccant_days"),
    }


def local_id(account, device):
    """The feeder's id at the hub: the account, the PetKit device id and its serial.

    ``execute`` checks all three against a fresh read before it sends anything.
    """
    serial = "".join(ch for ch in str(device.get("sn") or "") if ch.isalnum())[:40] or "-"
    return f"{account}:{device['id']}:{serial}"


def parse_local_id(value):
    """``(account, device_id, serial)`` from :func:`local_id`; None when it isn't one of ours."""
    parts = str(value or "").split(":")
    if len(parts) != 3 or not all(parts):
        return None
    return tuple(parts)


def account_state(saved=None):
    """``not_configured``, ``checking``, ``signed_out`` or ``signed_in``."""
    current = cloud.credentials()
    if not all(current[:2]):
        return "not_configured"
    saved = snapshot.get() if saved is None else saved
    if saved.get("account") != cloud.account_hash(current) or "signed_in" not in saved:
        return "checking"
    return "signed_in" if saved["signed_in"] else "signed_out"


def status(now=None):
    """Every feeder on the signed-in account, with its hub registration and the live parts worked out."""
    now = time.time() if now is None else now
    current = cloud.credentials()
    account = cloud.account_hash(current)
    saved = snapshot.get()
    if saved.get("account") != account:
        saved = {}
    updated = saved.get("updated_at")
    stale = updated is None or now - updated > MAX_AGE or bool(saved.get("error"))
    regs = saved.get("registrations") or {}
    feeders = []
    for entry in saved.get("devices") or []:
        device = domain.live(entry["public"])
        reg = regs.get((account, device["id"])) or {}
        feeders.append({**device, "hub": reg.get("status") or "unknown", "key": reg.get("key")})
    error = saved.get("error") or ""
    state = account_state(saved)
    if state == "not_configured":
        error = SIGNED_OUT
    elif state == "checking" and not error:
        error = "Signing in to PetKit."
    return {"account": state, "feeders": feeders, "updated_at": updated, "stale": stale, "error": error}


def feed_defaults(device_id):
    """The amount last sent to this feeder (the page's default) and seconds left on its cooldown."""
    try:
        last = gate.gate.last_portions(device_id)
        left = gate.gate.left(device_id)
    except gate.GateError:
        last, left = None, gate.COOLDOWN
    return {"last_portions": last if last in domain.FEED_CHOICES else 1, "cooldown_seconds": left}


def in_flight(device_id):
    """True while a feed to this feeder hasn't settled (the page's Feed waits); False when unknown."""
    try:
        return gate.gate.in_flight(device_id)
    except gate.GateError:
        return False


def refresh(timeout):
    """Wait up to ``timeout`` seconds for a poll when the status is out of date (the app may have just woken)."""
    from . import worker
    worker.refresh(timeout)
