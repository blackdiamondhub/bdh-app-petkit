"""Shared policy, cached status and durable one-use confirmations."""

import asyncio
import hashlib
import hmac
import json
import logging
import math
import uuid
from datetime import timedelta

from bdh_sdk import ADMIN, ALL_MODES
from bdh_sdk.settings import as_bool
from bdh_sdk.storage import app_state
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import (
    IntegrityError,
    OperationalError,
    close_old_connections,
    transaction,
)
from django.db.models import Q
from django.utils import timezone

from . import cloud, config, domain
from .errors import AppError, Conflict, PermissionDenied, Unavailable, WritesMoved
from .models import ActionDraft, DeviceGate

log = logging.getLogger(__name__)
state = app_state("petkit")
MAX_AGE = 300
COOLDOWN = 120
# Don't make readers wait on PETKIT again right after a failed attempt.
RETRY_AFTER = 30


def can_control(mode):
    if mode == ADMIN:
        return True
    if mode not in ALL_MODES:
        return False
    try:
        return as_bool(config.setting("guest_control", False))
    except ValueError:
        raise Unavailable("Guest feeding settings are invalid. Ask an admin to review them.") from None


def binding(current=None):
    return hmac.new(settings.SECRET_KEY.encode(), json.dumps(
        cloud.credentials() if current is None else current,
    ).encode(), hashlib.sha256).hexdigest()


def selected_id():
    return str(config.setting("device_id", "") or "")


def _saved():
    saved = state.get("snapshot", {})
    return saved if saved.get("binding") == binding() else {}


def device_choices():
    from . import worker
    # The hub's hook timeout is 5.5 s, including the wake. Right after the
    # account is saved this lets the list show whether sign-in worked.
    worker.refresh(3.5)
    saved = _saved()
    devices = saved.get("devices", [])
    choices = [("", _choices_label(saved, devices))]
    choices.extend((item["public"]["id"], f'{item["public"]["name"]} - {item["public"]["model"]}')
                   for item in devices)
    selected = selected_id()
    if selected and selected not in {value for value, _ in choices}:
        choices.append((selected, "Previously selected feeder (not currently discovered)"))
    return choices


def _choices_label(saved, devices):
    account = account_state(saved)
    if account == "not_configured":
        return "Not signed in: enter the PETKIT email and password, then Save"
    if account == "checking":
        return "Signing in to PETKIT... reopen this page in a minute"
    if account == "signed_out":
        return f'Not signed in: {saved.get("error") or "PETKIT sign-in failed."}'
    if not devices:
        return "Signed in, but this account has no feeders"
    return "Signed in. Select a feeder"


def account_state(saved=None):
    """``not_configured``, ``checking``, ``signed_out`` or ``signed_in``."""
    if not all(cloud.credentials()[:2]):
        return "not_configured"
    saved = _saved() if saved is None else saved
    if "signed_in" not in saved:
        # Snapshots from before sign-in was tracked only stored a success.
        return "signed_in" if saved.get("updated_at") is not None else (
            "signed_out" if saved.get("error") else "checking")
    return "signed_in" if saved["signed_in"] else "signed_out"


def record_failure(message, current=None):
    """Keep the last good devices, but show ``message`` for these credentials."""
    current = cloud.credentials() if current is None else current
    state.set("snapshot", {**_saved(), "binding": binding(current), "error": message,
                           "signed_in": cloud.bridge.signed_in(current),
                           "attempted_at": timezone.now().timestamp()})


def poll():
    current = cloud.credentials()
    key = binding(current)
    if not all(current[:2]):
        state.set("snapshot", {"binding": key, "error": "Connect your PETKIT account in hub admin settings."})
        return
    try:
        devices = cloud.bridge.call(cloud.read, current)
    except cloud.CloudError as exc:
        log.warning("PETKIT sync unavailable (%s)", type(exc).__name__)
        record_failure(str(exc), current)
        return
    state.set("snapshot", {
        "binding": key, "devices": devices, "updated_at": timezone.now().timestamp(),
        "attempted_at": timezone.now().timestamp(), "error": "", "signed_in": True,
    })


def needs_sync():
    saved = _saved()
    now = timezone.now().timestamp()
    updated, attempted = saved.get("updated_at"), saved.get("attempted_at")
    return ((updated is None or now - updated > MAX_AGE)
            and (attempted is None or now - attempted > RETRY_AFTER))


def snapshot():
    current = cloud.credentials()
    saved = _saved()
    updated = saved.get("updated_at")
    age = max(0, timezone.now().timestamp() - updated) if updated is not None else None
    stale = age is None or age > MAX_AGE or bool(saved.get("error"))
    selected = selected_id()
    device = next((item["public"] for item in saved.get("devices", []) if item["public"]["id"] == selected), None)
    if device is not None:
        # "Today" and the next meal are worked out now, in the feeder's zone, not when it last synced.
        device = domain.live(device)
    error = saved.get("error") or ""
    if not all(current[:2]):
        error = "Connect your PETKIT account in hub admin settings."
    elif not saved:
        error = "Signing in to PETKIT. Account setup and feeder selection are in hub admin settings."
    elif not selected:
        error = error or "Choose a discovered feeder in hub admin settings."
    elif not device:
        error = error or "The selected feeder was not returned by PETKIT. Check its sharing permissions."
    elif stale:
        error = error or "This status is out of date. Controls are unavailable until PETKIT syncs."
    return {
        "configured": bool(all(current[:2])), "account": account_state(saved), "device": device,
        "updated_at": updated, "stale": stale, "error": error,
    }


def _usable(mode, kind):
    if kind in ("feed", "plan"):
        raise WritesMoved()
    if mode not in ALL_MODES or (kind == "plan" and mode != ADMIN) or not can_control(mode):
        raise PermissionDenied("Admin access is required." if kind == "plan" else
                               "Feeding is not permitted. Ask an admin to review guest feeding settings.",
                               reason="Admins only")
    current = snapshot()
    device = current["device"]
    if current["stale"] or current["error"] or device is None:
        raise Unavailable(current["error"] or "Wait for a complete PETKIT update.", reason="Not ready")
    if not device["supported"]:
        raise AppError(device["control_note"], reason="Not supported")
    if kind == "feed" and not device["can_feed"]:
        raise Unavailable(device["control_note"], reason=not_ready_reason(device))
    if kind == "plan" and (device["online"] is not True or not device["plan_editable"]):
        raise Unavailable("This feeder's schedule cannot be edited safely here. Use the PETKIT app.")
    return device


def not_ready_reason(device):
    if device["online"] is False:
        return "Feeder offline"
    if device["feeding"] is True:
        return "Feeding now"
    return "Feeder not ready"


def cooldown_left(device_id=None, now=None):
    """Whole seconds until the feeder takes another command from the hub (0 when it can)."""
    gate = DeviceGate.objects.filter(device_id=selected_id() if device_id is None else device_id).first()
    if gate is None or gate.last_attempt is None:
        return 0
    left = (gate.last_attempt + timedelta(seconds=COOLDOWN) - (now or timezone.now())).total_seconds()
    return max(0, math.ceil(left))


def feed_scope(device_id=None):
    """Ties a hold to the account and feeder on screen; a settings change makes it stale."""
    device_id = selected_id() if device_id is None else device_id
    if not device_id:
        return None
    return hmac.new(settings.SECRET_KEY.encode(), f"petkit-feed-scope:{binding()}:{device_id}".encode(),
                    hashlib.sha256).hexdigest()[:32]


def feed_state(device=None):
    """Inline feed controls: the last-used amount, cups per chip and any cooldown."""
    selected = selected_id()
    gate = DeviceGate.objects.filter(device_id=selected).first() if selected else None
    now = timezone.now()
    left = cooldown_left(selected, now) if selected else 0
    last = gate.last_portions if gate and gate.last_portions in domain.FEED_CHOICES else 1
    model = device["model_code"] if device else None
    return {
        # Clients keep the newest of these; a reply that started earlier can't undo a cooldown.
        "as_of": now.timestamp(),
        "device_id": selected or None,
        "scope": feed_scope(selected),
        "cooldown_seconds": left,
        "cooldown_until": (now + timedelta(seconds=left)).isoformat() if left else None,
        "last_portions": last,
        "portion_cups": domain.cups_label(1, model),
        "choices": [{"portions": count, "cups": domain.cups_label(count, model)}
                    for count in domain.FEED_CHOICES],
    }


def feed_status(mode):
    """For a page that is already showing a hold: can it feed right now, and if not why."""
    current = snapshot()
    try:
        _usable(mode, "feed")
        reason = None
    except AppError as exc:
        reason = exc.reason or "Not ready"
    feed = feed_state(current["device"])
    return {"feed": feed, "ready": reason is None, "reason": reason}


def _intent(value):
    try:
        return uuid.UUID(value) if isinstance(value, str) and len(value) == 36 else None
    except ValueError:
        return None


def feed_now(count, mode, actor="", intent=None, scope=None):
    """One hold on the page: a single-use draft confirmed at once, with every check of ``confirm``.

    ``intent`` is a fresh id the page makes for each completed hold. It becomes the draft's
    key, so the same request can never send twice (a replay, a retry after the cooldown or
    a restart all find it used). ``scope`` is what the page was showing (account and feeder).
    """
    raise WritesMoved()
    if type(count) is not int or count not in domain.FEED_CHOICES:
        raise AppError("Choose 1 to 5 portions.", reason="Choose an amount")
    key = _intent(intent)
    if key is None:
        raise AppError("This request has no hold id. Nothing was sent.", reason="Not ready")
    if ActionDraft.objects.filter(pk=key).exists():
        raise Conflict("This hold has already been used. Nothing more was sent.", reason="Already used")
    if not isinstance(scope, str) or not hmac.compare_digest(scope, feed_scope() or ""):
        raise Conflict("The account or feeder changed. Nothing was sent.", reason="Settings changed")
    if can_control(mode) and cooldown_left():
        # Checked again, atomically, when the draft is claimed.
        raise Conflict("Wait two minutes between feeds.", reason="Too soon")
    draft = prepare_feed(count, mode, actor, pk=key)
    return confirm(draft.pk, mode, actor)


def prepare_feed(count, mode, actor="", pk=None):
    raise WritesMoved()
    if type(count) is not int or count not in range(1, 6):
        raise AppError("Choose 1 to 5 portions.")
    device = _usable(mode, "feed")
    return _new_draft("feed", device, {"portions": count}, mode, actor,
                      f'Feed {device["name"]}: {count} portion{"s" if count != 1 else ""}', pk=pk)


def prepare_plan(change, expected_revision, mode, actor=""):
    raise WritesMoved()
    device = _usable(mode, "plan")
    if expected_revision != device["plan_revision"]:
        raise Conflict("The schedule has changed. Reload it before editing.")
    saved = next(item for item in _saved()["devices"] if item["public"]["id"] == device["id"])
    try:
        domain.apply_change(saved["plan"]["feedDailyList"], change)
    except domain.InvalidPlan as exc:
        raise AppError(str(exc)) from None
    day = domain.DAY_NAMES[change["day"] - 1]
    operation = change["operation"]
    twelve = domain.twelve_hour()
    # Shown in the hub's clock format ("6:00 PM"); the saved change keeps "HH:MM" and int portions.
    if operation == "pause":
        summary = f'{"Pause" if change["paused"] else "Resume"} {day} meals'
    elif operation == "remove":
        summary = f'Remove {day} meal at {domain.clock_text(change["original_seconds"], twelve)}'
    else:
        hours, minutes = map(int, change["time"].split(":"))
        count = change["portions"]
        amount = f'{count} portion{"s" if count != 1 else ""}'
        cups = domain.cups_label(count, device["model_code"])
        summary = (f'{operation.title()} {day} meal: {domain.clock_text(hours * 3600 + minutes * 60, twelve)}, '
                   f'{amount}{f" · {cups}" if cups else ""}')
    return _new_draft("plan", device, {"change": change, "revision": expected_revision},
                      mode, actor, summary)


def _new_draft(kind, device, payload, mode, actor, summary, pk=None):
    now = timezone.now()
    try:
        with transaction.atomic():
            return ActionDraft.objects.create(
                **({"pk": pk} if pk else {}),
                kind=kind, device_id=device["id"], model=device["model_code"], binding=binding(),
                mode=mode, actor=actor, payload=payload, summary=summary[:240],
                expires_at=now + timedelta(minutes=3),
            )
    except IntegrityError:
        raise Conflict("This hold has already been used. Nothing more was sent.", reason="Already used") from None


def get_draft(draft_id, mode, actor="", claim_screen=False):
    """A draft for this screen only.

    A voice draft starts unbound (the assistant doesn't know the screen); the first screen
    that opens its page (``claim_screen``) owns it, and no other session can open or send it.
    Known limit, accepted for the beta: the SDK gives apps no screen id, so if another
    same-role session opens the link first, that session owns the draft instead.
    """
    try:
        draft = ActionDraft.objects.get(pk=draft_id)
    except (ActionDraft.DoesNotExist, ValidationError):
        raise AppError("Confirmation not found.", reason="Expired") from None
    if draft.mode != mode:
        raise PermissionDenied("Open this confirmation on the screen that requested it.", reason="Other screen")
    if draft.actor != actor:
        if not (claim_screen and actor and not draft.actor
                and ActionDraft.objects.filter(pk=draft.pk, actor="").update(actor=actor) == 1):
            raise PermissionDenied("Open this confirmation on the screen that requested it.", reason="Other screen")
        draft.actor = actor
    if draft.binding != binding() or draft.device_id != selected_id():
        raise Conflict("Account or selected feeder changed. Start again.", reason="Settings changed")
    if not can_control(mode) or (draft.kind == "plan" and mode != ADMIN):
        raise PermissionDenied("You no longer have permission for this action.", reason="Admins only")
    return draft


def _claim(draft_id):
    now = timezone.now()
    try:
        with transaction.atomic():
            draft = ActionDraft.objects.select_for_update().get(pk=draft_id)
            if draft.state != "draft":
                raise Conflict("This confirmation has already been used. Check its result; do not retry.",
                               reason="Already used")
            if draft.expires_at <= now:
                raise Conflict("This confirmation expired. Start again.", reason="Expired")
            gate, _ = DeviceGate.objects.get_or_create(device_id=draft.device_id)
            previous = gate.last_attempt
            # The two-minute cooldown is for feeds only; schedule saves neither start nor wait for it.
            # Compare-and-set in one statement: two screens (Today and voice) can't both pass.
            if draft.kind == "feed" and not DeviceGate.objects.filter(
                Q(last_attempt__isnull=True) | Q(last_attempt__lte=now - timedelta(seconds=COOLDOWN)),
                device_id=draft.device_id,
            ).update(last_attempt=now):
                raise Conflict("Wait two minutes between feeds. Check the last result before trying again.",
                               reason="Too soon")
            if ActionDraft.objects.filter(pk=draft.pk, state="draft").update(
                state="checking", attempted_at=now,
            ) != 1:
                raise Conflict("This confirmation has already been used.", reason="Already used")
        draft.claimed_at, draft.previous_attempt = now, previous
        return draft
    except OperationalError:
        raise Conflict("Another feeder action is in progress. This request was not sent.",
                       reason="Busy") from None


def _release(draft):
    """Give the cooldown back after a refusal that is guaranteed to have sent nothing.

    Only while the gate still holds this claim's timestamp: a later claim is never undone.
    Accepted, uncertain and anything past the send stage keep the cooldown. Schedule
    saves never took it, so there is nothing to give back.
    """
    if draft.kind != "feed":
        return
    DeviceGate.objects.filter(device_id=draft.device_id, last_attempt=draft.claimed_at).update(
        last_attempt=draft.previous_attempt)


async def _execute(client, draft, authorize_send):
    raise WritesMoved()
    devices = await cloud.read(client)
    entry = next((item for item in devices if item["public"]["id"] == draft.device_id), None)
    if entry is None or entry["public"]["model_code"] != draft.model:
        raise Conflict("The feeder is unavailable or its model changed.", reason="Feeder not ready")
    device = entry["public"]
    if draft.kind == "feed":
        if not device["can_feed"]:
            raise Unavailable("The feeder is not ready. No command was sent.", reason=not_ready_reason(device))
        await asyncio.to_thread(authorize_send)
        await cloud.feed(client, draft.device_id, draft.payload["portions"] * 10)
    else:
        if device["online"] is not True or not device["plan_editable"]:
            raise Unavailable("The cloud plan is not editable. No command was sent.")
        days = entry["plan"]["feedDailyList"]
        if domain.revision(days) != draft.payload["revision"]:
            raise Conflict("The PETKIT schedule changed. Reload it; no changes were sent.")
        try:
            updated = domain.apply_change(days, draft.payload["change"])
        except domain.InvalidPlan as exc:
            raise AppError(str(exc)) from None
        await asyncio.to_thread(authorize_send)
        await cloud.save_plan(client, draft.device_id, updated)


def confirm(draft_id, mode, actor=""):
    raise WritesMoved()
    draft = get_draft(draft_id, mode, actor)
    _usable(mode, draft.kind)
    draft = _claim(draft.pk)
    current = cloud.credentials()

    def authorize_send():
        close_old_connections()
        try:
            if not (binding() == draft.binding and selected_id() == draft.device_id
                    and can_control(mode) and (draft.kind != "plan" or mode == ADMIN)
                    and timezone.now() < draft.expires_at):
                raise PermissionDenied("Account, feeder or permissions changed. No command was sent.",
                                       reason="Settings changed")
            if ActionDraft.objects.filter(pk=draft.pk, state="checking").update(state="sending") != 1:
                raise Conflict("This confirmation has already been used.", reason="Already used")
            if draft.kind == "feed":
                # The default amount follows what was actually sent, not what was refused.
                DeviceGate.objects.filter(device_id=draft.device_id).update(
                    last_portions=draft.payload["portions"])
        finally:
            close_old_connections()

    try:
        cloud.bridge.call(_execute, current, draft, authorize_send)
    except AppError as exc:
        # Only a draft that never reached the send stage can be called "not sent".
        if ActionDraft.objects.filter(pk=draft.pk, state="checking").update(
            state="rejected", message=str(exc),
        ) == 1:
            _release(draft)
            _refresh_after_action()
            raise
        message = "Outcome unknown. Check the feeder and PETKIT history before feeding again."
        ActionDraft.objects.filter(pk=draft.pk).update(state="uncertain", message=message)
        _refresh_after_action()
        return {"state": "uncertain", "message": message, "sent": None}
    except cloud.CloudError:
        # Not sent only if this call itself moves the draft from "checking" to "rejected".
        # Anything else (sending, or already marked uncertain) may have reached PETKIT.
        if ActionDraft.objects.filter(pk=draft.pk, state="checking").update(
            state="rejected", message="PETKIT preflight failed. No command was sent.",
        ) == 1:
            _release(draft)
            log.warning("PETKIT %s preflight failed", draft.kind)
            _refresh_after_action()
            return {"state": "rejected", "message": "PETKIT preflight failed. No command was sent.", "sent": False}
        message = "Outcome unknown. Check the feeder and PETKIT history before feeding again."
        ActionDraft.objects.filter(pk=draft.pk, state__in=("sending", "uncertain")).update(
            state="uncertain", message=message)
        log.warning("PETKIT %s outcome unknown", draft.kind)
        _refresh_after_action()
        return {"state": "uncertain", "message": message, "sent": None}
    message = ("PETKIT accepted the feed request. Dispensing is not yet confirmed. Check the feeder or history."
               if draft.kind == "feed" else
               "PETKIT accepted the schedule change. Reload after the next sync to verify it.")
    ActionDraft.objects.filter(pk=draft.pk).update(state="accepted", message=message)
    _refresh_after_action()
    return {"state": "accepted", "message": message, "sent": True}


def _refresh_after_action():
    # Do not let a second draft use the pre-command cached status/plan.
    saved = _saved()
    state.set("snapshot", {**saved, "error": "Waiting for a fresh PETKIT update after the command."})
    from .worker import poke
    poke()


def recent_actions():
    return [
        {"summary": draft.summary, "state": draft.state,
         "message": draft.message or "Outcome not confirmed. Do not automatically retry.",
         "time": draft.attempted_at.isoformat()}
        for draft in ActionDraft.objects.filter(
            device_id=selected_id(), binding=binding(), attempted_at__isnull=False,
        ).order_by("-attempted_at")[:10]
    ]
