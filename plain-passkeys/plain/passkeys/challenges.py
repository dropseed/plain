"""The challenge that a session is waiting for the browser to answer."""

from datetime import timedelta
from typing import TYPE_CHECKING, Any, Literal

from plain.postgres import transaction
from plain.sessions.requests import get_request_session
from plain.utils import timezone

from .exceptions import PasskeyError
from .models import PasskeyChallenge
from .sessions import save_session

if TYPE_CHECKING:
    from app.users.models import User
    from plain.http import Request

# How long someone has to answer the browser's prompt, in seconds.
CHALLENGE_MAX_AGE = 5 * 60

type Purpose = Literal["register", "recover", "login", "confirm"]


def save_challenge(
    request: Request, *, purpose: Purpose, user: User | None, state: dict[str, Any]
) -> None:
    """Keep a challenge until the browser answers it, replacing any earlier one."""
    # The session row stays locked until the challenge that refers to it is saved
    with transaction.atomic():
        PasskeyChallenge.query.upsert(
            session=save_session(request),
            defaults={
                "purpose": purpose,
                "user": user,
                "state": state,
                "expires_at": timezone.now() + timedelta(seconds=CHALLENGE_MAX_AGE),
            },
            unique_fields=[PasskeyChallenge.session],
        )


def take_challenge(
    request: Request, *, purpose: Purpose, user: User | None
) -> dict[str, Any]:
    """Delete the session's challenge and return its state.

    It is deleted whether or not the answer turns out to be valid, so each challenge
    gets one attempt. A challenge only counts for the purpose and the user it was
    created for.
    """
    session = get_request_session(request).model_instance
    challenge = None
    if session:
        # Durable, so that it's an error to call this in a transaction. Rolling that
        # back after a refused answer would restore the challenge.
        with transaction.atomic(durable=True):
            deleted = (
                PasskeyChallenge.query.where(
                    PasskeyChallenge.session.id.equals(session.id)
                )
                .returning()
                .delete()
            )
        challenge = deleted[0] if deleted else None

    if (
        not challenge
        or challenge.purpose != purpose
        or challenge.user != user
        or challenge.expires_at < timezone.now()
    ):
        raise PasskeyError("That took too long. Please try again.")
    return challenge.state
