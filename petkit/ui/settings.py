"""Choices for PetKit's settings page."""

from ..connector import reads


def device_choices():
    """The default feeder: shows the sign-in state, then the feeders on the account."""
    # The hub's hook timeout is 5.5 s, including the wake. Right after the account is
    # saved this lets the list show whether sign-in worked.
    reads.refresh(3.5)
    current = reads.status()
    choices = [("", _label(current))]
    choices.extend((feeder["id"], f'{feeder["name"]} - {feeder["model"]}') for feeder in current["feeders"])
    try:
        selected = str(reads.config.setting("device_id", "") or "")
    except reads.AppError:
        selected = ""
    if selected and selected not in {value for value, _ in choices}:
        choices.append((selected, "Previously selected feeder (not currently discovered)"))
    return choices


def _label(current):
    account = current["account"]
    if account == "not_configured":
        return "Not signed in: enter the PetKit email and password, then Save"
    if account == "checking":
        return "Signing in to PetKit... reopen this page in a minute"
    if account == "signed_out":
        return f'Not signed in: {current["error"] or "PetKit sign-in failed."}'
    if not current["feeders"]:
        return "Signed in, but this account has no feeders"
    return "Signed in. Select a feeder"
