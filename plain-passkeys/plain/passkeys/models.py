from datetime import datetime
from typing import ClassVar

from app.users.models import User
from plain.postgres import Field, transaction, types
from plain.sessions.models import Session

from plain import postgres

__all__ = ["Passkey", "PasskeyChallenge", "PasskeyRecoveryLink", "PasskeySession"]


class PasskeyQuerySet(postgres.QuerySet["Passkey"]):
    def delete(self) -> int:
        """Delete the passkeys, every session they were used in, and any recovery links."""
        with transaction.atomic():
            passkey_ids = _end_passkey_use(self)
            # Only the ones whose sessions were ended, in case more match by now
            passkeys = self.where(Passkey.id.is_in(passkey_ids))
            return super(PasskeyQuerySet, passkeys).delete()


def _end_passkey_use(passkeys: postgres.QuerySet[Passkey]) -> list[int]:
    """Lock the passkeys, delete what depends on them, and return their IDs."""
    # Locked first, to wait for requests that are signing in with them
    locked_passkeys = list(passkeys.for_update())
    passkey_ids = [passkey.id for passkey in locked_passkeys]
    # Registering also locks recovery links before the session
    PasskeyRecoveryLink.query.where(
        PasskeyRecoveryLink.user.id.is_in(
            [passkey.user.id for passkey in locked_passkeys]
        )
    ).delete()
    Session.query.where(
        Session.id.is_in(
            PasskeySession.query.where(
                PasskeySession.passkey.id.is_in(passkey_ids)
            ).values("session")
        )
    ).delete()
    return passkey_ids


@postgres.register_model
class Passkey(postgres.Model):
    query: ClassVar[PasskeyQuerySet] = PasskeyQuerySet()

    user: Field[User] = types.ForeignKeyField("users.User", on_delete=postgres.CASCADE)

    # What the person calls it, so they can tell their passkeys apart
    name: Field[str] = types.TextField(max_length=100, required=False, default="")

    # The passkey's own ID, base64url-encoded
    credential_id: Field[str] = types.TextField(max_length=1400)

    # A random ID for the user that is stored inside the passkey, base64url-encoded.
    # A user's passkeys share it. It contains no personal information.
    user_handle: Field[str] = types.TextField(max_length=100)

    # The public key, as a CBOR-encoded COSE key
    public_key: Field[bytes | memoryview] = types.BinaryField()

    # How many times the passkey says it has been used. Synced passkeys report 0.
    sign_count: Field[int] = types.BigIntegerField()

    # How the browser can reach it ("internal", "usb", "hybrid"...)
    transports: Field[list] = types.JSONField(default=[], required=False)

    # Whether it can be synced (to iCloud, Google, a password manager...), and
    # whether it is right now. One that isn't backed up is lost with its device.
    is_backup_eligible: Field[bool] = types.BooleanField()
    is_backed_up: Field[bool] = types.BooleanField()

    created_at: Field[datetime] = types.DateTimeField(create_now=True)
    last_used_at: Field[datetime] = types.DateTimeField()

    model_options = postgres.Options(
        indexes=[
            postgres.Index(name="plainpasskeys_passkey_user_id_idx", fields=["user"]),
        ],
        constraints=[
            postgres.UniqueConstraint(
                fields=["credential_id"],
                name="plainpasskeys_passkey_unique_credential_id",
            )
        ],
        ordering=("created_at",),
    )

    def __str__(self) -> str:
        return self.name or f"Passkey {self.id}"

    def delete(self) -> int:
        """Delete the passkey, every session it was used in, and any recovery links."""
        with transaction.atomic():
            _end_passkey_use(Passkey.query.where(Passkey.id.equals(self.id)))
            return super().delete()


@postgres.register_model
class PasskeySession(postgres.Model):
    """A passkey that was used in a session, to sign in or to confirm."""

    session: Field[Session] = types.ForeignKeyField(
        "plainsessions.Session", on_delete=postgres.CASCADE
    )
    passkey: Field[Passkey] = types.ForeignKeyField(Passkey, on_delete=postgres.CASCADE)
    last_used_at: Field[datetime] = types.DateTimeField()

    model_options = postgres.Options(
        indexes=[
            postgres.Index(
                name="plainpasskeys_passkeysession_passkey_id_idx", fields=["passkey"]
            ),
        ],
        constraints=[
            postgres.UniqueConstraint(
                fields=["session", "passkey"],
                name="plainpasskeys_passkeysession_unique_session_passkey",
            )
        ],
    )

    def __str__(self) -> str:
        return f"Passkey session {self.id}"


@postgres.register_model
class PasskeyChallenge(postgres.Model):
    """The challenge a session is waiting for the browser to answer.

    It's deleted when it's answered, or along with the session.
    """

    session: Field[Session] = types.ForeignKeyField(
        "plainsessions.Session", on_delete=postgres.CASCADE
    )

    # "register", "login" or "confirm"
    purpose: Field[str] = types.TextField(max_length=20)

    # Who it was created for, or null at login, where the passkey identifies them
    user: Field[User | None] = types.ForeignKeyField(
        "users.User", on_delete=postgres.CASCADE, allow_null=True, default=None
    )

    # What the verification needs, including the challenge itself
    state: Field[dict] = types.JSONField()

    expires_at: Field[datetime] = types.DateTimeField()

    model_options = postgres.Options(
        indexes=[
            postgres.Index(
                name="plainpasskeys_passkeychallenge_user_id_idx", fields=["user"]
            ),
        ],
        constraints=[
            postgres.UniqueConstraint(
                fields=["session"],
                name="plainpasskeys_passkeychallenge_unique_session",
            )
        ],
    )

    def __str__(self) -> str:
        return f"Passkey challenge {self.id}"


@postgres.register_model
class PasskeyRecoveryLink(postgres.Model):
    """An emailed link that hasn't been used yet.

    The user's links are deleted whenever a passkey is added or deleted.
    """

    user: Field[User] = types.ForeignKeyField("users.User", on_delete=postgres.CASCADE)

    # The address when the link was created. The link stops working if it changes.
    email: Field[str] = types.EmailField()

    created_at: Field[datetime] = types.DateTimeField(create_now=True)
    expires_at: Field[datetime] = types.DateTimeField()

    model_options = postgres.Options(
        indexes=[
            postgres.Index(
                name="plainpasskeys_passkeyrecoverylink_user_id_idx", fields=["user"]
            ),
            postgres.Index(
                name="plainpasskeys_passkeyrecoverylink_expires_at_idx",
                fields=["expires_at"],
            ),
        ],
    )

    def __str__(self) -> str:
        return f"Recovery link {self.id}"
