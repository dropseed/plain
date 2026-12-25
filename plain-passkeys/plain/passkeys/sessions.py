"""Which passkeys were used in a session, and when."""

from datetime import timedelta
from typing import TYPE_CHECKING

from plain.auth.requests import get_request_user
from plain.sessions.requests import get_request_session
from plain.utils import timezone

from .exceptions import PasskeyError

# Models are imported inside the functions because `plain.passkeys` imports this
# module before models load.
if TYPE_CHECKING:
    from plain.http import Request
    from plain.sessions.models import Session

    from .models import Passkey


def save_session(request: Request) -> Session:
    """Save the request's session and return its row, so that others can refer to it."""
    session = get_request_session(request)
    if not session.save():
        raise PasskeyError("You were signed out. Please try again.")
    return session.model_instance


def record_passkey_use(request: Request, passkey: Passkey) -> None:
    """Record that the passkey was just used in this session.

    Deleting the passkey will end the session, and until then the person counts as
    confirmed. Call this in the transaction that locked or created the passkey.
    """
    from .models import PasskeySession

    PasskeySession.query.upsert(
        session=save_session(request),
        passkey=passkey,
        defaults={"last_used_at": timezone.now()},
        unique_fields=[PasskeySession.session, PasskeySession.passkey],
    )


def is_passkey_confirmed(request: Request, *, max_age: int) -> bool:
    """Whether the current user used a passkey in this session in the last `max_age` seconds."""
    from .models import PasskeySession

    user = get_request_user(request)
    session = get_request_session(request).model_instance
    if not user or not session:
        return False

    # The session can outlive a change of user: an admin who confirmed as
    # themselves and then impersonates someone hasn't confirmed as that person.
    return PasskeySession.query.where(
        PasskeySession.session.id.equals(session.id),
        PasskeySession.passkey.user.id.equals(user.id),
        PasskeySession.last_used_at.gte(timezone.now() - timedelta(seconds=max_age)),
    ).exists()
