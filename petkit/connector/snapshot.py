"""The connector's last PetKit read, in memory: devices, sign-in state and hub registrations.

The worker writes it after every poll; ``reads`` serves it to the pages.
Nothing here is authority: the hub decides who may do what, and ``execute``
always reads the cloud again before a write. A restart starts empty and the
first poll fills it.
"""

import copy
import threading
import time

_lock = threading.Lock()
_data = {}


def clear():
    with _lock:
        _data.clear()


def ok(account, devices, now=None):
    now = time.time() if now is None else now
    with _lock:
        _data.update(account=account, devices=copy.deepcopy(devices), updated_at=now, attempted_at=now,
                     error="", signed_in=True)


def failure(account, message, signed_in, now=None):
    """Keep the last good devices of the same account, with ``message`` showing why they're old."""
    now = time.time() if now is None else now
    with _lock:
        if _data.get("account") != account:
            _data.clear()
        _data.update(account=account, error=message, signed_in=signed_in, attempted_at=now)


def registered(account, device_id, status, key):
    """What the hub said about a feeder on the last poll (``proposed``, ``connected``, ``refused``)."""
    with _lock:
        regs = _data.setdefault("registrations", {})
        regs[(account, device_id)] = {"status": status, "key": key}


def get():
    with _lock:
        return copy.deepcopy(_data)
