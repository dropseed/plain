from plain.chores import Chore, register_chore
from plain.utils import timezone

from .models import PasskeyRecoveryLink


@register_chore
class ClearExpiredRecoveryLinks(Chore):
    """Delete passkey recovery links that have expired."""

    def run(self) -> str:
        count = PasskeyRecoveryLink.query.where(
            PasskeyRecoveryLink.expires_at.lt(timezone.now())
        ).delete()
        return f"{count} expired passkey recovery links deleted"
