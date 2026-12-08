"""Uncached setting and secret reads: a revocation must never fall back to a stale value.

No Django here (the connector runs without it): settings come from the hub
broker, or, outside a hub, from ``bdh_sdk.settings`` / the environment.
"""

import os

from bdh_sdk import rpc, secrets
from bdh_sdk.settings import app_setting, setting_name

from .errors import Unavailable

APP_ID = "petkit"


def _read(operation, payload):
    try:
        return rpc.client().call(operation, payload)
    except rpc.BrokerError:
        raise Unavailable("The hub cannot verify PetKit settings. Controls are unavailable.") from None


def setting(key, default=None):
    if not rpc.installed():
        return app_setting(APP_ID, key, default)
    result = _read("settings.get", {"app": APP_ID, "key": key})
    if result.get("found"):
        return result.get("value")
    return os.environ.get(setting_name(APP_ID, key), default)


def secret(key):
    if not rpc.installed():
        return secrets.get(key, app=APP_ID) or ""
    result = _read("secrets.get", {"name": key})
    return (result.get("value") if result.get("found") else None) or os.environ.get(
        setting_name(APP_ID, key), "",
    )


def hub_zone_name():
    """The hub's IANA zone as the runtime got it (``BDH_TIME_ZONE``), for fallbacks."""
    return os.environ.get("BDH_TIME_ZONE") or "UTC"