from app.users.models import User
from plain.email import TemplateEmail
from plain.runtime import settings

from .models import Passkey


def send_recovery_email(*, user: User, url: str, expires_in: int) -> None:
    TemplateEmail(
        template="passkey_recovery",
        to=[user.email],
        context={
            "user": user,
            "url": url,
            "expires_in_minutes": expires_in // 60,
            "app_name": settings.NAME,
        },
        headers={"X-Auto-Response-Suppress": "All"},
    ).send()


def send_passkey_added_email(*, passkey: Passkey) -> None:
    TemplateEmail(
        template="passkey_added",
        to=[passkey.user.email],
        context={
            "user": passkey.user,
            "passkey": passkey,
            "app_name": settings.NAME,
        },
        headers={"X-Auto-Response-Suppress": "All"},
    ).send()
