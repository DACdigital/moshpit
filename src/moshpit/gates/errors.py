"""Errors of the gates package. The API turns them into the standard error envelope."""


class GateError(Exception):
    merged = False  # GitHub had merged when a local rule refused

    def __init__(self, status: int, code: str, message: str, files: list[str] | None = None):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.files = files or []  # sent as the error details


class StepFailed(Exception):
    """A step after a decision was recorded failed and was cleaned up. `message` is short and has no path: it goes
    into the reply as it is. The gate itself stays decided."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message
