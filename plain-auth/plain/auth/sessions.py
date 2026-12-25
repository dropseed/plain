import hmac
from collections.abc import Generator
from typing import TYPE_CHECKING

from plain.runtime import settings
from plain.sessions import get_request_session
from plain.utils.crypto import salted_hmac
from plain.utils.encoding import force_bytes

from .requests import get_request_user, set_request_user

if TYPE_CHECKING:
    from app.users.models import User
    from plain.http import Request
    from plain.sessions import SessionStore

_USER_ID_SESSION_KEY = "_auth_user_id"
_USER_HASH_SESSION_KEY = "_auth_user_hash"


def get_session_auth_hash(user: User) -> str:
    """
    Return an HMAC of the password field.
    """
    return _get_session_auth_hash(user)


def update_session_auth_hash(request: Request, user: User) -> None:
    """
    Updating a user's password (for example) logs out all sessions for the user.

    Take the current request and the updated user object from which the new
    session hash will be derived and update the session hash appropriately to
    prevent a password change from logging out the session from which the
    password was changed.
    """

    session = get_request_session(request)
    session.cycle_key()
    if get_request_user(request) == user:
        session[_USER_HASH_SESSION_KEY] = get_session_auth_hash(user)


def _get_session_auth_fallback_hash(user: User) -> Generator[str]:
    for fallback_secret in settings.SECRET_KEY_FALLBACKS:
        yield _get_session_auth_hash(user, secret=fallback_secret)


def _get_session_auth_hash(user: User, secret: str | None = None) -> str:
    key_salt = "plain.auth.get_session_auth_hash"
    return salted_hmac(
        key_salt,
        getattr(user, settings.AUTH_USER_SESSION_HASH_FIELD),
        secret=secret,
        algorithm="sha256",
    ).hexdigest()


def _is_another_login(
    session: SessionStore, *, user: User, session_auth_hash: str
) -> bool:
    """Whether the session is signed in as another user, or with an old password."""
    if _USER_ID_SESSION_KEY not in session:
        return False
    if int(session[_USER_ID_SESSION_KEY]) != user.id:
        return True
    return bool(session_auth_hash) and not hmac.compare_digest(
        force_bytes(session.get(_USER_HASH_SESSION_KEY, "")),
        force_bytes(session_auth_hash),
    )


def login(request: Request, user: User) -> None:
    """
    Persist a user id and a backend in the request. This way a user doesn't
    have to reauthenticate on every request. Note that data set during
    the anonymous session is retained when the user logs in.
    """
    session = get_request_session(request)

    if settings.AUTH_USER_SESSION_HASH_FIELD:
        session_auth_hash = get_session_auth_hash(user)
    else:
        session_auth_hash = ""

    if _is_another_login(session, user=user, session_auth_hash=session_auth_hash):
        # Start with an empty session instead of reusing another user's, or one
        # from before the password changed
        session.flush()
    elif not session.cycle_key():
        # The key changes at login to prevent session fixation attacks. If another
        # request ended the session in the meantime, start a new one.
        session.create()

    session[_USER_ID_SESSION_KEY] = user.id
    session[_USER_HASH_SESSION_KEY] = session_auth_hash
    set_request_user(request, user)


def logout(request: Request) -> None:
    """
    Remove the authenticated user's ID from the request and flush their session
    data.
    """
    # Dispatch the signal before the user is logged out so the receivers have a
    # chance to find out *who* logged out.
    session = get_request_session(request)
    session.flush()
    set_request_user(request, None)


def get_user(request: Request) -> User | None:
    """
    Return the user model instance associated with the given request session.
    If no user is retrieved, return None.
    """
    from app.users.models import User

    session = get_request_session(request)

    if _USER_ID_SESSION_KEY not in session:
        return None

    try:
        # The session is JSON, so parse the key at the boundary -- `get()`
        # takes the id's own type. A session written when the id was stored
        # as a string still resolves; one holding anything else is no user.
        user = User.query.get(int(session[_USER_ID_SESSION_KEY]))
    except User.DoesNotExist, TypeError, ValueError:
        return None

    # If the user models defines a specific field to also hash and compare
    # (like password), then we verify that the hash of that field is still
    # the same as when the session was created.
    #
    # If it has changed (i.e. password changed), then the session
    # is no longer valid and cleared out.
    if settings.AUTH_USER_SESSION_HASH_FIELD:
        session_hash = session.get(_USER_HASH_SESSION_KEY)
        if not session_hash:
            session_hash_verified = False
        else:
            session_auth_hash = get_session_auth_hash(user)
            session_hash_verified = hmac.compare_digest(
                force_bytes(session_hash), force_bytes(session_auth_hash)
            )
        if not session_hash_verified:
            # If the current secret does not verify the session, try
            # with the fallback secrets and stop when a matching one is
            # found.
            if session_hash and any(
                hmac.compare_digest(
                    force_bytes(session_hash), force_bytes(fallback_auth_hash)
                )
                for fallback_auth_hash in _get_session_auth_fallback_hash(user)
            ):
                # The key stays the same. A page can send several requests at
                # once, and they would each replace the others' key.
                session[_USER_HASH_SESSION_KEY] = session_auth_hash
            else:
                session.flush()
                user = None

    return user
