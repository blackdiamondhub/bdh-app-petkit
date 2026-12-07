class AppError(Exception):
    status = 400

    def __init__(self, message="", reason=None):
        super().__init__(message)
        # One or two words for the hold button ("Feeder offline"); the message has the detail.
        self.reason = reason


class PermissionDenied(AppError):
    status = 403


class Conflict(AppError):
    status = 409


class Unavailable(AppError):
    status = 503


#: What the page shows an admin: where feeding went and what to do.
WRITES_MOVED_ADMIN = "Feeding moved to the hub. Update PetKit in Settings \u2192 Apps."
#: What a guest sees: no hub, no update. The feeder runs its own stored schedule (it lives on the
#: device and in the PETKIT cloud; this app never triggers meals), so scheduled meals still happen.
WRITES_MOVED_GUEST = "Feeding isn't available here right now. Scheduled meals still happen."
#: Everything else that may reach anyone (API errors, the voice reply): guest-safe and short.
WRITES_MOVED = "Feeding isn't available right now."
NOT_AVAILABLE = "Not available"


def writes_note(admin):
    """The notice for this viewer."""
    return WRITES_MOVED_ADMIN if admin else WRITES_MOVED_GUEST


class WritesMoved(Unavailable):
    """0.2.1 is the rollback floor for 0.3.0: it never writes to PETKIT, whatever its data says.

    Feeding and schedule changes go through the hub from 0.3.0 on. A rollback from 0.3.0
    lands here, so this version refuses every vendor write unconditionally (no flag, no
    marker, nothing read from the database) and keeps showing readings.
    """

    def __init__(self, message=WRITES_MOVED):
        super().__init__(message, reason=NOT_AVAILABLE)
