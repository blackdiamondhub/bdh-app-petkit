from bdh_sdk import ALL_MODES, PluginSpec, Setting, Tile
from bdh_sdk.plugins import BOOL, CHOICE, SECRET, STR

spec = PluginSpec(
    id="petkit",
    app="petkit",
    urls="petkit.urls",
    tiles=(
        Tile("PETKIT", "petkit_index", "petkit/hub/icon.svg",
             section="lodge", modes=ALL_MODES, subtitle="Pet feeding"),
    ),
    status="petkit.homepage.status",
    tools="petkit.assistant.tools",
    run_tool="petkit.assistant.run_tool",
    settings=(
        Setting("email", "PETKIT email", type=STR, default="",
                help="Use a separate PETKIT account with family-shared access to your feeder."),
        Setting("password", "PETKIT password", type=SECRET,
                help="After saving, the Feeder list shows whether sign-in worked."),
        Setting("region", "Account country code", type=STR, default="US",
                help="Two-letter country code used by your PETKIT account, e.g. US or CA."),
        Setting("device_id", "Feeder", type=CHOICE, default="",
                choices_from="petkit.service.device_choices",
                help="Shows the PETKIT sign-in status, then the feeders on the account. "
                     "Save the account first; models are detected automatically."),
        Setting("guest_control", "Allow guest feeding", type=BOOL, default=False,
                help="UI and voice both require a screen confirmation. "
                     "Schedule changes always require admin access."),
    ),
    api_version=2,
    permissions=(),
    network="outbound",
    # Sleeps when idle; opening it, its tile (hourly) or a voice question wakes it.
    lifecycle="on_demand",
    wake_every=3600,
    memory_mb=128,
)
