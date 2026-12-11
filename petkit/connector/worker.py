"""The connector's background poll: propose feeders, report the connected ones, settle sent feeds.

Every feeder on the account is proposed to the hub (``register``) and stays
``proposed`` until an admin connects it in Settings -> Connectors; only then
is it reported, described and signalled. Nobody can feed a proposed feeder.

A feed ``execute`` sent is *pending* until PetKit's feed log shows its
dispensed record, and only that record is reported with ``command=cmd`` (the
hub's "Fed"). When PetKit answered the request with a record id, that id is
the match. Some feeders (the Fresh Element Solo) answer with none; then the
match is the first dispensed *remote* record of the same amount, logged in or
after the send's minute (the log keeps whole minutes in the feeder's zone;
:data:`MEASURED_SKEW_S` allows nothing more), that wasn't in the log when the
feed was sent and that no other feed has claimed. A
scheduled meal or a feed from the feeder's button
never counts. Without a match the hub times the command out ("Not
confirmed"). While a feed is pending the poll runs every
:data:`FAST_POLL_S` seconds, so "Fed" shows soon after it lands.

On SDK 0.67 every report carries ``sampled_at``: when this poll asked PetKit
(before the answer, so never later than the values). The hub counts a feed
record only when it was read at or after the feed's write permit, so a poll
that began before the feed was sent never settles it; the feed waits for the
next poll.
"""

import inspect
import itertools
import logging
import os
import threading
import time
from datetime import datetime

from bdh_sdk import appliances as ap

from . import cloud, contract, gate, history, reads, snapshot

log = logging.getLogger(__name__)

APP_ID = "petkit"
TYPE = "pet_feeder/1"
POLL_S = 120
FAST_POLL_S = 8
#: How far a record's log time may be before the send. The log keeps whole minutes, so a record is
#: matched from the start of the send's minute. No extra skew allowance: the one measured MI feed
#: (2026-12-10, sent 4:16 pm) was logged in its own minute, 16:16; nothing measured supports more.
MEASURED_SKEW_S = 0
REMOTE = "Remote"
# Feeds pending a matching record, by PetKit device id: [{"cmd", "record_id", "key", "until", ...}].
_pending = {}
_pending_lock = threading.Lock()
# Log rows (history.row_key) matched to a feed sent with no id, by device -> the feed's token (never id(),
# which Python reuses once a command is gone).
_claimed = {}
_tokens = itertools.count(1)
# What this process last told the hub, so signals and descriptors are sent on change only.
_said = {}

FOOD_LOW = ap.Signal("food_low", "food_low", ap.CHECK, True, "PetKit: food is low",
                     guest_text="The pet feeder is low on food.")
OFFLINE = ap.Signal("offline", "offline", ap.CHECK, True, "PetKit: the feeder is offline")
LOGIN = ap.Signal("login_expired", "login_expired", ap.PROBLEM, True, "PetKit: sign-in expired",
                  howto=ap.HowTo("Sign in to PetKit again", (
                      "Open Settings, then Apps, then PetKit.",
                      "Check the PetKit email, password and country code, then Save.",
                  )))


def expect(device_id, cmd, record_id, key, claim=None, portions=None, sent_at=None, before=None):
    """``execute`` sent ``cmd``: watch the feed log for its record.

    ``record_id`` is the id PetKit answered with, or None: then the record is matched by ``portions``,
    ``sent_at`` (when the POST went out) and not being one of ``before`` (the log's rows at the send).
    ``claim`` is the gate claim the send holds; the feed's own dispensed record frees it.
    """
    now = time.time()
    with _pending_lock:
        _pending.setdefault(str(device_id), []).append(
            {"cmd": cmd, "token": next(_tokens), "record_id": str(record_id) if record_id else None, "key": key,
             "until": cmd.observe_by, "sent_at": sent_at or now, "claim": claim,
             "portions": portions, "before": frozenset(before or ())})
    poke()


def _match(item, rows, zone, taken):
    """The log row that is ``item``'s feed, or None. ``taken``: row keys other feeds already have.

    Without a record id, it's the first (oldest) dispensed remote record of the same amount, new since
    the send and timed in or after the send's minute, that no other feed has claimed. Two such records at
    once (say a phone-app feed of the same amount): the first is taken (Stefan: not worth more).
    """
    if item["record_id"]:
        # Ids repeat from day to day (``r<seconds of day>-N``) and ``rows`` is the kept week: only a
        # record from the send's own day on is this feed's.
        sent_day = datetime.fromtimestamp(item["sent_at"], zone).strftime("%Y%m%d")
        return next((row for row in rows if row.get("record_id") == item["record_id"]
                     and (row.get("date") or "") >= sent_day), None)
    earliest = item["sent_at"] // 60 * 60 - MEASURED_SKEW_S
    for row in sorted(rows, key=lambda r: (r.get("date") or "", r.get("time") or "")):  # oldest first
        rkey = history.row_key(row)
        if (rkey in taken or rkey in item["before"] or row.get("source") != REMOTE
                or row.get("outcome") != reads.domain.DISPENSED or row.get("portions") != item["portions"]):
            continue
        at = reads.domain.fed_at(row, zone)
        if at is not None and at >= earliest:
            return row
    return None


def pending():
    with _pending_lock:
        now = time.time()
        for device_id in list(_pending):
            _pending[device_id] = [p for p in _pending[device_id] if p["until"] > now]
            if not _pending[device_id]:
                del _pending[device_id]
        return {d: list(items) for d, items in _pending.items()}


#: SDK 0.67 reports carry when PetKit was read; only those can settle a command (S16.3).
SAMPLED = "sampled_at" in inspect.signature(ap.report).parameters


def _report(key, values, read_at, **kw):
    """``ap.report`` with ``sampled_at`` = when this poll asked PetKit, on an SDK that takes it."""
    if SAMPLED:
        kw["sampled_at"] = read_at
    return ap.report(key, values, **kw)


def _settle(device, key, read_at):
    """Report each pending feed whose own record shows dispensed; the rest keep waiting.

    A read that began before the feed was sent waits for the next poll: its sample time is before the
    hub's permit, so the hub wouldn't count it, and reporting it would drop the feed from the watch.
    """
    waiting = pending().get(device["id"]) or []
    if not waiting:
        return
    rows = device.get("history") or []
    zone = reads.domain.zone_from(device.get("zone"))
    taken = _claimed.setdefault(device["id"], {})
    for item in waiting:
        if item["key"] != key or read_at < item["sent_at"]:
            continue
        mine = item["token"]
        row = _match(item, rows, zone, {k for k, owner in taken.items() if owner != mine})
        if row is None or row.get("outcome") != reads.domain.DISPENSED:
            continue
        if not item["record_id"]:
            # This record is this feed's now: no other feed is matched to it (kept if the report fails).
            taken[history.row_key(row)] = mine
            for old in list(taken)[:-50]:
                del taken[old]
        values = reads.values(device)
        at = reads.domain.fed_at(row, zone)
        if at is not None:
            # The log keeps whole minutes; the feed can't be before its own send. Without this, a second
            # feed in the same minute reads as the same last_fed_at, and the hub (observe: changes) never
            # sees it fed.
            at = max(at, item["sent_at"])
        values.update(last_fed_at=at, last_fed_portions=row.get("portions"))
        # Its own record says it dispensed: the feed has settled, so the feeder is free again,
        # whether or not the hub took this report.
        if item.get("claim") is not None:
            try:
                gate.gate.settle(device["id"], item["claim"])
            except gate.GateError:
                log.warning("PetKit feed lock couldn't be freed; it lapses at the observe window")
        if _report(key, values, read_at, command=item["cmd"]):
            with _pending_lock:
                items = _pending.get(device["id"]) or []
                if item in items:
                    items.remove(item)


def _say(key, sig, active):
    if _said.get((key, sig.code)) is active:
        return
    s = sig if active else ap.Signal(sig.code, sig.family, sig.severity, False, "")
    if ap.signal(key, s):
        _said[(key, sig.code)] = active


def _known_keys(account):
    regs = snapshot.get().get("registrations") or {}
    return [r["key"] for (acct, _d), r in regs.items() if acct == account and r.get("key")]


def sync_once():
    """One pass over the account's feeders; the keys of the connected ones."""
    current = cloud.credentials()
    account = cloud.account_hash(current)
    if not all(current[:2]):
        snapshot.failure(account, reads.SIGNED_OUT, False)
        return []
    read_at = time.time()  # asked now: the answer is no newer than this
    try:
        devices = cloud.bridge.call(cloud.read, current)
    except cloud.AuthenticationError as exc:
        snapshot.failure(account, str(exc), False)
        for key in _known_keys(account):
            _say(key, LOGIN, True)
        return []
    except cloud.CloudError as exc:
        log.warning("PetKit poll unavailable (%s)", type(exc).__name__)
        snapshot.failure(account, str(exc), cloud.bridge.signed_in(current))
        return []
    # PetKit's log covers only today: the page shows the week this app has kept.
    for entry in devices:
        device = entry["public"]
        device["history"] = history.week(device["id"], device.get("history") or [],
                                         reads.domain.zone_from(device.get("zone")))
    snapshot.ok(account, devices)
    keys = []
    for entry in devices:
        device = entry["public"]
        reg = ap.register(
            reads.local_id(account, device), TYPE, device["name"][:80] or "PetKit feeder",
            identity={"brand": "PetKit", "model": device.get("model") or None,
                      "serial": device.get("sn") or None, "firmware": device.get("firmware") or None},
            extends=contract.ID)
        snapshot.registered(account, device["id"], reg.status, reg.key)
        if not reg.connected:
            continue
        keys.append(reg.key)
        _settle(device, reg.key, read_at)
        _report(reg.key, reads.values(device), read_at)
        # Only the Fresh Element Solo's 1-5 portions are verified; every feeder says so.
        if _said.get((reg.key, "describe")) is None and ap.describe(reg.key, {"feed": {"max": 5}}, contract.ID):
            _said[(reg.key, "describe")] = True
        _say(reg.key, LOGIN, False)
        _say(reg.key, OFFLINE, device.get("online") is False)
        _say(reg.key, FOOD_LOW, device.get("food_low") is True)
    return keys


# -- the thread ----------------------------------------------------------------------------------

_wake = threading.Event()
_synced = threading.Condition()
_ticks = 0
_started = None


def poke():
    _wake.set()


def _tick():
    global _ticks
    try:
        sync_once()
    except Exception as exc:  # noqa: BLE001 - keep polling; never log upstream text
        log.error("PetKit poll failed (%s)", type(exc).__name__)
    finally:
        with _synced:
            _ticks += 1
            _synced.notify_all()


def refresh(timeout):
    """Wait up to ``timeout`` seconds for a poll when the status is out of date."""
    if _started is None or timeout <= 0:
        return
    saved = snapshot.get()
    if saved.get("updated_at") and time.time() - saved["updated_at"] < reads.MAX_AGE:
        return
    with _synced:
        seen = _ticks
        _wake.set()
        _synced.wait_for(lambda: _ticks > seen, timeout)


def _run(stop):
    while not stop.is_set():
        _wake.clear()
        _tick()
        _wake.wait(FAST_POLL_S if pending() else POLL_S)


def should_start():
    """Only inside this app's container: never in tests, migrations or hub_smoke."""
    return os.environ.get("BDH_APP_ID") == APP_ID


def start():
    """Start the poll thread once, when :func:`should_start`."""
    global _started
    if _started is not None or not should_start():
        return None
    _started = threading.Event()
    threading.Thread(target=_run, args=(_started,), name="petkit-poll", daemon=True).start()
    return _started
