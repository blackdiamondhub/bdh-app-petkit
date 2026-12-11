"""PetKit's pages. Readings come from the connector (``reads``). Feeding is one 3 s hold on the page
(``feed``: the shell's page ticket, then ``petkit_feed`` through the hub, never straight to PetKit);
schedule changes go through the hub's confirmation sheet (``bdh.confirm`` in app.js).
"""

import json
import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bdh_sdk import appliances as ap
from bdh_sdk import location
from bdh_sdk.auth import is_admin
from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from ..connector import reads

log = logging.getLogger(__name__)
FEED = "feed"
#: The page's one-hold feed control (contract.PETKIT_FEEDER).
HOLD = "petkit_feed"


def hub_zone():
    """The hub's IANA zone name, for clock times the page shows in hub time."""
    try:
        zone = location.tzinfo() if location.location() else None
    except Exception:  # noqa: BLE001 - fall back to the runtime's zone
        zone = None
    return getattr(zone, "key", None) or settings.TIME_ZONE


def is_night(now=None):
    """The hub home page's warm night theme: 18:00 to 06:00 in the hub's time zone."""
    try:
        zone = ZoneInfo(hub_zone())
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo(settings.TIME_ZONE)
    hour = (now or datetime.now(zone)).astimezone(zone).hour
    return hour >= 18 or hour < 6


@require_GET
@never_cache
def index(request):
    # The page words a result itself when the hub can't (the sheet timed out, or it stopped asking):
    # it gets the same not-confirmed lines as the hub's answers, from here.
    unconfirmed = {kind or "": text for kind, text in UNCONFIRMED.items()}
    # And the "Sent" line for a command PetKit took but nothing confirmed before the page stopped asking.
    sent_lines = {kind or "": text for kind, text in SENT_LINE.items()}
    # The paused line the hub's sheet refused with (the sheet doesn't carry the words to the page).
    paused = PAUSED_ADMIN if is_admin(request) else PAUSED_GUEST
    # What a refusal the page can't act on says (a held update's feed is one): an admin is told where to look.
    not_allowed = NOT_ALLOWED_ADMIN if is_admin(request) else NOT_ALLOWED_DETAIL
    # A feeder with no Allow control (control_not_approved): this viewer's words; "{feeder}" is filled by the page.
    not_approved_text = {name: dict(zip(("tone", "words", "detail"), not_approved(name, "{feeder}", is_admin(request)),
                                        strict=True)) for name in ("feed", "other")}
    return render(request, "petkit/index.html", {"night": is_night(), "unconfirmed": unconfirmed, "paused": paused,
                                                 "not_allowed": not_allowed, "not_approved_text": not_approved_text,
                                                 "sent_lines": sent_lines})


def dated(device, twelve, now=None):
    """History rows with ``when`` ("Today 8:20 AM"), in the hub's zone and time format."""
    feeder_zone = reads.domain.zone_from(device.get("zone"))
    try:
        zone = ZoneInfo(hub_zone())
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo(settings.TIME_ZONE)
    now = now or datetime.now(zone)
    return {**device, "history": [
        {**row, "when": reads.domain.when_text(row["date"], row["time"], feeder_zone, zone, now, twelve)}
        for row in device.get("history") or []]}


# -- what a command's result says -----------------------------------------------------------------
#
# Each command the page sends has its own words (UX copy, 0.3.0). The page names the command's kind
# and what to call it (``context``); a kind it doesn't name gets GENERIC words. Only "feed" ever says
# "Fed", names portions or points at the bowl. No reason codes, and never "connector": guests read these.
# "…" only on a word that's still pending.

KINDS = ("feed", "meal_save", "meal_remove", "pause", "resume")
CONTEXT = {"name": 32, "when": 24, "amount": 24, "day": 9, "feeder": 80}
WAITING = "Waiting for the feeder…"
# A feed's in-flight words carry no "…" (UX, the one-hold feed): Sending, Sent / Waiting for the feeder.
FEED_WAITING = "Waiting for the feeder"
NOT_SENT = "Not sent"
# Refusals the person can act on; every other one is "Try again."
NOT_SENT_DETAIL = {
    "offline": "The feeder is offline.",
    "busy": "The feeder is busy. Try again in a moment.",
}
# The fallback when the time isn't known; the page puts the time in when it is.
FEED_NOT_SENT_DETAIL = {
    "rate_limited": "Too soon after the last feed. Try again in a moment.",
    "cap_reached": "Feeding limit reached. Try again later.",
}
NOT_ALLOWED = ("not_granted", "guest_not_allowed", "not_shared", "needs_ticket", "bad_ticket", "needs_screen",
               "writes_disabled", "not_admitted", "unknown_control")
NOT_ALLOWED_DETAIL = "Not allowed from here."
NOT_ALLOWED_ADMIN = f"{NOT_ALLOWED_DETAIL} Check PetKit's permissions in {reads.cloud.SETTINGS}."
# The feeder itself has no Allow control yet (hub reason control_not_approved). Allow control is the feeder's
# row in Settings → Connectors (hub /appliances/connectors/#control-<key>); an app page can't link there (the
# hub shell navigates apps only to "/" and /apps/…), so the admin is told where. A guest can't act on it.
NOT_APPROVED_HEAD = "Not available"
# The path never breaks across lines (UX): no-break spaces around the arrow.
CONNECTORS_PATH = "Settings\u00a0→\u00a0Connectors"
NOT_APPROVED_ADMIN = {"feed": f"Feeding needs “Allow control” for {{feeder}} in {CONNECTORS_PATH}.",
                      None: f"Changes need “Allow control” for {{feeder}} in {CONNECTORS_PATH}."}
NOT_APPROVED_GUEST = "Feeding isn't available right now."
NOT_DONE_DETAIL = "The feeder couldn't do it. Try again."
REPLACED = ("neutral", "Replaced", "A newer request took its place.")
# Sent, and final: the hub will learn nothing more (grey ⓘ, no spinner, not an error), with a second
# line saying where to look (UX B3). Tone "sent": the page puts the second line under the head.
SENT_LINE = {"feed": "Check the bowl to be sure.", "meal_save": "Refresh the schedule to be sure.",
             "meal_remove": "Refresh the schedule to be sure.", "pause": "Refresh the schedule to be sure.",
             "resume": "Refresh the schedule to be sure.", None: "Refresh to check."}
# PetKit's own "success" for a schedule change nothing reads back (SDK 0.67 confirmed, UX B4): an
# outlined green check (tone "conf", never the observed "good"), its head, and a second line ending in
# CONFIRMED_BY. On the wall the page puts " · <time>" after CONFIRMED_BY; phones leave it off.
CONFIRMED_BY = "Confirmed by PetKit"
CONFIRMED = {"meal_save": "Saved", "meal_remove": "Removed", "pause": "Day paused", "resume": "Day resumed",
             None: "Done"}
# Appliance control paused on the hub (P1). Guests get the guest-safe line, admins the reason.
PAUSED_GUEST = "Control is paused for now. Try again later."
PAUSED_ADMIN = "Control is paused for maintenance."
# The state notice when the page can't be read at all.
GUEST_UNAVAILABLE = "Feeding isn't available here right now."
# Bold word while it's on its way ("Sending…"), once seen, and when the feeder didn't take it.
PENDING = {"feed": "Sending", "meal_save": "Saving…", "meal_remove": "Removing…",
           "pause": "Pausing {day}…", "resume": "Resuming {day}…", None: "Sending…"}
DONE = {"feed": "Fed", "meal_save": "Saved", "meal_remove": "Removed", "pause": "Paused", "resume": "Resumed",
        None: "Done"}
NOT_DONE = {"feed": "Not fed", "meal_save": "Not saved", "meal_remove": "Not removed", "pause": "Not paused",
            "resume": "Not resumed", None: "Not done"}
UNCONFIRMED = {
    "feed": "The feeder didn't report back. Check the bowl before feeding again.",
    "meal_save": "The schedule may not have changed. Refresh to check.",
    "meal_remove": "The schedule may not have changed. Refresh to check.",
    "pause": "{day} may not be paused. Refresh to check.",
    "resume": "{day} may still be paused. Refresh to check.",
    None: "The feeder didn't report back. Refresh to check.",
}
# A day the page didn't name.
SOME_DAY = {"pause": "That day", "resume": "That day"}


def context(query):
    """What the page calls the command (meal name, day, time, amount), checked and capped."""
    out = {}
    for key, limit in CONTEXT.items():
        value = " ".join(str(query.get(key) or "").split())[:limit]
        if value and value.isprintable():
            out[key] = value
    if out.get("day") not in reads.domain.DAY_NAMES:
        out.pop("day", None)
    return out


def _seen(kind, portions, ctx):
    if kind == "feed":
        amount = f"{portions} portion{'s' if portions != 1 else ''}" if type(portions) is int else ""
        return " · ".join(part for part in (amount, amount and ctx.get("amount")) if part)
    if kind == "meal_save":
        return " · ".join(part for part in (ctx.get("name"), ctx.get("when")) if part)
    if kind == "meal_remove":
        return ctx.get("name", "")
    if kind == "pause":
        return f"No meals on {ctx['day']}." if "day" in ctx else "No meals that day."
    if kind == "resume":
        return f"{ctx['day']}'s meals are back on." if "day" in ctx else "That day's meals are back on."
    return ""


def _confirmed(kind, ctx):
    if kind == "pause":
        return f"{_seen(kind, None, ctx)} {CONFIRMED_BY}"
    return CONFIRMED_BY  # no period: a time follows it on the wall (UX)


def not_approved(kind, feeder, admin):
    """``(tone, words, detail)`` for a feeder with no Allow control: amber for an admin, who can grant it,
    with where; grey for a guest, who can't."""
    if not admin:
        # A guest only ever feeds (schedule actions are admins'); anything else keeps the plain refusal.
        return ("neutral", NOT_APPROVED_GUEST, "") if kind == "feed" else ("bad", NOT_SENT, NOT_ALLOWED_DETAIL)
    line = NOT_APPROVED_ADMIN["feed" if kind == "feed" else None]
    return ("warn", NOT_APPROVED_HEAD, line.format(feeder=feeder or "the feeder"))


def _not_sent(kind, reason, admin):
    if reason in NOT_SENT_DETAIL:
        return NOT_SENT_DETAIL[reason]
    if kind == "feed" and reason in FEED_NOT_SENT_DETAIL:
        return FEED_NOT_SENT_DETAIL[reason]
    if reason in NOT_ALLOWED:
        # Only an admin can change what's allowed, so only an admin is told where.
        return NOT_ALLOWED_ADMIN if admin else NOT_ALLOWED_DETAIL
    return "Try again."


def words(kind, state, reason, portions=None, ctx=None, admin=False, final=False, sent=False):
    """``{tone, words, detail}`` for a command of ``kind`` in ``state``. Tone: pending (neutral, a
    spinner), good (green, observed), conf (outlined green, PetKit's word), warn (amber), bad (red),
    sent (grey ⓘ, a final Sent) or neutral (grey). ``final``: the hub's ``final``
    (a ``dispatched`` that is final is "Sent", with nothing more to wait for). ``sent``: the page saw this
    command ``dispatched`` (PetKit took the request), so a timeout is "Sent", not "Not confirmed"."""
    kind = kind if kind in KINDS else None
    ctx = ctx or {}
    day = ctx.get("day")
    fill = {"day": day or SOME_DAY.get(kind, "")}
    if state == "accepted":
        text = ("pending", PENDING[kind].format(day=day) if day else PENDING[kind].replace(" {day}", ""), "")
    elif state == "dispatched" and final:
        # SDK 0.67: sent, and that is all the hub will know. Not pending, not an error, never "Fed".
        text = ("sent", "Sent", SENT_LINE[kind])
    elif state == "dispatched":
        text = ("pending", "Sent", FEED_WAITING if kind == "feed" else WAITING)
    elif state == "observed":
        text = ("good", DONE[kind], _seen(kind, portions, ctx))
    elif state == "confirmed":
        # PetKit said it saved a change nothing can read back (a schedule edit). "Fed" needs the
        # feeder's own record (observed), so a feed is never "Fed" on PetKit's word alone.
        if kind == "feed":
            text = ("sent", "Sent", SENT_LINE[kind])
        else:
            text = ("conf", CONFIRMED[kind], _confirmed(kind, ctx))
    elif state == "timed_out" and sent:
        # It reached PetKit (the page saw it dispatched), but no record came back in time: never an
        # endless wait or an alarm, only where to look (UX, a feeder that returns no record id).
        text = ("sent", "Sent", SENT_LINE[kind])
    elif state == "timed_out":
        text = ("warn", "Not confirmed", UNCONFIRMED[kind].format(**fill))
    elif state == "refused" and reason == "paused":
        text = ("bad", NOT_SENT, PAUSED_ADMIN if admin else PAUSED_GUEST)
    elif state == "refused" and reason == "control_not_approved":
        text = not_approved(kind, ctx.get("feeder"), admin)
    elif state == "refused":
        text = ("bad", NOT_SENT, _not_sent(kind, reason, admin))
    elif state == "failed" and reason == "superseded":
        # A newer request took its place: nothing went wrong.
        text = REPLACED
    else:
        text = ("bad", NOT_DONE[kind], NOT_DONE_DETAIL)
    return dict(zip(("tone", "words", "detail"), text, strict=True))


def result(res, kind=None, portions=None, ctx=None, admin=False, sent=False):
    """A :class:`~bdh_sdk.appliances.CommandResult` and the words the page shows for it."""
    return {**res.to_dict(), "final": res.final,
            "text": words(kind, res.state, res.reason, portions, ctx, admin, final=res.final, sent=sent)}


def _hub(key):
    """This app's open commands on ``key``. The one-hold feed has no rate, so there's no next-feed time to ask
    for: one feed in flight is the guard, and the state says so (``in_flight``)."""
    out = {"next_feed_at": None, "open": []}
    try:
        out["open"] = [result(c) for c in ap.client.open_commands(key)]
    except (ap.HubError, ValueError) as exc:
        code = getattr(exc, "code", type(exc).__name__)
        # The page asks every few seconds: say each kind of failure once, not on every ask.
        if code not in _hub_said:
            _hub_said.add(code)
            log.info("Hub feed state unavailable (%s); not logged again", code)
        out["error"] = True
    return out


_hub_said = set()


@require_POST
@never_cache
def feed(request):
    """The page's one hold: ``{key, portions, request_id, bdh_ticket}`` -> ``petkit_feed`` through the hub.

    The hub checks the ticket (an admin's, minted for exactly this key, control, value and request id), and
    the connector sends it once. Without a ticket nothing goes to the hub.
    """
    admin = is_admin(request)
    try:
        body = json.loads(request.body or b"{}")
    except (ValueError, TypeError):
        body = None
    if not isinstance(body, dict):
        return JsonResponse({"error": "Bad request."}, status=400)
    key, portions, rid = body.get("key"), body.get("portions"), body.get("request_id")
    if (not isinstance(key, str) or not key or len(key) > 200 or type(portions) is not int
            or portions not in reads.domain.FEED_CHOICES or (rid is not None and not isinstance(rid, str))):
        return JsonResponse({"error": "Bad request."}, status=400)
    ticket = ap.ticket(request)
    ctx = {"feeder": _feeder_name(key)}
    if ticket is None:
        return JsonResponse(_refused("needs_ticket", portions, admin))
    try:
        res = ap.client.command(key, HOLD, portions, ticket, request_id=rid or None)
    except (ap.HubError, ValueError) as exc:
        code = getattr(exc, "code", "") or "error"
        log.info("Feed not taken by the hub (%s)", code)
        if getattr(exc, "maybe_sent", False):
            # The hub may have taken it: never "Not sent". The page says so and sends nothing again.
            return JsonResponse({"command_id": None, "state": "timed_out", "reason": code, "final": True,
                                 "text": words("feed", "timed_out", code, portions, admin=admin)})
        return JsonResponse(_refused(code, portions, admin, ctx))
    return JsonResponse(result(res, "feed", portions, ctx, admin=admin))


def _feeder_name(key):
    """The connected feeder's name for ``key`` (from this app's own read), or None."""
    try:
        feeders = reads.status()["feeders"]
    except (reads.AppError, KeyError, TypeError):
        return None
    return next((f.get("name") for f in feeders if f.get("key") == key), None)


def _refused(reason, portions, admin, ctx=None):
    """A refusal before the hub made a command: nothing was sent, and there's nothing to follow."""
    return {"command_id": None, "state": "refused", "reason": reason, "final": True,
            "text": words("feed", "refused", reason, portions, ctx, admin=admin, final=True)}


@require_GET
@never_cache
def state(request):
    admin = is_admin(request)
    try:
        reads.refresh(5)
        current = reads.status()
    except reads.AppError as exc:
        # The specific reason is for an admin; a guest only learns that feeding isn't available.
        return JsonResponse({"error": str(exc) if admin else GUEST_UNAVAILABLE}, status=503)
    twelve = reads.domain.twelve_hour()
    feeders = []
    for device in current["feeders"]:
        device = {key: value for key, value in dated(device, twelve).items()
                  if key not in ("sn", "firmware", "zone")}
        model = device.get("model_code")
        device["feed"] = {**reads.feed_defaults(device["id"]), "control": HOLD,
                          "portion_cups": reads.domain.cups_label(1, model),
                          "choices": [{"portions": n, "cups": reads.domain.cups_label(n, model)}
                                      for n in reads.domain.FEED_CHOICES]}
        device["in_flight"] = reads.in_flight(device["id"])
        if device["hub"] == "connected" and device.get("key"):
            device.update(_hub(device["key"]))
        feeders.append(device)
    try:
        default = str(reads.config.setting("device_id", "") or "")
    except reads.AppError:
        default = ""
    return JsonResponse({
        "account": current["account"], "feeders": feeders, "default": default,
        "now": time.time(), "updated_at": current["updated_at"], "stale": current["stale"],
        "error": account_error(current, admin),
        "is_admin": admin, "night": is_night(), "hub_zone": hub_zone(), "clock_24h": not twelve,
    })


GUEST_ERROR = "Feeding isn't available here right now. Scheduled meals still happen."
# Words that are only for an admin: where to fix it, or the hub's own parts.
ADMIN_ONLY = ("settings", "admin", "connector", "sign in", "sign-in", "account")


def account_error(current, admin):
    """The notice at the top. An admin is told what to fix and where; a guest that feeding isn't
    available here, never the admin's steps."""
    error = current["error"] or ""
    if admin or not error:
        return error
    if current["account"] in ("not_configured", "signed_out") or any(w in error.lower() for w in ADMIN_ONLY):
        return GUEST_ERROR
    return error


@require_GET
@never_cache
def command_status(request, command_id):
    try:
        res = ap.client.status(command_id)
    except ValueError:
        return JsonResponse({"error": "Unknown request."}, status=404)
    except ap.HubError as exc:
        if exc.code == "not_found":
            return JsonResponse({"error": "Unknown request."}, status=404)
        log.info("Command status unavailable (%s)", exc.code)
        return JsonResponse({"error": "The hub couldn't say."}, status=503)
    portions = request.GET.get("portions")
    kind = request.GET.get("kind")
    return JsonResponse(result(res, kind if kind in KINDS else None,
                               int(portions) if portions in ("1", "2", "3", "4", "5") else None,
                               context(request.GET), is_admin(request), sent=request.GET.get("sent") == "1"))
