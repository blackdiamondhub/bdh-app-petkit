"""Uncached authorization/config reads: revocations must not use SDK stale fallbacks."""

import os

from bdh_sdk import rpc, secrets
from bdh_sdk.settings import app_setting, setting_name
from django.conf import settings

from .errors import Unavailable


def _read(operation, payload):
    try:
        return rpc.client().call(operation, payload)
    except rpc.BrokerError:
        raise Unavailable("The hub cannot verify PETKIT settings. Controls are unavailable.") from None


def setting(key, default=None):
    if not rpc.installed():
        return app_setting("petkit", key, default)
    result = _read("settings.get", {"app": "petkit", "key": key})
    if result.get("found"):
        return result.get("value")
    name = setting_name("petkit", key)
    return os.environ.get(name, getattr(settings, name, default))


def secret(key):
    if not rpc.installed():
        return secrets.get(key, app="petkit") or ""
    result = _read("secrets.get", {"name": key})
    return (result.get("value") if result.get("found") else None) or os.environ.get(
        setting_name("petkit", key), "",
    )
