from importlib.metadata import version

from .exceptions import PasskeyConfirmRequired, PasskeyError
from .sessions import is_passkey_confirmed

__version__ = version("plain.passkeys")

__all__ = [
    "PasskeyConfirmRequired",
    "PasskeyError",
    "is_passkey_confirmed",
]
