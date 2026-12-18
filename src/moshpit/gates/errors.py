"""Errors of the gates package. The API turns them into the standard error envelope."""


class GateError(Exception):
    def __init__(self, status: int, code: str, message: str, files: list[str] | None = None):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.files = files or []  # sent as the error details
