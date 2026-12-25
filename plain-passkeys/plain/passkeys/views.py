import logging
from abc import ABC, abstractmethod
from functools import cached_property
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from app.users.models import User
from plain.auth.views import AuthView, redirect_to_login
from plain.exceptions import ValidationError
from plain.http import (
    BadRequestError400,
    ForbiddenError403,
    JsonResponse,
    NotFoundError404,
    RedirectResponse,
    Response,
)
from plain.postgres import transaction
from plain.runtime import settings
from plain.templates.views import FormView
from plain.utils.cache import add_never_cache_headers

from .ceremonies import (
    begin_confirm,
    begin_login,
    begin_recovery,
    begin_registration,
    complete_confirm,
    complete_login,
    complete_recovery,
    complete_registration,
)
from .emails import send_recovery_email
from .exceptions import PasskeyConfirmRequired, PasskeyError
from .forms import PasskeyForm, PasskeyRecoveryRequestForm, PasskeyRegisterForm
from .models import Passkey
from .recovery import (
    check_recovery_host,
    get_recovery_url,
    get_recovery_user,
)
from .sessions import is_passkey_confirmed

if TYPE_CHECKING:
    from plain.http import Request

try:
    from plain.admin.impersonate import get_request_impersonator
except ImportError:
    get_request_impersonator: Any = None

__all__ = [
    "PasskeyConfirmView",
    "PasskeyConfirmedView",
    "PasskeyDeleteView",
    "PasskeyLoginView",
    "PasskeyRecoveryRequestView",
    "PasskeyRecoveryView",
    "PasskeyRegisterView",
]

logger = logging.getLogger(__name__)


def redirect_to_next_url(request: Request, default: str) -> RedirectResponse:
    """Redirect to the "next" query param, or the default when it's missing or external."""
    next_url = request.query_params.get("next") or default
    try:
        return RedirectResponse(next_url, status_code=302)
    except ValueError:
        return RedirectResponse(default, status_code=302)


class PasskeyFormView[F: PasskeyForm](AuthView, FormView[F], ABC):
    """A page with a form that `passkeys.js` completes using a passkey.

    The script posts the form twice. The first time it adds `passkey_step=begin` and
    gets the options for the browser as JSON. The second time it submits the form
    normally, with the browser's answer in the `credential` field.
    """

    success_url = "/"

    @abstractmethod
    def begin(self) -> dict[str, Any]:
        """Return the options for the browser."""

    @abstractmethod
    def complete(self, form: F) -> None:
        """Verify the browser's answer. Raises PasskeyError if it's refused."""

    @property
    def is_completing(self) -> bool:
        """Whether this is the second post, with the browser's answer."""
        return (
            self.request.method == "POST"
            and self.request.form_data.get("passkey_step") != "begin"
        )

    def post(self) -> Response:
        if self.is_completing:
            form = self.get_form()
            if form.is_valid():
                return self.form_valid(form)
            if "credential" in form.errors:
                # The input is hidden, so show its error with the form's own. This
                # is what people see when passkeys.js didn't load.
                message = " ".join(form.errors["credential"])
                form.add_error(None, ValidationError(message))
            return self.render(form=form)

        try:
            self._check_other_fields(self.get_form())
            response = JsonResponse(self.begin())
        except PasskeyError as e:
            response = JsonResponse({"error": e.message}, status_code=400)
        add_never_cache_headers(response)
        return response

    def _check_other_fields(self, form: F) -> None:
        """Refuse mistakes in the form before the browser creates a passkey.

        Otherwise the device would keep a passkey that was never saved here.
        """
        for name, errors in form.errors.items():
            if name != "credential":
                raise PasskeyError(" ".join(errors))

    def form_valid(self, form: F) -> Response:
        try:
            self.complete(form)
        except PasskeyError as e:
            form.add_error(None, ValidationError(e.message))
            return self.render(form=form)
        return redirect_to_next_url(self.request, default=self.get_success_url(form))


class PasskeyLoginView(PasskeyFormView[PasskeyForm]):
    form_class = PasskeyForm

    def get(self) -> Response:
        if self.user:
            return redirect_to_next_url(self.request, default=str(self.success_url))
        return super().get()

    def begin(self) -> dict[str, Any]:
        return begin_login(self.request)

    def complete(self, form: PasskeyForm) -> None:
        complete_login(self.request, credential=form.cleaned_data["credential"])


class _PasskeyAccountView(AuthView):
    """A view that acts on the signed-in person's own passkeys."""

    login_required = True

    def check_auth(self) -> None:
        super().check_auth()
        if get_request_impersonator and get_request_impersonator(self.request):
            raise ForbiddenError403("Passkeys can't be used while impersonating.")

    @cached_property
    def current_user(self) -> User:
        assert self.user is not None  # login_required
        return self.user


class PasskeyConfirmView(_PasskeyAccountView, PasskeyFormView[PasskeyForm]):
    """Asks a signed-in person to use one of their passkeys again."""

    form_class = PasskeyForm

    def begin(self) -> dict[str, Any]:
        return begin_confirm(self.request, user=self.current_user)

    def complete(self, form: PasskeyForm) -> None:
        complete_confirm(
            self.request,
            user=self.current_user,
            credential=form.cleaned_data["credential"],
        )


class PasskeyConfirmedView(_PasskeyAccountView):
    """A view that needs the person to have used their passkey recently.

    Signing in with a passkey counts. Otherwise they are sent to the confirm page,
    and then back.
    """

    # In seconds
    passkey_confirm_max_age = 10 * 60

    def check_auth(self) -> None:
        super().check_auth()
        self.check_passkey_confirmed()

    def check_passkey_confirmed(self) -> None:
        if not is_passkey_confirmed(self.request, max_age=self.passkey_confirm_max_age):
            raise PasskeyConfirmRequired("Confirm it's you with your passkey.")

    def handle_exception(self, exc: Exception) -> Response:
        if isinstance(exc, PasskeyConfirmRequired):
            return redirect_to_login(
                self._get_confirm_next_url(), settings.PASSKEYS_CONFIRM_URL
            )
        return super().handle_exception(exc)

    def _get_confirm_next_url(self) -> str:
        if self.request.method in ("GET", "HEAD"):
            return self.request.get_full_path()

        # A form post can't be repeated by a redirect, so go back to the page the
        # form was on.
        referer = urlsplit(self.request.headers.get("Referer") or "")
        if referer.netloc != self.request.host:
            return "/"
        return referer._replace(scheme="", netloc="").geturl() or "/"


class PasskeyRegisterView(PasskeyConfirmedView, PasskeyFormView[PasskeyRegisterForm]):
    """Adds a passkey for the signed-in person.

    Someone who has a passkey has to confirm with it first, so that a stolen session
    isn't enough to add another way in.
    """

    form_class = PasskeyRegisterForm

    def can_add_first_passkey(self) -> bool:
        """Whether someone with no passkeys can add one just by being signed in.

        Override this with a check of your own, like whether they entered their
        password recently.
        """
        return False

    def check_passkey_confirmed(self) -> None:
        # Checked before the browser creates a passkey, but not after. If this
        # expired in between, the device would keep a passkey that was never saved
        # here. complete_registration() needs the challenge from the first post.
        if self.is_completing:
            return

        passkeys = Passkey.query.where(Passkey.user.id.equals(self.current_user.id))
        if passkeys.exists():
            super().check_passkey_confirmed()
        elif not self.can_add_first_passkey():
            raise ForbiddenError403("You can't add a passkey here.")

    def begin(self) -> dict[str, Any]:
        return begin_registration(self.request, user=self.current_user)

    def complete(self, form: PasskeyRegisterForm) -> None:
        complete_registration(
            self.request,
            user=self.current_user,
            credential=form.cleaned_data["credential"],
            name=form.cleaned_data["name"],
        )


class PasskeyDeleteView(PasskeyConfirmedView):
    """Deletes one of the signed-in person's passkeys, by the `id` in the URL.

    It also ends every session the passkey was used in, which can include this one.
    """

    success_url = "/"

    # Only turn this on if there's another way to sign in
    can_delete_last_passkey = False

    def post(self) -> Response:
        with transaction.atomic():
            # Locked so that two requests can't each delete one of the last two
            passkeys = {
                passkey.id: passkey
                for passkey in Passkey.query.for_update().where(
                    Passkey.user.id.equals(self.current_user.id)
                )
            }
            passkey = passkeys.get(self.url_kwargs["id"])
            if not passkey:
                raise NotFoundError404
            if len(passkeys) == 1 and not self.can_delete_last_passkey:
                raise BadRequestError400("You can't delete your only passkey.")
            passkey.delete()

        return RedirectResponse(str(self.success_url), status_code=302)


class PasskeyRecoveryRequestView(FormView[PasskeyRecoveryRequestForm]):
    """Emails a link for adding a new passkey, for someone who lost theirs.

    The response is the same whether or not the email has an account, but sending
    the email takes time. Override `send_recovery_email` to do that in a background
    job, so that the time doesn't show who has an account.
    """

    form_class = PasskeyRecoveryRequestForm
    recovery_url_name: str
    recovery_link_expires_in = 60 * 60  # 1 hour, in seconds

    def form_valid(self, form: PasskeyRecoveryRequestForm) -> Response:
        # Before looking up the email, so that the error is the same for every email
        check_recovery_host(self.request)

        users = User.query.where(User.email.iequals(form.cleaned_data["email"]))
        for user in users:
            url = get_recovery_url(
                self.request,
                user,
                self.recovery_url_name,
                expires_in=self.recovery_link_expires_in,
            )
            # An error page would show that the email has an account
            try:
                self.send_recovery_email(user=user, url=url)
            except Exception:
                logger.exception(
                    "Passkey recovery email failed", extra={"user_id": user.id}
                )
        return super().form_valid(form)

    def send_recovery_email(self, *, user: User, url: str) -> None:
        send_recovery_email(
            user=user, url=url, expires_in=self.recovery_link_expires_in
        )


class PasskeyRecoveryView(PasskeyFormView[PasskeyRegisterForm]):
    """Adds a passkey using an emailed link instead of being signed in.

    Adding the passkey signs them in. The link alone doesn't.
    """

    form_class = PasskeyRegisterForm
    _token_session_key = "_passkeys_recovery_token"

    def get(self) -> Response:
        # Move the token from the URL to the session, so that it isn't sent to
        # other sites in the Referer header
        if token := self.request.query_params.get("token"):
            self.session[self._token_session_key] = token
            response = RedirectResponse(self.request.path, status_code=302)
            add_never_cache_headers(response)
            return response
        return super().get()

    @property
    def _token(self) -> str:
        return self.session.get(self._token_session_key, "")

    def get_template_context(self) -> dict[str, Any]:
        context = super().get_template_context()
        # None when the link has expired or was already used
        context["recovery_user"] = get_recovery_user(self._token)
        return context

    def begin(self) -> dict[str, Any]:
        return begin_recovery(self.request, token=self._token)

    def complete(self, form: PasskeyRegisterForm) -> None:
        complete_recovery(
            self.request,
            token=self._token,
            credential=form.cleaned_data["credential"],
            name=form.cleaned_data["name"],
        )
        # Already gone if this replaced another user's session
        self.session.pop(self._token_session_key, None)
