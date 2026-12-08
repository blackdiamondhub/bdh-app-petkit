from bdh_sdk import ALL_MODES, PluginSpec, Setting, Tile
from bdh_sdk.plugins import BOOL, CHOICE, SECRET, STR

from .connector.contract import PETKIT_FEEDER

spec = PluginSpec(
    id="petkit",
    app="petkit",
    urls="petkit.ui.urls",
    tiles=(
        Tile("PetKit", "petkit_index", "petkit/hub/icon.svg",
             section="lodge", modes=ALL_MODES, subtitle="Pet feeding"),
    ),
    status="petkit.ui.homepage.status",
    tools="petkit.ui.assistant.tools",
    run_tool="petkit.ui.assistant.run_tool",
    settings=(
        Setting("email", "PetKit email", type=STR, default="",
                help="Use a separate PetKit account with family-shared access to your feeder."),
        Setting("password", "PetKit password", type=SECRET,
                help="After saving, the Feeder list shows whether sign-in worked."),
        Setting("region", "Account country code", type=STR, default="US",
                help="Two-letter country code used by your PetKit account, e.g. US or CA."),
        Setting("device_id", "Default feeder", type=CHOICE, default="",
                choices_from="petkit.ui.settings.device_choices",
                help="The feeder the tile and voice talk about. Feeders are connected in "
                     "Settings, Connectors."),
        # Kept so the choice can carry over to the hub's own "Guests can feed" switch. This
        # beta doesn't use it: guests can't feed until that switch is on.
        Setting("guest_control", "Allow guest feeding (moving to the hub)", type=BOOL, default=False,
                help="Guest feeding is moving to the hub's \"Guests can feed\" switch. Until then "
                     "guests can't feed, whatever this says."),
    ),
    # The connector half: the hub sends commands to petkit.connector.write.execute.
    connector="petkit.connector.write",
    appliance_types=("pet_feeder/1", "petkit.feeder/1"),
    extensions=(PETKIT_FEEDER,),
    sources=("self",),
    api_version=2,
    permissions=("appliances.register", "appliances.report"),
    network="outbound",
    # The connector polls and executes, so it runs all the time.
    lifecycle="always",
    memory_mb=128,
)
