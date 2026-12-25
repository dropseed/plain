# plain.passkeys

**Let users sign in with passkeys, with or without passwords.**

- [Overview](#overview)
- [Adding passkeys](#adding-passkeys)
    - [The first passkey](#the-first-passkey)
    - [Listing and deleting passkeys](#listing-and-deleting-passkeys)
- [Confirming before a sensitive action](#confirming-before-a-sensitive-action)
- [Recovering a lost passkey](#recovering-a-lost-passkey)
    - [Setting up a new account](#setting-up-a-new-account)
- [Forms and JavaScript](#forms-and-javascript)
- [Testing](#testing)
- [Settings](#settings)
- [FAQs](#faqs)
- [Installation](#installation)

## Overview

A passkey is a key pair that lives on someone's phone, computer, password manager or security key. Your app stores the public half. To sign in, they unlock the passkey with a fingerprint, face or PIN, and there is nothing to type, phish or leak.

You subclass the views and write the templates. Here is a login page:

```python
# app/urls.py
from plain.passkeys.views import PasskeyLoginView
from plain.urls import Router, path


class LoginView(PasskeyLoginView):
    template_name = "login.html"


class AppRouter(Router):
    namespace = ""
    urls = (path("login", LoginView, name="login"),)
```

```html
<!-- app/templates/login.html -->
<form method="post" data-passkey="get">
    {% for error in form.non_field_errors %}<p>{{ error }}</p>{% endfor %}
    <p data-passkey-error hidden></p>
    <input type="hidden" name="credential">
    <button type="submit">Sign in with a passkey</button>
</form>

<script src="{{ asset('passkeys/passkeys.js') }}" defer nonce="{{ request.csp_nonce }}"></script>
```

After signing in, the person goes to the `?next=` URL, or to the view's `success_url`.

These are the views:

| View                                                                  | What it does                                           |
| --------------------------------------------------------------------- | ------------------------------------------------------ |
| [`PasskeyLoginView`](./views.py#PasskeyLoginView)                     | Signs someone in                                       |
| [`PasskeyRegisterView`](./views.py#PasskeyRegisterView)               | Adds a passkey for the signed-in person                |
| [`PasskeyDeleteView`](./views.py#PasskeyDeleteView)                   | Deletes a passkey and ends the sessions it was used in |
| [`PasskeyConfirmView`](./views.py#PasskeyConfirmView)                 | Asks the signed-in person to use a passkey again       |
| [`PasskeyConfirmedView`](./views.py#PasskeyConfirmedView)             | A base class for views that need a recent confirmation |
| [`PasskeyRecoveryRequestView`](./views.py#PasskeyRecoveryRequestView) | Emails a recovery link                                 |
| [`PasskeyRecoveryView`](./views.py#PasskeyRecoveryView)               | Adds a passkey using a recovery link                   |

## Adding passkeys

`PasskeyRegisterView` adds a passkey for the person who is signed in. The form uses `data-passkey="create"`, and can have a `name` so they can tell their passkeys apart:

```html
<form method="post" data-passkey="create">
    {% for error in form.non_field_errors %}<p>{{ error }}</p>{% endfor %}
    <p data-passkey-error hidden></p>
    <input type="hidden" name="credential">
    <input type="text" name="name" maxlength="100" placeholder="Work laptop">
    <button type="submit">Add a passkey</button>
</form>
```

Someone who already has a passkey has to have used it in the last 10 minutes, or they are sent to your `PasskeyConfirmView` first. They also get an email each time a passkey is added.

### The first passkey

Someone who is signed in some other way, and has no passkeys, can't add one until you say so. Otherwise a stolen session would be enough to add a permanent way into the account. Override `can_add_first_passkey()` with your own check:

```python
class RegisterView(PasskeyRegisterView):
    template_name = "passkeys/register.html"

    def can_add_first_passkey(self) -> bool:
        # Set by your own view, after checking their password again
        return self.session.get("password_confirmed_at", 0) > time.time() - 600
```

If you don't have another way to check, email them a [recovery link](#recovering-a-lost-passkey).

### Listing and deleting passkeys

Query the [`Passkey`](./models.py#Passkey) model to list them:

```python
passkeys = Passkey.query.where(Passkey.user.id.equals(self.user.id))
```

`is_backed_up` is `False` for a passkey that only exists on one device. If that's all someone has, it's worth asking them to add a second one.

`PasskeyDeleteView` takes the `id` from the URL and only accepts a POST:

```python
urls = (
    # ...
    path("passkeys/<int:id>/delete", PasskeyDeleteView, name="passkey_delete"),
)
```

Deleting a passkey also signs out every session it was used in, so it's what to do about a stolen device. That includes the current session, if the passkey was used in it. The same happens when your own code deletes passkeys, one at a time or with `Passkey.query`.

`PasskeyDeleteView` won't delete someone's only passkey unless you set `can_delete_last_passkey = True`, which you should only do if there is another way to sign in.

## Confirming before a sensitive action

Subclass `PasskeyConfirmedView` when being signed in isn't enough:

```python
from plain.passkeys.views import PasskeyConfirmedView, PasskeyConfirmView


class ConfirmView(PasskeyConfirmView):
    template_name = "passkeys/confirm.html"


class DeleteAccountView(PasskeyConfirmedView):
    passkey_confirm_max_age = 5 * 60

    def post(self): ...
```

```python
urls = (
    # ...
    path("confirm", ConfirmView, name="passkey_confirm"),
)
```

If the person hasn't used a passkey in this session recently, they're sent to the page named by `PASSKEYS_CONFIRM_URL`, and then back. A form post isn't repeated: they go back to the page the form was on and submit it again.

To check it yourself, use `is_passkey_confirmed(request, max_age=300)` from `plain.passkeys`.

## Recovering a lost passkey

Most passkeys sync through iCloud, Google or a password manager, so losing a device usually doesn't mean losing the passkey. For when it does, `PasskeyRecoveryRequestView` emails a link and `PasskeyRecoveryView` uses it to add a new passkey:

```python
class LostPasskeyView(PasskeyRecoveryRequestView):
    template_name = "passkeys/lost.html"  # A form with an "email" field
    recovery_url_name = "passkey_recovery"
    success_url = "/login/lost/sent"


class RecoveryView(PasskeyRecoveryView):
    template_name = "passkeys/recovery.html"  # Like the register form
    success_url = "/account/passkeys"
```

- The link works for an hour. Set `recovery_link_expires_in` on the request view to change that. It can only be used once, and stops working if the account's email or passkeys change.
- Opening the link doesn't sign anyone in. Adding the passkey does.
- `recovery_user` in the template is `None` if the link doesn't work anymore.
- Links are only created for `PASSKEYS_RP_ID` and its subdomains. Set `ALLOWED_HOSTS` too, so that only your own subdomains are accepted.
- Sending the email takes time, which can show who has an account. Override `send_recovery_email()` on the request view to send it in a background job.
- The lost passkey still works until it's deleted, so a good `success_url` is the page that lists them.

**Anyone who can read the account's email can use the link to add a passkey.** If that isn't acceptable for your app, leave these views out and recover accounts some other way. [`get_recovery_url()`](./recovery.py#get_recovery_url) creates a link that you can deliver yourself, after checking who you're giving it to.

### Setting up a new account

A recovery link also works for someone who has no passkeys yet. For an app with no passwords, create the user at signup and email them a link from `get_recovery_url()`, which verifies their email at the same time. You can give it a longer lifetime with `expires_in`.

## Forms and JavaScript

`passkeys.js` handles any form with `data-passkey="get"` (sign in or confirm) or `data-passkey="create"` (register or recover). It needs:

- an `<input type="hidden" name="credential">`
- an element with `data-passkey-error`, usually `hidden`, for problems in the browser like a canceled prompt

Errors from the server are normal form errors. The script has no dependencies and works with a strict Content Security Policy.

## Testing

[`SoftwarePasskey`](./testing.py#SoftwarePasskey) answers the views the way a browser does:

```python
import json

from plain.passkeys.testing import SoftwarePasskey
from plain.testing import Client


def test_login():
    client = Client()
    passkey = SoftwarePasskey()
    # ... register it first, the same way, at your register or recovery view

    begin = client.post("/login", form_data={"passkey_step": "begin"})
    credential = passkey.authenticate(begin.json_data)
    response = client.post("/login", form_data={"credential": json.dumps(credential)})
    assert response.status_code == 302
```

Set `PASSKEYS_RP_ID` to `testserver` in tests, since that's the host the test client uses.

## Settings

| Setting                | Default             | Env var                      |
| ---------------------- | ------------------- | ---------------------------- |
| `PASSKEYS_RP_ID`       | Required            | `PLAIN_PASSKEYS_RP_ID`       |
| `PASSKEYS_CONFIRM_URL` | `"passkey_confirm"` | `PLAIN_PASSKEYS_CONFIRM_URL` |

`PASSKEYS_RP_ID` is the domain that passkeys belong to. **Choose it carefully, because changing it later makes every existing passkey unusable.** A passkey for `example.com` can be used on `app.example.com`, but not the other way around, so the domain without a subdomain is usually the better choice. If other people control some of your subdomains, use the full name instead.

See [`default_settings.py`](./default_settings.py) for more details.

## FAQs

#### What do I use for PASSKEYS_RP_ID in development?

The host in your browser's address bar, without the port. For `https://myapp.localhost:8443`, that's `myapp.localhost`. You can set `PLAIN_PASSKEYS_RP_ID` in `.env.dev`. A tunnel has a different domain, so it needs a different value and has its own passkeys.

#### Is a passkey two-factor authentication?

Mostly, yes. These views always require the device to verify the person with a fingerprint, face or PIN, so signing in takes something they have and something they are or know.

#### Can I offer passwords or OAuth too?

Yes. Passkeys sign people in with the same [plain.auth](../../plain-auth/plain/auth/README.md) sessions as everything else. Adding a passkey doesn't protect an account that can still be accessed with a password, though.

#### Which library does this use?

Yubico's [fido2](https://github.com/Yubico/python-fido2) parses and verifies what the browser sends. Its results are checked against the examples published in the [WebAuthn specification](https://www.w3.org/TR/webauthn-3/#sctn-test-vectors).

#### Why isn't attestation supported?

Attestation proves which make of device holds a passkey. It's for organizations that only allow certain security keys, and most passkeys don't provide it.

## Installation

Install the `plain.passkeys` package from [PyPI](https://pypi.org/project/plain.passkeys/):

```bash
uv add plain.passkeys
```

Add it to your installed packages, along with the packages it uses:

```python
# app/settings.py
INSTALLED_PACKAGES = [
    # ...
    "plain.assets",
    "plain.auth",
    "plain.email",
    "plain.sessions",
    "plain.passkeys",
]

PASSKEYS_RP_ID = "example.com"
```

Create the database tables:

```bash
uv run plain postgres sync
```

Expired recovery links are deleted by a [chore](../../plain/plain/chores/README.md), so run `plain chores run` on a schedule.

Then add a login view, a register view, and a confirm view to your router. Have a look at [Adding passkeys](#adding-passkeys) for how people get their first one.
