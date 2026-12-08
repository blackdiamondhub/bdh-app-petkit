"""``execute(appliance, cmd)`` (``PluginSpec.connector``): one hub command attempt, and the only code that writes to PetKit.

Feed:

1. Check the command against the feeder it was connected as: the signed-in
   account and the feeder's id and serial (``connector_changed`` otherwise).
2. Read PetKit again and check it can feed now: same model, supported,
   online, idle, no fault, and no more than the verified 5 portions.
3. Take the two-minute cooldown (``gate``), shared by every principal.
4. ``ap.preflight(cmd)``: the hub's one write permit, checked last.
5. Right at the write (same permit, no new deadline): the saved account is
   read again and must still be the one checked, and the command's send-by
   time must not have passed. If either fails, nothing is sent: the attempt
   ends with no answer (the hub reports it "Not confirmed") and the cooldown
   is given back, since nothing went out.
6. One manual feed. Never retried.

A refusal at 1-4 sends nothing and gives the cooldown back. Once preflight
has passed this never returns ``Refused``; if the send raises, the runtime
answers ``uncertain`` and the cooldown stays. "Fed" comes later, from the
worker, and only for the feed record PetKit tied to this request.

Schedule edits (admin only, held on the hub's screen) re-read the plan,
check it is the revision the admin saw, and save it once.
"""

import asyncio
import contextvars
import logging

from bdh_sdk import appliances as ap

from . import cloud, domain, gate, reads
from .errors import AppError

log = logging.getLogger(__name__)

FEED = "feed"
SCHEDULE = "petkit_schedule_edit"


class _NotSent(Exception):
    """After the permit, a check right at the write failed: nothing was sent."""


class _Refuse(Exception):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason
        self.message = message


def execute(appliance, cmd):
    if cmd.control not in (FEED, SCHEDULE):
        return ap.Refused("invalid_value", f"PetKit feeders have no {cmd.control} control.")
    pin = reads.parse_local_id(appliance.local_id)
    try:
        current = cloud.credentials()
    except AppError:
        return ap.Refused("hub_unreachable", "The hub couldn't confirm the PetKit account. Nothing was sent.")
    if pin is None or not all(current[:2]) or cloud.account_hash(current) != pin[0]:
        return ap.Refused("connector_changed", "The PetKit account changed. Nothing was sent.")
    if cmd.control == FEED and (type(cmd.value) is not int or cmd.value not in domain.FEED_CHOICES):
        return ap.Refused("invalid_value", "Choose 1 to 5 portions.")
    state = {"passed": False, "claim": None}
    # ap.preflight needs this execute's scope; the PetKit client runs on its own event-loop thread.
    ctx = contextvars.copy_context()
    operation = _feed if cmd.control == FEED else _schedule
    try:
        result = cloud.bridge.call(operation, current, current, pin, cmd, ctx, state)
    except _NotSent as exc:
        # Past the permit the S4 seam allows no refusal: no answer, so the hub says "Not confirmed".
        log.info("PetKit %s %s not sent (%s)", cmd.control, cmd.attempt_id, exc)
        _release(pin, state)
        return None
    except _Refuse as exc:
        _release(pin, state)
        return ap.Refused(exc.reason, exc.message)
    except cloud.CloudError as exc:
        if not state["passed"]:
            _release(pin, state)
            return ap.Refused("offline", str(exc) or "PetKit didn't answer. Nothing was sent.")
        raise
    except Exception as exc:
        if state["passed"]:
            raise
        # Nothing left before the permit, so this is a plain "not sent".
        log.warning("PetKit %s not sent (%s)", cmd.control, type(exc).__name__)
        _release(pin, state)
        return ap.Refused("offline", "PetKit didn't answer. Nothing was sent.")
    finally:
        from . import worker
        worker.poke()
    if cmd.control == FEED:
        record_id = result
        try:
            gate.gate.sent(pin[1], cmd.value)
        except gate.GateError:
            pass
        if record_id:
            from . import worker
            worker.expect(pin[1], cmd, record_id, appliance.key)
        else:
            log.info("%s: PetKit returned no feed record id; the hub can't be told it was fed", appliance.key)
        return ap.Accepted("Sent to the feeder.")
    return ap.Accepted("Schedule saved.")


def _release(pin, state):
    if state["claim"] is not None:
        try:
            gate.gate.release(pin[1], state["claim"])
        except gate.GateError:
            log.warning("PetKit cooldown couldn't be given back")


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


async def _at_write(ctx, cmd, current):
    """Right before the one vendor write: still the account it was checked against, still in time."""
    try:
        now = await asyncio.to_thread(ctx.run, cloud.credentials)
    except Exception:  # noqa: BLE001 - any failure to re-read fails closed: nothing is sent
        raise _NotSent("the account couldn't be read again") from None
    # The account is the email and country; a new password for it is the same account.
    if not all(now[:2]) or cloud.account_hash(now) != cloud.account_hash(current):
        raise _NotSent("the account changed while the hub answered")
    if ap._clock() >= cmd.send_by:
        raise _NotSent("the command's send-by time passed")


async def _feed(client, current, pin, cmd, ctx, state):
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
        state["claim"] = gate.gate.claim(pin[1])
    except gate.GateError:
        raise _Refuse("busy", "The feeder's cooldown couldn't be checked. Nothing was sent.") from None
    if state["claim"] is None:
        raise _Refuse("busy", "Wait two minutes between feeds.")
    await _permit(ctx, cmd, state)
    await _at_write(ctx, cmd, current)
    return await cloud.feed(client, pin[1], cmd.value * 10)


async def _schedule(client, current, pin, cmd, ctx, state):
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
    await _at_write(ctx, cmd, current)
    await cloud.save_plan(client, pin[1], updated)
