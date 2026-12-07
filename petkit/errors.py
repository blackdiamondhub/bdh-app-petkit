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


WRITES_MOVED = "Feeding moved to the hub. Update PetKit."


class WritesMoved(Unavailable):
    """0.2.1 is the rollback floor for 0.3.0: it never writes to PETKIT, whatever its data says.

    Feeding and schedule changes go through the hub from 0.3.0 on. A rollback from 0.3.0
    lands here, so this version refuses every vendor write unconditionally (no flag, no
    marker, nothing read from the database) and keeps showing readings.
    """

    def __init__(self, message=WRITES_MOVED):
        super().__init__(message, reason="Update PetKit")
