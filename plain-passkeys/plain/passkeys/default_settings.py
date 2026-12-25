# The domain passkeys are registered to, like "example.com". A passkey only works
# on this domain and its subdomains, so changing it later makes every existing
# passkey unusable.
PASSKEYS_RP_ID: str

# URL name of your PasskeyConfirmView
PASSKEYS_CONFIRM_URL: str = "passkey_confirm"
