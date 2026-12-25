"""Links that let someone register a passkey without already having one."""

from datetime import timedelta
from typing import TYPE_CHECKING
from urllib.parse import urlencode, urlsplit

from app.users.models import User
from plain.http import BadRequestError400
from plain.runtime import settings
from plain.signing import BadSignature, Signer
from plain.urls import reverse
from plain.utils import timezone

from .models import PasskeyRecoveryLink

if TYPE_CHECKING:
    from plain.http import Request

__all__ = ["get_recovery_url"]

_SALT = "plain.passkeys.recovery"


def check_recovery_host(request: Request) -> None:
    """Refuse a request whose host isn't on the passkeys' domain.

    The link is built from the Host header. Without this check, and without
    ALLOWED_HOSTS, someone could send a request that emails a valid link pointing
    to their own site.
    """
    hostname = urlsplit(f"//{request.host}").hostname or ""
    if hostname != settings.PASSKEYS_RP_ID and not hostname.endswith(
        f".{settings.PASSKEYS_RP_ID}"
    ):
        raise BadRequestError400("The host doesn't match PASSKEYS_RP_ID.")


def get_recovery_url(
    request: Request, user: User, url_name: str, *, expires_in: int
) -> str:
    """Create a link to your PasskeyRecoveryView that works for `expires_in` seconds.

    It stops working once it's used, or when the user's email or passkeys change.
    Anyone who has it can add a passkey to the account, so only give it to the
    account's owner.
    """
    check_recovery_host(request)
    link = PasskeyRecoveryLink.query.create(
        user=user,
        email=user.email,
        expires_at=timezone.now() + timedelta(seconds=expires_in),
    )
    token = Signer(salt=_SALT).sign(str(link.id))
    return request.build_absolute_uri(
        f"{reverse(url_name)}?{urlencode({'token': token})}"
    )


def get_recovery_user(token: str) -> User | None:
    """The user a token is for, or None if its link doesn't work anymore."""
    return _get_link_user(PasskeyRecoveryLink.query.get_or_none(_get_link_id(token)))


def use_recovery_link(token: str, *, user: User) -> bool:
    """Delete the user's links, and return whether the token's was one that still works."""
    link_id = _get_link_id(token)
    # All of them in one statement. Deleting only this one first could deadlock with
    # a request that is using another of the user's links.
    links = {link.id: link for link in delete_recovery_links(user)}
    return _get_link_user(links.get(link_id)) == user


def delete_recovery_links(user: User) -> list[PasskeyRecoveryLink]:
    return (
        PasskeyRecoveryLink.query.where(PasskeyRecoveryLink.user.id.equals(user.id))
        .returning()
        .delete()
    )


def _get_link_id(token: str) -> int:
    try:
        return int(Signer(salt=_SALT).unsign(token))
    except BadSignature:
        return 0  # No link has this ID


def _get_link_user(link: PasskeyRecoveryLink | None) -> User | None:
    if not link or link.expires_at < timezone.now():
        return None
    return link.user if link.user.email == link.email else None
