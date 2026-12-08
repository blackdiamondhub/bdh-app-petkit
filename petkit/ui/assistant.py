"""Voice tools: read-only. Feeding needs a hold on the hub's own sheet, which voice can't open yet."""

from bdh_sdk import ALL_MODES
from bdh_sdk.tools import Tool, ToolError, validate_args

from ..connector import reads
from .homepage import default_feeder


def tools(mode=None):
    return [
        Tool("feeder_status", "Feeder status",
             "Read PetKit feeder connectivity, food-low warning and freshness. "
             "Dispensing is not proof that a pet has eaten. Feeding can't be started by voice: "
             "say to use the Feed button on the PetKit page.", modes=ALL_MODES, readonly=True),
        Tool("next_meal", "Next scheduled meal",
             "Read the next meal from the PetKit device schedule, in the feeder's timezone.",
             modes=ALL_MODES, readonly=True),
        Tool("feeding_history", "Feeding history",
             "Read today's PetKit feeding records. Never infer eating.",
             modes=ALL_MODES, readonly=True),
    ]


def run_tool(tool_id, args, mode=None):
    tool = next((tool for tool in tools(mode) if tool.id == tool_id), None)
    if tool is None or mode not in tool.modes:
        raise ToolError("This tool is not available in your current mode.")
    validate_args(tool.params, args)
    try:
        reads.refresh(10)
        current = reads.status()
    except reads.AppError as exc:
        raise ToolError(str(exc)) from None
    device = default_feeder(current)
    if current["error"] or current["stale"] or device is None:
        return current["error"] or "PetKit status is unavailable."
    if tool_id == "next_meal":
        meal = device["next_meal"]
        if not meal:
            return "No upcoming meal is listed in the PetKit schedule."
        at = reads.domain.clock_text(meal["seconds"], reads.domain.twelve_hour())
        return (f'Next meal: {meal["date"]} at {at}, {meal["amount"]}, '
                f'{device["timezone"]}. This is a schedule, not a dispensing confirmation.')
    if tool_id == "feeding_history":
        return {"records": [{k: row[k] for k in ("date", "time", "name", "amount", "outcome", "source")}
                            for row in device["history"][:5]],
                "note": "Records show what the feeder dispensed, not what was eaten."}
    online = {True: "online", False: "offline", None: "connectivity unknown"}[device["online"]]
    food = {True: "Food is low.", False: "Food-low sensor is clear.", None: "Food level is unknown."}[device["food_low"]]
    return f'{device["name"]} ({device["model"]}) is {online}. {food} This does not indicate whether food was eaten.'
