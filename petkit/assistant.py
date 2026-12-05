from bdh_sdk import ADMIN_ONLY, ALL_MODES
from bdh_sdk.tools import Tool, ToolError, ToolResult, validate_args

from . import domain, service, worker

NUMBERS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five"}


def tools(mode=None):
    return [
        Tool("feeder_status", "Feeder status",
             "Read PETKIT feeder connectivity, food-low warning and freshness. "
             "Dispensing is not proof that a pet has eaten.", modes=ALL_MODES, readonly=True),
        Tool("next_meal", "Next scheduled meal",
             "Read the next meal from the PETKIT device schedule, in the feeder's timezone.",
             modes=ALL_MODES, readonly=True),
        Tool("feeding_history", "Feeding history",
             "Read recent cloud feeding records and unconfirmed hub requests. Never infer eating.",
             modes=ALL_MODES, readonly=True),
        Tool("prepare_feed", "Prepare feeding confirmation",
             "Prepare 1 to 5 portions for the Fresh Element Solo. Does NOT dispense: it shows a Feed "
             "button the user holds for three seconds. Omit portions if no amount is said (uses the last). "
             "Never say the pet was fed or retry an uncertain request.",
             params={"properties": {"portions": {"type": "integer", "minimum": 1, "maximum": 5}},
                     "required": []},
             modes=ALL_MODES if service.can_control("guest") else ADMIN_ONLY),
    ]


def run_tool(tool_id, args, mode=None):
    tool = next((tool for tool in tools(mode) if tool.id == tool_id), None)
    if tool is None or mode not in tool.modes:
        raise ToolError("This tool is not available in your current mode.")
    args = validate_args(tool.params, args)
    try:
        if tool_id == "prepare_feed":
            count = args.get("portions") or service.feed_state()["last_portions"]
            draft = service.prepare_feed(count, mode)
            amount = f'{NUMBERS.get(count, count)} portion{"s" if count != 1 else ""}'
            food = (service.snapshot()["device"] or {}).get("food_low")
            warning = {True: "The feeder says its food is low. ",
                       None: "The feeder isn't reporting its food level. "}.get(food, "")
            return ToolResult(
                answer=f"Nothing is sent yet. Say: I've put {amount} on the screen. "
                       "Hold the Feed button for three seconds to send it. "
                       f"{warning}"
                       "If no screen can show it, no feeding will happen.",
                show=f"/confirm/{draft.pk}/",
            )
        worker.refresh(10)
        current = service.snapshot()
        device = current["device"]
        if current["error"] or current["stale"] or device is None:
            return current["error"] or "PETKIT status is unavailable."
        if tool_id == "next_meal":
            meal = device["next_meal"]
            if not meal:
                return "No upcoming meal is listed in the PETKIT schedule."
            at = domain.clock_text(meal["seconds"], domain.twelve_hour())
            return (f'Next meal: {meal["date"]} at {at}, {meal["amount"]}, '
                    f'{device["timezone"]}. This is a schedule, not a dispensing confirmation.')
        if tool_id == "feeding_history":
            return {"records": device["history"][:5], "hub_requests": service.recent_actions()[:3],
                    "note": "Accepted and unconfirmed requests do not prove dispensing or eating."}
        online = {True: "online", False: "offline", None: "connectivity unknown"}[device["online"]]
        food = {True: "Food is low.", False: "Food-low sensor is clear.", None: "Food level is unknown."}[device["food_low"]]
        return f'{device["name"]} ({device["model"]}) is {online}. {food} This does not indicate whether food was eaten.'
    except service.AppError as exc:
        raise ToolError(str(exc)) from None
