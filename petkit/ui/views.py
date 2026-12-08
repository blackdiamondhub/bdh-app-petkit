"""PetKit's pages. Readings come from the connector (``reads``); feeding and schedule changes
go through the hub's confirmation sheet (``bdh.confirm`` in app.js), never through this app.
"""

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
from django.views.decorators.http import require_GET

from ..connector import reads

log = logging.getLogger(__name__)
FEED = "feed"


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
    return render(request, "petkit/index.html", {"night": is_night()})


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


def result(res, portions=None):
    """A :class:`~bdh_sdk.appliances.CommandResult` and the words the page shows for it (UX rule 43)."""
    amount = f"{portions} portion{'s' if portions != 1 else ''}" if type(portions) is int else ""
    text = ap.result_text(res.state, res.reason, done="Fed", waiting="Waiting for the feeder",
                          observed=amount, unconfirmed="Check the bowl")
    return {**res.to_dict(), "final": res.final, "text": text.to_dict()}


def _hub(key):
    """What the hub says about feeding ``key`` now: when it may next feed, and this app's open commands."""
    out = {"next_feed_at": None, "open": []}
    try:
        out["next_feed_at"] = ap.client.next_allowed(key, FEED)
        out["open"] = [result(c) for c in ap.client.open_commands(key)]
    except (ap.HubError, ValueError) as exc:
        log.info("Hub feed state unavailable (%s)", getattr(exc, "code", type(exc).__name__))
        out["error"] = True
    return out


@require_GET
@never_cache
def state(request):
    try:
        reads.refresh(5)
        current = reads.status()
    except reads.AppError as exc:
        return JsonResponse({"error": str(exc)}, status=503)
    twelve = reads.domain.twelve_hour()
    feeders = []
    for device in current["feeders"]:
        device = {key: value for key, value in dated(device, twelve).items()
                  if key not in ("sn", "firmware", "zone")}
        model = device.get("model_code")
        device["feed"] = {**reads.feed_defaults(device["id"]),
                          "portion_cups": reads.domain.cups_label(1, model),
                          "choices": [{"portions": n, "cups": reads.domain.cups_label(n, model)}
                                      for n in reads.domain.FEED_CHOICES]}
        if device["hub"] == "connected" and device.get("key"):
            device.update(_hub(device["key"]))
        feeders.append(device)
    try:
        default = str(reads.config.setting("device_id", "") or "")
    except reads.AppError:
        default = ""
    return JsonResponse({
        "account": current["account"], "feeders": feeders, "default": default,
        "now": time.time(), "updated_at": current["updated_at"], "stale": current["stale"], "error": current["error"],
        "is_admin": is_admin(request), "night": is_night(), "hub_zone": hub_zone(), "clock_24h": not twelve,
    })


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
    return JsonResponse(result(res, int(portions) if portions in ("1", "2", "3", "4", "5") else None))
