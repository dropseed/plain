"""Registering, signing in and confirming with a passkey.

Each one is two requests. The first creates options for the browser, including a
random challenge. The browser asks the person to unlock their passkey, and the second
request verifies its answer to the challenge.
"""

import logging
import secrets
from typing import TYPE_CHECKING, Any

import psycopg
from app.users.models import User
from plain.auth import login
from plain.exceptions import ValidationError
from plain.postgres import transaction
from plain.utils import timezone

from .challenges import Purpose, save_challenge, take_challenge
from .emails import send_passkey_added_email
from .exceptions import PasskeyError
from .models import Passkey
from .recovery import delete_recovery_links, get_recovery_user, use_recovery_link
from .sessions import record_passkey_use
from .webauthn import (
    NOT_VERIFIED_MESSAGE,
    VerifiedAuthentication,
    create_authentication_options,
    create_registration_options,
    get_credential_id,
    verify_authentication,
    verify_registration,
)

if TYPE_CHECKING:
    from plain.http import Request

logger = logging.getLogger(__name__)

_LINK_EXPIRED_MESSAGE = "This link doesn't work anymore. Ask for a new one."


def begin_registration(request: Request, *, user: User) -> dict:
    return _begin_new_passkey(request, user=user, purpose="register")


def _begin_new_passkey(request: Request, *, user: User, purpose: Purpose) -> dict:
    passkeys = _get_passkeys(user)
    user_handle = passkeys[0].user_handle if passkeys else secrets.token_urlsafe(32)
    options, state = create_registration_options(
        request,
        user_handle=user_handle,
        user_name=user.email,
        existing_passkeys=passkeys,
    )
    save_challenge(
        request,
        purpose=purpose,
        user=user,
        state={"webauthn": state, "user_handle": user_handle},
    )
    return options


def complete_registration(
    request: Request, *, user: User, credential: Any, name: str = ""
) -> Passkey:
    passkey = _verify_new_passkey(
        request, user=user, purpose="register", credential=credential, name=name
    )
    with transaction.atomic():
        delete_recovery_links(user)
        _save_new_passkey(passkey)
        record_passkey_use(request, passkey)
    _notify_passkey_added(passkey)
    return passkey


def begin_recovery(request: Request, *, token: str) -> dict:
    return _begin_new_passkey(
        request, user=_require_recovery_user(token), purpose="recover"
    )


def complete_recovery(
    request: Request, *, token: str, credential: Any, name: str = ""
) -> Passkey:
    """Register a passkey using a recovery link, and sign in with it."""
    user = _require_recovery_user(token)
    passkey = _verify_new_passkey(
        request, user=user, purpose="recover", credential=credential, name=name
    )
    with transaction.atomic():
        # Deleting the link is what makes it work only once
        if not use_recovery_link(token, user=user):
            raise PasskeyError(_LINK_EXPIRED_MESSAGE)
        _save_new_passkey(passkey)
        login(request, user)
        record_passkey_use(request, passkey)
    _notify_passkey_added(passkey)
    return passkey


def _require_recovery_user(token: str) -> User:
    user = get_recovery_user(token)
    if not user:
        raise PasskeyError(_LINK_EXPIRED_MESSAGE)
    return user


def _verify_new_passkey(
    request: Request, *, user: User, purpose: Purpose, credential: Any, name: str
) -> Passkey:
    """Verify the browser's answer and return the new passkey, which isn't saved yet."""
    state = take_challenge(request, purpose=purpose, user=user)
    verified = verify_registration(
        request, state=state["webauthn"], credential=credential
    )
    return Passkey(
        user=user,
        name=name,
        credential_id=verified.credential_id,
        user_handle=state["user_handle"],
        public_key=verified.public_key,
        sign_count=verified.sign_count,
        transports=verified.transports,
        is_backup_eligible=verified.is_backup_eligible,
        is_backed_up=verified.is_backed_up,
        last_used_at=timezone.now(),
    )


def _save_new_passkey(passkey: Passkey) -> None:
    try:
        with transaction.atomic():
            passkey.create()
    except (psycopg.IntegrityError, ValidationError) as e:
        logger.warning("Passkey registration refused", extra={"reason": str(e)})
        raise PasskeyError("That passkey couldn't be added.") from e


def _notify_passkey_added(passkey: Passkey) -> None:
    # The passkey is already saved, so a mail problem shouldn't look like a failure
    try:
        send_passkey_added_email(passkey=passkey)
    except Exception:
        logger.exception("Passkey added email failed", extra={"passkey_id": passkey.id})


def begin_login(request: Request) -> dict:
    options, state = create_authentication_options(request, allowed_passkeys=None)
    save_challenge(request, purpose="login", user=None, state=state)
    return options


def complete_login(request: Request, *, credential: Any) -> Passkey:
    state = take_challenge(request, purpose="login", user=None)
    with transaction.atomic():
        passkey = _use_passkey(request, state=state, credential=credential, user=None)
        login(request, passkey.user)
        record_passkey_use(request, passkey)
    return passkey


def begin_confirm(request: Request, *, user: User) -> dict:
    passkeys = _get_passkeys(user)
    if not passkeys:
        raise PasskeyError("You don't have a passkey yet.")
    options, state = create_authentication_options(request, allowed_passkeys=passkeys)
    save_challenge(request, purpose="confirm", user=user, state=state)
    return options


def complete_confirm(request: Request, *, user: User, credential: Any) -> Passkey:
    state = take_challenge(request, purpose="confirm", user=user)
    with transaction.atomic():
        passkey = _use_passkey(request, state=state, credential=credential, user=user)
        record_passkey_use(request, passkey)
    return passkey


def _get_passkeys(user: User) -> list[Passkey]:
    return list(Passkey.query.where(Passkey.user.id.equals(user.id)))


def _use_passkey(
    request: Request, *, state: dict[str, Any], credential: Any, user: User | None
) -> Passkey:
    """Verify the browser's answer and update the passkey it used.

    `user` is who it has to belong to, or None at login, where the passkey
    identifies the user. Call this in a transaction, which keeps the passkey locked.
    """
    credential_id = get_credential_id(credential)

    # Locked so that two uses at once are checked against each other's sign count,
    # and so that deleting the passkey waits until its session is recorded
    passkey = Passkey.query.for_update().get_or_none(
        Passkey.credential_id.equals(credential_id)
    )
    if not passkey:
        raise PasskeyError("That passkey isn't registered here.")

    verified = verify_authentication(
        request, state=state, credential=credential, passkey=passkey
    )

    if reason := _get_refusal(passkey, verified=verified, user=user):
        logger.warning(
            "Passkey refused", extra={"reason": reason, "passkey_id": passkey.id}
        )
        raise PasskeyError(NOT_VERIFIED_MESSAGE)

    passkey.sign_count = verified.sign_count
    passkey.is_backed_up = verified.is_backed_up
    passkey.last_used_at = timezone.now()
    passkey.update(fields=["sign_count", "is_backed_up", "last_used_at"])
    return passkey


def _get_refusal(
    passkey: Passkey, *, verified: VerifiedAuthentication, user: User | None
) -> str:
    """The checks the WebAuthn spec leaves to us because they need the stored passkey."""
    if user and passkey.user.id != user.id:
        return "The passkey belongs to another user"

    # The browser always says who the passkey is for when we didn't ask for a user
    if user is None and verified.user_handle is None:
        return "Missing user handle"
    if verified.user_handle is not None and verified.user_handle != passkey.user_handle:
        return "Wrong user handle"

    if verified.is_backup_eligible != passkey.is_backup_eligible:
        return "Backup eligibility changed"

    # Synced passkeys always report 0. For the others, a count that doesn't go up
    # can mean that the passkey was copied.
    has_sign_count = verified.sign_count > 0 or passkey.sign_count > 0
    if has_sign_count and verified.sign_count <= passkey.sign_count:
        return "Sign count didn't increase"

    return ""
