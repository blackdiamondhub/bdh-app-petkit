import hashlib
import hmac
import json
from secrets import token_urlsafe

from bdh_sdk import ADMIN, GUEST
from bdh_sdk.auth import is_admin
from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from . import service, worker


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


def _error(exc):
    return JsonResponse({"error": str(exc)}, status=exc.status)


@require_GET
@never_cache
def index(request):
    return render(request, "petkit/index.html")


@require_GET
@never_cache
def state(request):
    try:
        mode = _mode(request)
        worker.refresh(5)
        return JsonResponse({
            **service.snapshot(), "can_control": service.can_control(mode),
            "is_admin": mode == ADMIN, "actions": service.recent_actions(),
        })
    except service.AppError as exc:
        return _error(exc)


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
        draft = service.get_draft(draft_id, _mode(request), _actor(request))
    except service.AppError as exc:
        return render(request, "petkit/confirm.html", {"error": str(exc)}, status=exc.status)
    return render(request, "petkit/confirm.html", {
        "draft": draft, "can_submit": draft.state == "draft" and draft.expires_at > service.timezone.now(),
    })


@require_POST
@never_cache
def confirm(request, draft_id):
    try:
        _json(request, set())
        result = service.confirm(draft_id, _mode(request), _actor(request))
    except service.AppError as exc:
        return _error(exc)
    return JsonResponse(result)
