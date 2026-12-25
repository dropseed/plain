from plain.http import HTTPException

__all__ = ["PasskeyConfirmRequired", "PasskeyError"]


class PasskeyError(Exception):
    """A passkey was refused. The message is safe to show to the person."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


class PasskeyConfirmRequired(HTTPException):
    """Raised when a view needs a recent passkey confirmation.

    `PasskeyConfirmedView` turns this into a redirect to the confirm page.
    Anything else handles it as a 403.
    """

    status_code = 403
