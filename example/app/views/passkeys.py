from typing import Any

from plain.auth.views import AuthView
from plain.passkeys.models import Passkey
from plain.passkeys.views import (
    PasskeyConfirmView,
    PasskeyDeleteView,
    PasskeyLoginView,
    PasskeyRecoveryRequestView,
    PasskeyRecoveryView,
    PasskeyRegisterView,
)
from plain.templates.views import TemplateView
from plain.urls import Router, path, reverse_lazy


class ListView(AuthView, TemplateView):
    template_name = "passkeys/list.html"
    login_required = True

    def get_template_context(self) -> dict[str, Any]:
        context = super().get_template_context()
        assert self.user is not None
        context["passkeys"] = Passkey.query.where(Passkey.user.id.equals(self.user.id))
        return context


class LoginView(PasskeyLoginView):
    template_name = "passkeys/login.html"
    success_url = reverse_lazy("passkeys:list")


class ConfirmView(PasskeyConfirmView):
    template_name = "passkeys/confirm.html"
    success_url = reverse_lazy("passkeys:list")


class RegisterView(PasskeyRegisterView):
    template_name = "passkeys/register.html"
    success_url = reverse_lazy("passkeys:list")

    def can_add_first_passkey(self) -> bool:
        # To keep this demo short. A real app should ask for the password again.
        return True


class DeleteView(PasskeyDeleteView):
    success_url = reverse_lazy("passkeys:list")
    can_delete_last_passkey = True  # There's also a password login


class LostView(PasskeyRecoveryRequestView):
    template_name = "passkeys/lost.html"
    recovery_url_name = "passkeys:recovery"
    success_url = reverse_lazy("passkeys:lost_sent")


class LostSentView(TemplateView):
    template_name = "passkeys/lost_sent.html"


class RecoveryView(PasskeyRecoveryView):
    template_name = "passkeys/recovery.html"
    success_url = reverse_lazy("passkeys:list")


class PasskeysRouter(Router):
    namespace = "passkeys"
    urls = (
        path("", ListView, name="list"),
        path("login", LoginView, name="login"),
        path("confirm", ConfirmView, name="confirm"),
        path("add", RegisterView, name="register"),
        path("<int:id>/delete", DeleteView, name="delete"),
        path("lost", LostView, name="lost"),
        path("lost/sent", LostSentView, name="lost_sent"),
        path("recovery", RecoveryView, name="recovery"),
    )
