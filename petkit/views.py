import hashlib
import hmac
import json
from datetime import datetime
from secrets import token_urlsafe
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bdh_sdk import ADMIN, GUEST, location
from bdh_sdk.auth import is_admin
from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from . import domain, service, worker


def _mode(request):
    return ADMIN if is_admin(request) else GUEST


def _actor(request):
    user = getattr(request, "user", None)
    identity = str(getattr(user, "pk", "") or "")
    # Hub-signed mode is authoritative; session-scoped drafts stay on this screen.
    session = getattr(request, "session", None)
    if session is not None:
        if not session.get("petkit_actor"):
            session["petkit_actor"] = token_urlsafe(24)
        identity += ":" + session["petkit_actor"]
    return hmac.new(settings.SECRET_KEY.encode(), identity.encode(), hashlib.sha256).hexdigest()


def _json(request, keys):
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        raise service.AppError("Invalid JSON.") from None
    if not isinstance(data, dict) or set(data) != keys:
        raise service.AppError("Unexpected or missing fields.")
    return data


def _error(exc, **extra):
    # ``sent: False`` is a promise: this app refused the request before anything reached PETKIT.
    # The page shows "Not sent" only for a reply carrying it; any other failure is "maybe".
    body = {"app": "petkit", "sent": False, "error": str(exc), **extra}
    if exc.reason:
        body["reason"] = exc.reason
    return JsonResponse(body, status=exc.status)


def _result(result, **extra):
    return JsonResponse({"app": "petkit", **result, **extra})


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
        zone = location.tzinfo() if location.location() else ZoneInfo(settings.TIME_ZONE)
    except Exception:  # noqa: BLE001 - the theme must never break the page
        zone = ZoneInfo(settings.TIME_ZONE)
    hour = (now or datetime.now(zone)).astimezone(zone).hour
    return hour >= 18 or hour < 6


def _page(request, template, context=None, status=200):
    return render(request, template, {"night": is_night(), **(context or {})}, status=status)


@require_GET
@never_cache
def index(request):
    return _page(request, "petkit/index.html")


def dated(device, twelve, now=None):
    """History rows with ``when`` ("Today 8:20 AM"), in the hub's zone and time format."""
    if not device:
        return device
    feeder_zone = domain.zone_from(device.get("zone"))
    try:
        zone = ZoneInfo(hub_zone())
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo(settings.TIME_ZONE)
    now = now or datetime.now(zone)
    return {**device, "history": [
        {**row, "when": domain.when_text(row["date"], row["time"], feeder_zone, zone, now, twelve)}
        for row in device.get("history") or []]}


@require_GET
@never_cache
def state(request):
    try:
        mode = _mode(request)
        worker.refresh(5)
        current = service.snapshot()
        twelve = domain.twelve_hour()
        return JsonResponse({
            **current, "device": dated(current["device"], twelve), "clock_24h": not twelve,
            "can_control": service.can_control(mode),
            "is_admin": mode == ADMIN, "actions": service.recent_actions(),
            "feed": service.feed_state(current["device"]), "night": is_night(), "hub_zone": hub_zone(),
        })
    except service.AppError as exc:
        return _error(exc)


@require_GET
@never_cache
def feed_status(request):
    """Cheap readiness for an open hold (the voice page); never waits for a sync."""
    try:
        return _result(service.feed_status(_mode(request)))
    except service.AppError as exc:
        return _error(exc)


@require_POST
@never_cache
def feed(request):
    """The Today page's hold: feed now. A ``sent: false`` reply means nothing was sent."""
    try:
        data = _json(request, {"intent", "portions", "scope"})
        result = service.feed_now(data["portions"], _mode(request), _actor(request),
                                  intent=data["intent"], scope=data["scope"])
    except service.AppError as exc:
        return _error(exc, feed=_feed_state())
    return _result(result, feed=_feed_state())


def _feed_state():
    try:
        return service.feed_state(service.snapshot()["device"])
    except service.AppError:
        return None


@require_POST
@never_cache
def prepare(request):
    try:
        data = _json(request, {"portions"})
        draft = service.prepare_feed(data["portions"], _mode(request), _actor(request))
    except service.AppError as exc:
        return _error(exc)
    return _draft_response(draft)


@require_POST
@never_cache
def prepare_plan(request):
    try:
        data = _json(request, {"change", "revision"})
        draft = service.prepare_plan(data["change"], data["revision"], _mode(request), _actor(request))
    except service.AppError as exc:
        return _error(exc)
    return _draft_response(draft)


def _draft_response(draft):
    return JsonResponse({
        "id": str(draft.pk), "summary": draft.summary, "expires_at": draft.expires_at.isoformat(),
        "confirm_url": reverse("petkit_confirm", args=[draft.pk]),
    }, status=201)


@require_GET
@never_cache
def confirmation(request, draft_id):
    try:
        # The first screen to open a voice request owns it.
        draft = service.get_draft(draft_id, _mode(request), _actor(request), claim_screen=True)
    except service.AppError as exc:
        return _page(request, "petkit/confirm.html", {"error": str(exc)}, status=exc.status)
    portions = draft.payload.get("portions") if draft.kind == "feed" else None
    device = service.snapshot()["device"]
    device = device if device and device["id"] == draft.device_id else None
    food = device and device.get("food_low")
    return _page(request, "petkit/confirm.html", {
        "draft": draft, "can_submit": draft.state == "draft" and draft.expires_at > service.timezone.now(),
        "portions": portions, "cups": service.domain.cups_label(portions, draft.model),
        "model": device["model"] if device else "",
        "food_warning": None if device is None or food is False else ("Food low" if food else "Food level unknown"),
        "cooldown": service.cooldown_left(draft.device_id) if draft.kind == "feed" else 0,
    })


@require_POST
@never_cache
def confirm(request, draft_id):
    try:
        _json(request, set())
        result = service.confirm(draft_id, _mode(request), _actor(request))
    except service.AppError as exc:
        return _error(exc)
    return _result(result)
