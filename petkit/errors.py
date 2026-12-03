class AppError(Exception):
    status = 400


class PermissionDenied(AppError):
    status = 403


class Conflict(AppError):
    status = 409


class Unavailable(AppError):
    status = 503
