from plain.auth.views import AuthView, LogoutView
from plain.http import Response
from plain.passkeys.views import (
    PasskeyConfirmedView,
    PasskeyConfirmView,
    PasskeyDeleteView,
    PasskeyLoginView,
    PasskeyRecoveryRequestView,
    PasskeyRecoveryView,
    PasskeyRegisterView,
)
from plain.templates.views import TemplateView
from plain.urls import Router, path


class LoginView(PasskeyLoginView):
    template_name = "passkey_form.html"


class ConfirmView(PasskeyConfirmView):
    template_name = "passkey_form.html"


class RegisterView(PasskeyRegisterView):
    template_name = "passkey_form.html"


class RegisterFirstView(PasskeyRegisterView):
    template_name = "passkey_form.html"

    def can_add_first_passkey(self) -> bool:
        return True


class RecoveryRequestView(PasskeyRecoveryRequestView):
    template_name = "recovery_request.html"
    recovery_url_name = "passkey_recovery"
    success_url = "/sent"


class RecoveryView(PasskeyRecoveryView):
    template_name = "passkey_form.html"


class HomeView(AuthView, TemplateView):
    template_name = "home.html"
    login_required = True


class SecretView(PasskeyConfirmedView):
    def get(self) -> Response:
        return Response("secret")

    def post(self) -> Response:
        return Response("secret")


class AppRouter(Router):
    namespace = ""
    urls = (
        path("login", LoginView, name="login"),
        path("logout", LogoutView, name="logout"),
        path("confirm", ConfirmView, name="passkey_confirm"),
        path("register", RegisterView, name="register"),
        path("register-first", RegisterFirstView, name="register_first"),
        path("passkeys/<int:id>/delete", PasskeyDeleteView, name="passkey_delete"),
        path("lost", RecoveryRequestView, name="passkey_lost"),
        path("recovery", RecoveryView, name="passkey_recovery"),
        path("secret", SecretView, name="secret"),
        path("", HomeView, name="home"),
    )
