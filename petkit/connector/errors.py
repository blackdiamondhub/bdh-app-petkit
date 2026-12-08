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
