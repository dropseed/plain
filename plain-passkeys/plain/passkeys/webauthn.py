"""The only module that uses the fido2 library.

fido2 parses what the browser sends and verifies signatures. It doesn't know about
requests, sessions, users or the database. The functions here take and return plain
values so that the rest of the package doesn't depend on fido2's types.
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from fido2 import cbor
from fido2.cose import CoseKey
from fido2.rpid import verify_rp_id
from fido2.server import Fido2Server, reject_cross_origin
from fido2.utils import websafe_decode, websafe_encode
from fido2.webauthn import (
    Aaguid,
    AttestationConveyancePreference,
    AttestedCredentialData,
    AuthenticationResponse,
    AuthenticatorData,
    AuthenticatorTransport,
    PublicKeyCredentialDescriptor,
    PublicKeyCredentialRpEntity,
    PublicKeyCredentialType,
    PublicKeyCredentialUserEntity,
    RegistrationResponse,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)
from plain.runtime import settings

from .challenges import CHALLENGE_MAX_AGE
from .exceptions import PasskeyError

if TYPE_CHECKING:
    from plain.http import Request

    from .models import Passkey

logger = logging.getLogger(__name__)

# EdDSA, ES256 and RS256: the algorithms the WebAuthn spec recommends offering.
ALLOWED_ALGORITHMS = (-8, -7, -257)

KNOWN_TRANSPORTS = {transport.value for transport in AuthenticatorTransport}

# The WebAuthn spec's limit on the length of a credential ID, in bytes.
MAX_CREDENTIAL_ID_LENGTH = 1023

NOT_VERIFIED_MESSAGE = "Your passkey couldn't be verified. Please try again."


@dataclass(frozen=True)
class VerifiedRegistration:
    credential_id: str
    public_key: bytes
    sign_count: int
    transports: list[str]
    is_backup_eligible: bool
    is_backed_up: bool


@dataclass(frozen=True)
class VerifiedAuthentication:
    user_handle: str | None
    sign_count: int
    is_backup_eligible: bool
    is_backed_up: bool


def create_registration_options(
    request: Request,
    *,
    user_handle: str,
    user_name: str,
    existing_passkeys: Iterable[Passkey],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the options for the browser, and the state to verify its answer with."""
    options, state = _get_server(request).register_begin(
        PublicKeyCredentialUserEntity(
            id=websafe_decode(user_handle), name=user_name, display_name=user_name
        ),
        credentials=[_get_descriptor(passkey) for passkey in existing_passkeys],
        resident_key_requirement=ResidentKeyRequirement.REQUIRED,
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    return dict(options)["publicKey"], state


def verify_registration(
    request: Request, *, state: dict[str, Any], credential: Any
) -> VerifiedRegistration:
    # The credential is untrusted input that fido2 parses from JSON, base64 and CBOR.
    # Malformed input raises many exception types, and all of them mean "refused".
    try:
        response = RegistrationResponse.from_dict(credential)
        auth_data = _get_server(request).register_complete(state, response)
        credential_data = auth_data.credential_data
        if credential_data is None:
            raise ValueError("Missing credential data")
        if len(credential_data.credential_id) > MAX_CREDENTIAL_ID_LENGTH:
            raise ValueError("Credential ID is too long")
        _check_backup_flags(auth_data)
        transports = _get_transports(credential)
    except Exception as e:
        logger.warning("Passkey registration refused", extra={"reason": str(e)})
        raise PasskeyError(NOT_VERIFIED_MESSAGE) from e

    return VerifiedRegistration(
        credential_id=websafe_encode(credential_data.credential_id),
        public_key=cbor.encode(credential_data.public_key),
        sign_count=auth_data.counter,
        transports=transports,
        is_backup_eligible=auth_data.is_backup_eligible(),
        is_backed_up=auth_data.is_backed_up(),
    )


def create_authentication_options(
    request: Request, *, allowed_passkeys: Iterable[Passkey] | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the options for the browser, and the state to verify its answer with.

    With `allowed_passkeys` as None, the browser offers every passkey it has for the
    domain, which is how someone signs in without typing a username first.
    """
    options, state = _get_server(request).authenticate_begin(
        credentials=(
            None
            if allowed_passkeys is None
            else [_get_descriptor(passkey) for passkey in allowed_passkeys]
        ),
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    return dict(options)["publicKey"], state


def get_credential_id(credential: Any) -> str:
    """The ID of the passkey a browser says it used. Nothing is verified yet."""
    try:
        return websafe_encode(AuthenticationResponse.from_dict(credential).raw_id)
    except Exception as e:
        logger.warning("Passkey refused", extra={"reason": str(e)})
        raise PasskeyError(NOT_VERIFIED_MESSAGE) from e


def verify_authentication(
    request: Request, *, state: dict[str, Any], credential: Any, passkey: Passkey
) -> VerifiedAuthentication:
    try:
        response = AuthenticationResponse.from_dict(credential)
        _get_server(request).authenticate_complete(
            state, [_get_credential_data(passkey)], response
        )
        auth_data = response.response.authenticator_data
        _check_backup_flags(auth_data)
    except Exception as e:
        logger.warning("Passkey refused", extra={"reason": str(e)})
        raise PasskeyError(NOT_VERIFIED_MESSAGE) from e

    user_handle = response.response.user_handle
    return VerifiedAuthentication(
        user_handle=websafe_encode(user_handle) if user_handle else None,
        sign_count=auth_data.counter,
        is_backup_eligible=auth_data.is_backup_eligible(),
        is_backed_up=auth_data.is_backed_up(),
    )


def _get_server(request: Request) -> Fido2Server:
    def verify_origin(origin: str) -> bool:
        # verify_rp_id accepts any subdomain of the RP ID. Also require the exact
        # host this request came to, so that another subdomain can't be used to
        # sign in here.
        return (
            verify_rp_id(settings.PASSKEYS_RP_ID, origin)
            and urlsplit(origin).netloc.lower() == request.host.lower()
        )

    return Fido2Server(
        PublicKeyCredentialRpEntity(id=settings.PASSKEYS_RP_ID, name=settings.NAME),
        attestation=AttestationConveyancePreference.NONE,
        verify_origin=verify_origin,
        verify_top_origin=reject_cross_origin,
        allowed_algorithms=ALLOWED_ALGORITHMS,
        # In milliseconds. The browser has to give up before the challenge expires,
        # or the device could keep a passkey that was never saved here.
        timeout=(CHALLENGE_MAX_AGE - 10) * 1000,
    )


def _get_descriptor(passkey: Passkey) -> PublicKeyCredentialDescriptor:
    """What the browser needs to find a passkey, or to avoid creating it again."""
    return PublicKeyCredentialDescriptor(
        type=PublicKeyCredentialType.PUBLIC_KEY,
        id=websafe_decode(passkey.credential_id),
        # Browsers can report transports that fido2 doesn't know yet
        transports=[
            AuthenticatorTransport(transport)
            for transport in passkey.transports
            if transport in KNOWN_TRANSPORTS
        ],
    )


def _get_credential_data(passkey: Passkey) -> AttestedCredentialData:
    public_key: Any = cbor.decode(bytes(passkey.public_key))
    return AttestedCredentialData.create(
        Aaguid.NONE, websafe_decode(passkey.credential_id), CoseKey.parse(public_key)
    )


def _check_backup_flags(auth_data: AuthenticatorData) -> None:
    if auth_data.is_backed_up() and not auth_data.is_backup_eligible():
        raise ValueError("Backed up, but not eligible for backup")


def _get_transports(credential: dict[str, Any]) -> list[str]:
    """How the browser can reach the passkey ("internal", "usb", "hybrid"...)."""
    transports = credential["response"].get("transports") or []
    if not isinstance(transports, list) or len(transports) > 10:
        raise ValueError("Invalid transports")
    if not all(isinstance(t, str) and len(t) <= 32 for t in transports):
        raise ValueError("Invalid transports")
    return transports
