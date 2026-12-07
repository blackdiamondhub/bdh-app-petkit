from bdh_sdk import ALL_MODES
from bdh_sdk.tools import Tool, ToolError, ToolResult, validate_args

from . import domain, service, worker
from .errors import WRITES_MOVED

# 0.2.1: feeding moved to the hub. The feed tool only says it isn't available: it never prepares,
# shows or sends anything, and its reply never mentions the hub (guests hear it too).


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
        Tool("prepare_feed", "Feed the pet",
             "Feeding isn't available in this version. Reply exactly with the answer; never offer "
             "another way to feed or say the pet was fed.",
             params={"properties": {"portions": {"type": "integer", "minimum": 1, "maximum": 5}},
                     "required": []},
             modes=ALL_MODES, readonly=True),
    ]


def run_tool(tool_id, args, mode=None):
    tool = next((tool for tool in tools(mode) if tool.id == tool_id), None)
    if tool is None or mode not in tool.modes:
        raise ToolError("This tool is not available in your current mode.")
    args = validate_args(tool.params, args)
    if tool_id == "prepare_feed":
        return ToolResult(answer=WRITES_MOVED)
    try:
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
