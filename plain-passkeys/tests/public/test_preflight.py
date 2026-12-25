from plain.passkeys.preflight import CheckPasskeysConfirmURL, CheckPasskeysRPID
from plain.testing import cases, override_settings


@cases(
    ("example.com", True),
    ("myapp.localhost", True),
    ("https://example.com", False),
    ("example.com:8443", False),
    ("example.com/", False),
    ("Example.com", False),
    ("", False),
)
def test_rp_id(rp_id, is_valid):
    with override_settings(PASSKEYS_RP_ID=rp_id):
        assert (CheckPasskeysRPID().run() == []) is is_valid


def test_confirm_url():
    assert CheckPasskeysConfirmURL().run() == []

    with override_settings(PASSKEYS_CONFIRM_URL="missing"):
        (result,) = CheckPasskeysConfirmURL().run()
    assert result.id == "passkeys.confirm_url_missing"
