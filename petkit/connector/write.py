"""``execute(appliance, cmd)`` (``PluginSpec.connector``): one hub command attempt, and the only code that writes to PetKit.

Feed:

1. Check the command against the feeder it was connected as: the signed-in
   account and the feeder's id and serial (``connector_changed`` otherwise).
2. Read PetKit again and check it can feed now: same model, supported,
   online, idle, no fault, and no more than the verified 5 portions.
3. Take the feeder (``gate``), shared by every principal and both feed controls: one feed in
   flight at a time, until its record settles it or its observe window ends. Base ``feed``
   also keeps its two-minute floor; the one-hold ``petkit_feed`` has none.
4. ``ap.preflight(cmd)``: the hub's one write permit, checked last.
5. One manual feed, through the operation's send gate (``cloud.SendGate``).
   The gate runs in the transport at the moment the POST is issued, after any
   session refresh or relogin, with the same permit and no new deadline: the
   saved account is read again and must still be the one checked, and the
   command's send-by time must not have passed. If either fails no bytes go
   out and the attempt ends with no answer (the hub says "Not confirmed").
   Redirects aren't followed. Never retried.

The claim is given back if and only if the gate never let the POST start,
whatever ended the attempt: a refusal, an error, or the bridge's timeout
cancelling it (the release runs on the cloud loop, in the operation's own
``finally``). Once the POST has started it stays. A refusal at 1-4 is a
``Refused``; after preflight this never refuses, and an attempt that sent
nothing or may have sent ends uncertain. "Fed" comes later, from the worker: the feed record PetKit
tied to this request, or, when PetKit answers with no id, the first new remote record of the same
amount logged at or after the send (``worker._match``).

Schedule edits (admin only, held on the hub's screen) re-read the plan,
check it is the revision the admin saw, and save it once.
"""

import asyncio
import contextvars
import functools
import logging
import time

from bdh_sdk import appliances as ap

from . import cloud, domain, gate, history, reads
from .errors import AppError

log = logging.getLogger(__name__)

FEED = "feed"
#: The page's one-hold feed: base feed's whole path, without the hub's sheet or the two-minute floor.
HOLD = "petkit_feed"
FEEDS = (FEED, HOLD)
SCHEDULE = "petkit_schedule_edit"
#: SDK 0.67's ``Confirmed`` (None on 0.66, whose hub has no confirmed result).
_CONFIRMED = getattr(ap, "Confirmed", None)


class _Refuse(Exception):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason
        self.message = message


def execute(appliance, cmd):
    if cmd.control not in (*FEEDS, SCHEDULE):
        return ap.Refused("invalid_value", f"PetKit feeders have no {cmd.control} control.")
    pin = reads.parse_local_id(appliance.local_id)
    try:
        current = cloud.credentials()
    except AppError:
        return ap.Refused("hub_unreachable", "The hub couldn't confirm the PetKit account. Nothing was sent.")
    if pin is None or not all(current[:2]) or cloud.account_hash(current) != pin[0]:
        return ap.Refused("connector_changed", "The PetKit account changed. Nothing was sent.")
    if cmd.control in FEEDS and (type(cmd.value) is not int or cmd.value not in domain.FEED_CHOICES):
        return ap.Refused("invalid_value", "Choose 1 to 5 portions.")
    # ap.preflight needs this execute's scope; the PetKit client runs on its own event-loop thread.
    ctx = contextvars.copy_context()
    state = {"passed": False, "claim": None}
    state["send"] = cloud.SendGate(functools.partial(_at_write, ctx, cmd, current, state))
    operation = _feed if cmd.control in FEEDS else _schedule
    try:
        result = cloud.bridge.call(_attempt, current, operation, pin, cmd, ctx, state)
    except cloud.NotSent as exc:
        # Past the permit the S4 seam allows no refusal: no answer, so the hub says "Not confirmed".
        log.info("PetKit %s %s not sent (%s)", cmd.control, cmd.attempt_id, exc)
        return None
    except _Refuse as exc:
        return ap.Refused(exc.reason, exc.message)
    except TimeoutError:
        raise  # the cloud loop didn't finish: it may still write, so this is uncertain
    except Exception as exc:
        if state["send"].post_started:
            raise  # it may have reached PetKit: uncertain, and the cooldown stays
        if state["passed"]:
            log.info("PetKit %s %s not sent (%s)", cmd.control, cmd.attempt_id, type(exc).__name__)
            return None
        log.warning("PetKit %s not sent (%s)", cmd.control, type(exc).__name__)
        message = str(exc) if isinstance(exc, cloud.CloudError) and str(exc) else ""
        return ap.Refused("offline", message or "PetKit didn't answer. Nothing was sent.")
    finally:
        from . import worker
        worker.poke()
    if cmd.control in FEEDS:
        record_id = result
        try:
            gate.gate.sent(pin[1], cmd.value)
        except gate.GateError:
            pass
        from . import worker
        if record_id:
            worker.expect(pin[1], cmd, record_id, appliance.key, claim=state["claim"], sent_at=state.get("post_at"))
        else:
            # Some feeders (the Fresh Element Solo) answer with no id: the next reads' log is matched
            # instead (worker._match: a new remote record of this amount, at or after the send).
            log.info("%s: PetKit returned no feed record id; matching the feed log instead", appliance.key)
            worker.expect(pin[1], cmd, None, appliance.key, claim=state["claim"],
                          portions=cmd.value, sent_at=state.get("post_at"), before=state.get("before"))
        return ap.Accepted("Sent to the feeder.")
    # A plan has no sensor to read it back against (observe=None). Only PetKit's own "success"
    # answer makes it SDK 0.67's Confirmed ("Confirmed by PetKit"); an ambiguous answer is only
    # Sent (final dispatched). On 0.66 it stays Accepted either way.
    if result is True and _CONFIRMED is not None:
        return _CONFIRMED("Schedule saved.")
    return ap.Accepted("Schedule sent." if result is not True else "Schedule saved.")


async def _attempt(client, operation, pin, cmd, ctx, state):
    """``operation`` on the cloud loop; the cooldown is settled here, keyed only on ``post_started``.

    The ``finally`` also runs when the bridge's timeout cancels the operation,
    so a claim is never kept for a POST that never started, and never given
    back for one that did. No await sits between the check and the release.
    """
    try:
        return await operation(client, pin, cmd, ctx, state)
    finally:
        if not state["send"].post_started:
            _release(pin, state)


def _release(pin, state):
    claim, state["claim"] = state["claim"], None
    if claim is not None:
        try:
            gate.gate.release(pin[1], claim)
        except gate.GateError:
            log.warning("PetKit feed claim couldn't be given back")


async def _fresh(client, pin):
    devices = await cloud.read(client)
    entry = next((e for e in devices if e["public"]["id"] == pin[1]), None)
    if entry is None:
        raise _Refuse("connector_changed", "That feeder isn't on the PetKit account any more.")
    serial = reads.local_id("-", entry["public"]).split(":")[2]
    if serial != pin[2]:
        raise _Refuse("connector_changed", "The feeder was replaced. Nothing was sent.")
    return entry


async def _permit(ctx, cmd, state):
    refused = await asyncio.to_thread(ctx.run, ap.preflight, cmd)
    if refused:
        raise _Refuse(refused.reason, refused.message)
    state["passed"] = True


async def _at_write(ctx, cmd, current, state):
    """The send gate's check, at the POST itself: past the permit, same account, still in time."""
    if not state["passed"]:
        raise cloud.NotSent("the hub's permit wasn't taken")
    try:
        now = await asyncio.to_thread(ctx.run, cloud.credentials)
    except Exception:  # noqa: BLE001 - any failure to re-read fails closed: nothing is sent
        raise cloud.NotSent("the account couldn't be read again") from None
    # The account is the email and country; a new password for it is the same account.
    if not all(now[:2]) or cloud.account_hash(now) != cloud.account_hash(current):
        raise cloud.NotSent("the account changed while the hub answered")
    if ap._clock() >= cmd.send_by:
        raise cloud.NotSent("the command's send-by time passed")
    state["post_at"] = time.time()  # what a feed with no record id is matched from


async def _feed(client, pin, cmd, ctx, state):
    device = (await _fresh(client, pin))["public"]
    if not device["supported"]:
        raise _Refuse("device_refused", device["control_note"])
    if device["online"] is not True:
        raise _Refuse("offline", "The feeder is offline.")
    if device["feeding"] is not False:
        raise _Refuse("busy", "The feeder is feeding now.")
    if not device["can_feed"]:
        raise _Refuse("device_refused", "The feeder reports a fault.")
    try:
        state["claim"] = gate.gate.claim(pin[1], hold_until=cmd.observe_by,
                                         gap=0 if cmd.control == HOLD else gate.COOLDOWN)
    except gate.GateError:
        raise _Refuse("busy", "The feeder couldn't be checked. Nothing was sent.") from None
    if state["claim"] is None:
        raise _Refuse("busy", "A feed is still on its way." if cmd.control == HOLD else
                      "Wait for the last feed to finish, and two minutes between feeds.")
    # The remote feeds already in the log: a feed with no record id is never matched to one of these.
    state["before"] = {history.row_key(row) for row in device.get("history") or []}
    await _permit(ctx, cmd, state)
    return await cloud.feed(client, pin[1], cmd.value * 10, state["send"])


async def _schedule(client, pin, cmd, ctx, state):
    entry = await _fresh(client, pin)
    device = entry["public"]
    value = cmd.value if isinstance(cmd.value, dict) else {}
    if device["online"] is not True or not device["plan_editable"]:
        raise _Refuse("device_refused", "This feeder's schedule can't be edited here. Use the PetKit app.")
    days = (entry.get("plan") or {}).get("feedDailyList")
    if domain.revision(days) != value.get("revision"):
        raise _Refuse("invalid_value", "The schedule changed. Reload it; nothing was saved.")
    try:
        updated = domain.apply_change(days, value.get("change"))
    except domain.InvalidPlan as exc:
        raise _Refuse("invalid_value", str(exc)) from None
    await _permit(ctx, cmd, state)
    return await cloud.save_plan(client, pin[1], updated, state["send"])
