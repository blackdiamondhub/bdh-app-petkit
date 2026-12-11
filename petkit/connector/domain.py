"""Model-specific interpretation. Raw PetKit amounts are not measured grams."""

import copy
import hashlib
import json
import re
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import config

SUPPORTED_MODELS = frozenset({"d4"})
# PetKit's published portion size per model (Fresh Element Solo: 1 portion = 1/10 cup).
# Models without a published figure show portions only.
CUP_PER_PORTION = {"d4": Decimal("0.1"), "d4h": Decimal("0.1")}
FEED_CHOICES = range(1, 6)
MODEL_NAMES = {"d4": "Fresh Element Solo"}
DISPENSED = "Dispensed"
UNCONFIRMED = "Unconfirmed"
#: A meal later today that PetKit has logged but not run yet (UX: grey "Later today", never "Unconfirmed").
UPCOMING = "Later today"
#: A planned meal just past its time with no result yet (UX: grey "Due", for DUE_MINUTES), then grey
#: "Not recorded". Neither counts in "Today N of M".
DUE = "Due"
NOT_RECORDED = "Not recorded"
DUE_MINUTES = 15
#: Outcomes that are only a reading of "no result yet": re-worded every time the history is read.
UNRESOLVED = frozenset({UNCONFIRMED, UPCOMING, DUE, NOT_RECORDED})
DAY_NAMES = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
ITEM_KEYS = frozenset({
    "amount", "amount1", "amount2", "deviceId", "deviceType", "id", "name", "petAmount", "time",
})


class InvalidPlan(ValueError):
    pass


def portions(raw, model):
    if model in SUPPORTED_MODELS and type(raw) in (int, float) and raw >= 0 and raw % 10 == 0:
        return int(raw // 10)
    return None


def amount_label(raw, model):
    count = portions(raw, model)
    if count is not None:
        return f"{count} portion{'s' if count != 1 else ''}"
    return "Amount unavailable" if raw is None else f"{raw} PetKit units"


def cups_label(count, model):
    """``"0.2 cup"`` for 2 portions on a D4: one decimal, never a fraction. None if unknown."""
    per = CUP_PER_PORTION.get(model)
    if per is None or type(count) is not int or count < 0:
        return None
    value = (per * count).quantize(Decimal("0.1"))
    return f"{value} {'cup' if value <= 1 else 'cups'}"


def zone_info(zone):
    """What the cached snapshot keeps of a zone, so "today" is worked out when it's read."""
    if isinstance(zone, ZoneInfo):
        return {"name": zone.key}
    offset = zone.utcoffset(None)
    return {"offset_minutes": int(offset.total_seconds() // 60)} if offset is not None else None


def zone_from(info):
    if isinstance(info, dict):
        if isinstance(info.get("name"), str):
            try:
                return ZoneInfo(info["name"])
            except (ZoneInfoNotFoundError, ValueError):
                pass
        minutes = info.get("offset_minutes")
        if type(minutes) is int and -14 * 60 <= minutes <= 14 * 60:
            return timezone(timedelta(minutes=minutes))
    return ZoneInfo(config.hub_zone_name())


def zone_label(zone, now=None):
    """``"PST (UTC-8)"``; the offset alone (``"UTC+5:30"``) when the zone has no letter abbreviation."""
    moment = (now or datetime.now(zone)).astimezone(zone)
    minutes = int(moment.utcoffset().total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    hours, rest = divmod(abs(minutes), 60)
    offset = "UTC" if not minutes else f"UTC{sign}{hours}" + (f":{rest:02d}" if rest else "")
    abbr = moment.tzname() or ""
    return f"{abbr} ({offset})" if re.fullmatch(r"[A-Z]{2,5}", abbr) and abbr != "UTC" else offset


def live(device, now=None):
    """The parts of a feeder's status that depend on the time it's read, in the feeder's zone."""
    zone = zone_from(device.get("zone"))
    now = (now or datetime.now(zone)).astimezone(zone)
    rows = device.get("schedule") or []
    # Applied when read, so a snapshot cached before this rule also shows the fixed name.
    model = device.get("model")
    return {**device, "name": display_name(device.get("name"), model),
            "history": upcoming(device.get("history") or [], zone, now),
            "amount_choices": amount_choices(device.get("model_code")),
            "next_meal": next_meal(rows, now), "today": meals_today(rows, device.get("history") or [], now),
            # Today in the feeder's zone, as the schedule numbers days (1 = Sunday).
            "weekday": (now.weekday() + 1) % 7 + 1, "zone_label": zone_label(zone, now)}


def feeder_zone(feeder):
    if feeder.locale:
        try:
            return ZoneInfo(feeder.locale), feeder.locale, True
        except ZoneInfoNotFoundError:
            pass
    offset = feeder.timezone
    if type(offset) in (int, float) and -14 <= offset <= 14:
        zone = timezone(timedelta(hours=offset))
        return zone, str(zone), True
    return ZoneInfo(config.hub_zone_name()), f"{config.hub_zone_name()} (hub fallback)", False


def revision(days):
    return hashlib.sha256(json.dumps(days, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def editable_plan(days):
    if not isinstance(days, list) or len(days) != 7:
        return False
    seen = set()
    for day in days:
        if not isinstance(day, dict):
            return False
        number = day.get("repeats")
        if type(number) is not int or number not in range(1, 8) or number in seen:
            return False
        seen.add(number)
        if day.get("suspended") not in (0, 1) or not isinstance(day.get("items"), list):
            return False
        times = set()
        for item in day["items"]:
            if not isinstance(item, dict) or set(item) - ITEM_KEYS:
                return False
            seconds = item.get("time")
            if (type(seconds) is not int or not 0 <= seconds < 86400
                    or seconds in times or item.get("id") not in (None, 0, "0", seconds, str(seconds))
                    or portions(item.get("amount"), "d4") not in range(1, 6)
                    or item.get("amount1", 0) not in (0, None)
                    or item.get("amount2", 0) not in (0, None)):
                return False
            times.add(seconds)
    return True


def schedule_rows(days, model):
    if not isinstance(days, list):
        return []
    rows = []
    for day in days:
        number = day.get("repeats")
        if type(number) is not int or number not in range(1, 8):
            continue
        for item in day.get("items") or []:
            seconds = item.get("time")
            if type(seconds) is not int or not 0 <= seconds < 86400:
                continue
            rows.append({
                "day": number, "day_name": DAY_NAMES[number - 1],
                "seconds": seconds, "time": clock_time(seconds),
                "name": str(item.get("name") or "Meal")[:80],
                "portions": portions(item.get("amount"), model),
                "amount": amount_label(item.get("amount"), model),
                "cups": cups_label(portions(item.get("amount"), model), model),
                "paused": day.get("suspended") != 0,
            })
    return sorted(rows, key=lambda row: (row["day"], row["seconds"]))


def clock_time(seconds):
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}"


def twelve_hour():
    """The hub clock is 12-hour at every site, so PetKit times match it ("5:22 PM").

    Not tied to units: Canada is metric but reads a 12-hour clock. A hub-wide clock
    setting, when there is one, plugs in here."""
    return True


def clock_text(seconds, twelve):
    """``"5:22 PM"`` on a 12-hour hub, ``"17:22"`` on a 24-hour one."""
    hours, minutes = divmod(seconds // 60 % (24 * 60), 60)
    if not twelve:
        return f"{hours:02d}:{minutes:02d}"
    return f"{hours % 12 or 12}:{minutes:02d} {'AM' if hours < 12 else 'PM'}"


def when_text(date, hhmm, feeder_zone, hub_zone, now, twelve):
    """A record's feeder wall-clock time in the hub's zone: ``"Today 8:20 AM"``,
    ``"Yesterday 8:20 AM"`` or ``"Mon, Nov 30 8:20 AM"``."""
    try:
        day = datetime.strptime(date, "%Y%m%d").date()
    except (TypeError, ValueError):
        return "Unknown date"
    try:
        clock = time.fromisoformat(hhmm)
    except (TypeError, ValueError):
        clock = None
    if clock is not None:
        moment = datetime.combine(day, clock, tzinfo=feeder_zone).astimezone(hub_zone)
        day = moment.date()
    today = now.astimezone(hub_zone).date()
    label = ("Today" if day == today else "Yesterday" if day == today - timedelta(days=1)
             else f"{DAY_NAMES[(day.weekday() + 1) % 7][:3]}, {day:%b} {day.day}")
    if clock is None:
        return label
    return f"{label} {clock_text(moment.hour * 3600 + moment.minute * 60, twelve)}"


def display_name(name, model):
    """The feeder's own name in normal case. PetKit's default name is the model in capitals."""
    text = " ".join(str(name or "").split())[:80]
    model = str(model or "")
    if not text:
        return model or "PetKit feeder"
    if text.lower() == model.lower():
        return model
    if text.isupper():
        return " ".join(word[:1].upper() + word[1:].lower() for word in text.split(" "))
    return text


def amount_choices(model):
    """The schedule editor's amounts, worded like the feed chips: ``"2 portions · 0.2 cup"``."""
    choices = []
    for count in FEED_CHOICES:
        label = f"{count} portion{'s' if count != 1 else ''}"
        cups = cups_label(count, model)
        choices.append({"portions": count, "label": f"{label} · {cups}" if cups else label})
    return choices


def next_meal(rows, now):
    # Calendar comparisons retain the feeder's wall-clock schedule across DST.
    for offset in range(8):
        date = now.date() + timedelta(days=offset)
        weekday = (date.weekday() + 1) % 7 + 1
        today_seconds = now.hour * 3600 + now.minute * 60 + now.second
        for row in rows:
            if (row["day"] == weekday and not row["paused"]
                    and (offset or row["seconds"] > today_seconds)):
                return {**row, "date": date.isoformat(), "is_today": offset == 0}
    return None


def validate_change(change):
    if not isinstance(change, dict) or change.get("operation") not in ("add", "edit", "remove", "pause"):
        raise InvalidPlan("Choose a schedule operation.")
    operation = change["operation"]
    keys = {"operation", "day"}
    if operation in ("edit", "remove"):
        keys.add("original_seconds")
    if operation in ("add", "edit"):
        keys.update(("time", "portions", "name"))
    if operation == "pause":
        keys.add("paused")
    if set(change) != keys:
        raise InvalidPlan("Unexpected or missing schedule fields.")
    if type(change["day"]) is not int or change["day"] not in range(1, 8):
        raise InvalidPlan("Choose a weekday.")
    if operation in ("edit", "remove"):
        value = change["original_seconds"]
        if type(value) is not int or not 0 <= value < 86400:
            raise InvalidPlan("Choose an existing meal.")
    if operation in ("add", "edit"):
        if not isinstance(change["time"], str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", change["time"]):
            raise InvalidPlan("Use a 24-hour time, HH:MM.")
        if type(change["portions"]) is not int or change["portions"] not in range(1, 6):
            raise InvalidPlan("Choose 1 to 5 portions.")
        if not isinstance(change["name"], str) or not 1 <= len(change["name"].strip()) <= 32:
            raise InvalidPlan("Give the meal a name of 1 to 32 characters.")
    if operation == "pause" and type(change["paused"]) is not bool:
        raise InvalidPlan("Paused must be a boolean.")
    return change


def apply_change(days, change):
    validate_change(change)
    if not editable_plan(days):
        raise InvalidPlan("This cloud plan cannot be edited safely here. Use the PetKit app.")
    updated = copy.deepcopy(days)
    day = next(day for day in updated if day["repeats"] == change["day"])
    operation = change["operation"]
    if operation == "pause":
        day["suspended"] = int(change["paused"])
        return updated
    original = None
    if operation in ("edit", "remove"):
        original = next((item for item in day["items"] if item["time"] == change["original_seconds"]), None)
        if original is None:
            raise InvalidPlan("That meal no longer exists. Reload the schedule.")
        day["items"].remove(original)
    if operation != "remove":
        parsed = time.fromisoformat(change["time"])
        seconds = parsed.hour * 3600 + parsed.minute * 60
        if any(item["time"] == seconds for item in day["items"]):
            raise InvalidPlan("A meal already exists at that time.")
        if len(day["items"]) >= 10:
            raise InvalidPlan("At most 10 meals per day are supported here.")
        item = copy.deepcopy(original) if original else {"petAmount": []}
        item.update(time=seconds, id=seconds, amount=change["portions"] * 10,
                    name=change["name"].strip())
        day["items"].append(item)
        day["items"].sort(key=lambda item: item["time"])
    if "count" in day:
        day["count"] = len(day["items"])
    if "totalAmount" in day:
        day["totalAmount"] = sum(item["amount"] for item in day["items"])
    return updated


def history_rows(feeder):
    records = feeder.device_records
    model = feeder.device_nfo.device_type
    if records is None:
        return []
    rows = []
    for block in records.feed or []:
        for item in block.items or []:
            state = item.state
            outcome = UNCONFIRMED
            if item.status == 1:
                outcome = "Cancelled"
            elif state is not None:
                if state.err_code == 0 and state.result == 0:
                    outcome = DISPENSED
                elif state.err_code == 10 and state.result == 8:
                    outcome = "Skipped"
                elif state.err_code is not None or state.result is not None:
                    outcome = "Failed"
            seconds = item.time
            rows.append({
                "date": str(block.day or ""),
                "time": clock_time(seconds) if type(seconds) is int and 0 <= seconds < 86400 else "Unknown time",
                "name": str(item.name or "Feeding")[:80],
                "amount": amount_label(item.amount, model),
                "portions": portions(item.amount, model),
                "cups": cups_label(portions(item.amount, model), model),
                "outcome": outcome,
                "source": {1: "Schedule", 3: "Remote", 4: "Feeder button"}.get(item.src, "PetKit"),
                # What ties a record to the hub command that asked for it (connector/write.py).
                "record_id": str(item.id)[:64] if item.id not in (None, "") else None,
                "completed_at": item.completed_at if type(item.completed_at) is int and item.completed_at > 0
                else None,
            })
    return sorted(rows, key=lambda row: (row["date"], row["time"]), reverse=True)[:100]


def fed_at(row, zone):
    """A history row's feeder wall-clock time as a Unix time, or None when it has no usable time."""
    try:
        day = datetime.strptime(row.get("date") or "", "%Y%m%d").date()
        clock = time.fromisoformat(row.get("time") or "")
    except (TypeError, ValueError):
        return None
    return datetime.combine(day, clock, tzinfo=zone).timestamp()


def last_fed(device):
    """``(unix_time, portions)`` of the newest dispensed feed in a status snapshot; ``(None, None)``."""
    zone = zone_from(device.get("zone"))
    for row in device.get("history") or []:  # newest first
        if row.get("outcome") == DISPENSED:
            at = fed_at(row, zone)
            if at is not None:
                return at, row.get("portions")
    return None, None


def upcoming(history, zone, now):
    """``history`` with unresolved rows worded by time: a planned meal is never "Unconfirmed".

    A row with no result yet is :data:`UPCOMING` before its time. A planned (``Schedule``) meal is then
    :data:`DUE` for :data:`DUE_MINUTES` after its time and :data:`NOT_RECORDED` after that (or on a past
    day). Other sources keep "Unconfirmed" once their time passes. Applied when read, and reversible:
    a snapshot or stored row keeps the word it was described with, so every word is worked out again.
    """
    def mark(row):
        if row.get("outcome") not in UNRESOLVED:
            return row
        at = fed_at(row, zone)
        if at is not None and at > now.timestamp():
            return {**row, "outcome": UPCOMING}
        if row.get("source") != "Schedule":
            return {**row, "outcome": UNCONFIRMED}
        due = at is not None and now.timestamp() - at <= DUE_MINUTES * 60
        return {**row, "outcome": DUE if due else NOT_RECORDED}

    return [mark(row) for row in history]


def meals_today(rows, history, now):
    """Scheduled meals today and how many the cloud reports dispensed; None with none planned."""
    weekday = (now.weekday() + 1) % 7 + 1
    planned = sum(1 for row in rows if row["day"] == weekday and not row["paused"])
    if not planned:
        return None
    today = now.strftime("%Y%m%d")
    done = sum(1 for row in history if row["date"] == today and row["source"] == "Schedule"
               and row["outcome"] in (DISPENSED, "Dispensed (cloud report)"))
    return {"done": min(done, planned), "planned": planned}


def describe(feeder, raw_plan):
    model = feeder.device_nfo.device_type
    zone, zone_name, zone_known = feeder_zone(feeder)
    days = raw_plan.get("feedDailyList") if isinstance(raw_plan, dict) else None
    rows = schedule_rows(days, model)
    state = feeder.state
    online = {0: False, 1: True, 2: True}.get(state.pim) if state else None
    feeding = {0: False, 1: True}.get(state.feeding) if state else None
    food_low = None
    if model == "d4" and state and state.food is not None:
        food_low = {0: True, 1: False, 2: False}.get(state.food)
    supported = model in SUPPORTED_MODELS
    safe = bool(state and state.block in (None, 0) and state.error_code in (None, "", "0")
                and not state.error_msg)
    # A low or unknown food level is a warning on the page, never a block.
    can_feed = supported and online is True and feeding is False and safe
    history = history_rows(feeder)
    return live({
        "id": str(feeder.id), "name": feeder.name or "PetKit feeder",
        "sn": str(getattr(feeder, "sn", "") or "")[:64], "firmware": str(getattr(feeder, "firmware", "") or "")[:32],
        "model": feeder.device_nfo.modele_name or MODEL_NAMES.get(model) or model.upper(), "model_code": model,
        "online": online, "feeding": feeding, "food_low": food_low,
        "desiccant_days": state.desiccant_left_days if state else None,
        "supported": supported, "can_feed": can_feed,
        "control_note": (
            "Controls are verified for Fresh Element Solo (D4) only." if not supported else
            "Feeder must be online, idle and free of faults."
        ),
        "portion_cups": cups_label(1, model),
        "timezone": zone_name, "timezone_known": zone_known, "zone": zone_info(zone),
        "schedule": rows, "plan_revision": revision(days),
        "plan_editable": supported and zone_known and editable_plan(days),
        "plan_days": [{"day": day["repeats"], "paused": bool(day["suspended"])}
                      for day in days] if editable_plan(days) else [],
        "history": history,
    })
