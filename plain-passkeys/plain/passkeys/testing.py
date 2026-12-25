"""A passkey made of software, for testing without a browser."""

import hashlib
import secrets
from dataclasses import dataclass
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fido2.cose import ES256
from fido2.utils import websafe_decode, websafe_encode
from fido2.webauthn import (
    Aaguid,
    AttestationObject,
    AttestedCredentialData,
    AuthenticatorData,
    CollectedClientData,
)

__all__ = ["SoftwarePasskey"]


@dataclass
class SoftwarePasskey:
    """Answers the options a passkey view returns, the way a browser would.

        passkey = SoftwarePasskey()
        options = client.post("/register", form_data={"passkey_step": "begin"}).json_data
        client.post("/register", form_data={"credential": json.dumps(passkey.register(options))})

    Change an attribute to answer differently, like `is_user_verified = False`.
    """

    origin: str = "https://testserver"
    is_user_verified: bool = True
    is_backup_eligible: bool = True
    is_backed_up: bool = True
    is_cross_origin: bool = False
    sign_count: int = 0

    def __post_init__(self) -> None:
        self.private_key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = secrets.token_bytes(32)
        self.user_handle: bytes | None = None

    def register(self, options: dict[str, Any]) -> dict[str, Any]:
        """The credential for registration options."""
        self.user_handle = websafe_decode(options["user"]["id"])
        credential_data = AttestedCredentialData.create(
            Aaguid.NONE,
            self.credential_id,
            ES256.from_cryptography_key(self.private_key.public_key()),
        )
        auth_data = self._create_auth_data(options["rp"]["id"], credential_data)
        return self._create_credential(
            {
                "clientDataJSON": self._create_client_data("webauthn.create", options),
                "attestationObject": AttestationObject.create("none", auth_data, {}),
            },
            transports=["internal", "hybrid"],
        )

    def authenticate(self, options: dict[str, Any]) -> dict[str, Any]:
        """The credential for login or confirm options."""
        auth_data = self._create_auth_data(options["rpId"])
        client_data = self._create_client_data("webauthn.get", options)
        signature = self.private_key.sign(
            auth_data + hashlib.sha256(client_data).digest(),
            ec.ECDSA(hashes.SHA256()),
        )
        response = {
            "clientDataJSON": client_data,
            "authenticatorData": auth_data,
            "signature": signature,
        }
        if self.user_handle is not None:
            response["userHandle"] = self.user_handle
        return self._create_credential(response)

    def _create_client_data(
        self, type: str, options: dict[str, Any]
    ) -> CollectedClientData:
        return CollectedClientData.create(
            type, options["challenge"], self.origin, cross_origin=self.is_cross_origin
        )

    def _create_auth_data(
        self, rp_id: str, credential_data: bytes = b""
    ) -> AuthenticatorData:
        flag = AuthenticatorData.FLAG
        flags = flag.UP
        if self.is_user_verified:
            flags |= flag.UV
        if self.is_backup_eligible:
            flags |= flag.BE
        if self.is_backed_up:
            flags |= flag.BS
        if credential_data:
            flags |= flag.AT
        return AuthenticatorData.create(
            hashlib.sha256(rp_id.encode()).digest(),
            flags,
            self.sign_count,
            credential_data,
        )

    def _create_credential(
        self, response: dict[str, bytes], **extra: Any
    ) -> dict[str, Any]:
        credential_id = websafe_encode(self.credential_id)
        return {
            "id": credential_id,
            "rawId": credential_id,
            "type": "public-key",
            "clientExtensionResults": {},
            "response": {
                **{key: websafe_encode(value) for key, value in response.items()},
                **extra,
            },
        }
