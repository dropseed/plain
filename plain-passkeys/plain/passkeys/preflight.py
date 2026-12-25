from plain.preflight import PreflightCheck, PreflightResult, register_check
from plain.runtime import settings
from plain.urls import NoReverseMatch, reverse


@register_check(name="passkeys.rp_id")
class CheckPasskeysRPID(PreflightCheck):
    """Checks that PASSKEYS_RP_ID is a bare domain."""

    def run(self) -> list[PreflightResult]:
        rp_id = settings.PASSKEYS_RP_ID
        if rp_id and rp_id == rp_id.lower() and not set(rp_id) & set(":/ @"):
            return []
        return [
            PreflightResult(
                fix=(
                    f"PASSKEYS_RP_ID is {rp_id!r}, but it has to be a lowercase domain "
                    "with no scheme, port or path, like 'example.com'."
                ),
                id="passkeys.rp_id_invalid",
            )
        ]


@register_check(name="passkeys.confirm_url")
class CheckPasskeysConfirmURL(PreflightCheck):
    """Checks that PASSKEYS_CONFIRM_URL is the name of a URL."""

    def run(self) -> list[PreflightResult]:
        try:
            reverse(settings.PASSKEYS_CONFIRM_URL)
        except NoReverseMatch:
            return [
                PreflightResult(
                    fix=(
                        f"There is no URL named {settings.PASSKEYS_CONFIRM_URL!r}. "
                        "Add a PasskeyConfirmView to your URLs, or set "
                        "PASSKEYS_CONFIRM_URL to the name of yours."
                    ),
                    id="passkeys.confirm_url_missing",
                    warning=True,
                )
            ]
        return []
