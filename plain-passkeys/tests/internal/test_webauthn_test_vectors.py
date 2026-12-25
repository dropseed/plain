"""The example credentials published in the WebAuthn Level 3 specification.

https://www.w3.org/TR/webauthn-3/#sctn-test-vectors
"""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fido2.utils import websafe_encode
from plain.passkeys.exceptions import PasskeyError
from plain.passkeys.webauthn import (
    ALLOWED_ALGORITHMS,
    verify_authentication,
    verify_registration,
)
from plain.testing import build_request, cases, override_settings, raises

VECTORS = {
    vector["name"]: vector
    for vector in json.loads(
        (Path(__file__).parent / "webauthn_test_vectors.json").read_text()
    )
}

# We don't offer these algorithms or allow being embedded in another site's page
REFUSED = {
    "none-es256-crossOrigin",
    "none-es256-topOrigin",
    "packed-es384",
    "packed-es512",
    "packed-ed448",
}

# These examples were made without verifying the user. We always require it, so the
# signature checks have to be told not to.
ALLOW_UNVERIFIED = "discouraged"


def encode(value: str) -> str:
    return websafe_encode(bytes.fromhex(value))


def build_credential(vector: dict[str, Any], ceremony: str, **changes: str) -> dict:
    fields = {**vector[ceremony], **changes}
    fields.pop("challenge")
    return {
        "id": encode(vector["credential_id"]),
        "rawId": encode(vector["credential_id"]),
        "type": "public-key",
        "response": {name: encode(value) for name, value in fields.items()},
    }


def build_state(challenge: str) -> dict[str, Any]:
    return {
        "challenge": encode(challenge),
        "user_verification": ALLOW_UNVERIFIED,
        "allowed_algorithms": list(ALLOWED_ALGORITHMS),
    }


def register(vector: dict[str, Any], **changes: str):
    return verify_registration(
        build_request("GET", "https://example.org/"),
        state=build_state(
            changes.pop("challenge", vector["registration"]["challenge"])
        ),
        credential=build_credential(vector, "registration", **changes),
    )


def authenticate(vector: dict[str, Any], passkey: Any, **changes: str):
    return verify_authentication(
        build_request("GET", "https://example.org/"),
        state=build_state(
            changes.pop("challenge", vector["authentication"]["challenge"])
        ),
        credential=build_credential(vector, "authentication", **changes),
        passkey=passkey,
    )


def flip_last_bit(value: str) -> str:
    data = bytearray.fromhex(value)
    data[-1] ^= 1
    return data.hex()


@cases(*(name for name in VECTORS if name not in REFUSED))
def test_accepted(name):
    vector = VECTORS[name]
    with override_settings(PASSKEYS_RP_ID="example.org"):
        registration = register(vector)
        assert registration.credential_id == encode(vector["credential_id"])
        passkey = SimpleNamespace(
            credential_id=registration.credential_id,
            public_key=registration.public_key,
        )

        authenticate(vector, passkey)

        with raises(PasskeyError):
            authenticate(vector, passkey, challenge="00" * 32)
        with raises(PasskeyError):
            authenticate(
                vector,
                passkey,
                signature=flip_last_bit(vector["authentication"]["signature"]),
            )
        with raises(PasskeyError):
            register(vector, challenge="00" * 32)


@cases(*sorted(REFUSED))
def test_refused(name):
    with override_settings(PASSKEYS_RP_ID="example.org"), raises(PasskeyError):
        register(VECTORS[name])
