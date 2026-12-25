from plain import forms

__all__ = ["PasskeyForm", "PasskeyRecoveryRequestForm", "PasskeyRegisterForm"]


class PasskeyForm(forms.Form):
    # Filled in by passkeys.js with the browser's answer
    credential = forms.JSONField(
        error_messages={
            "required": "Your browser didn't provide a passkey. Please try again.",
            "invalid": "Your browser didn't provide a passkey. Please try again.",
        }
    )

    def parse_credential(self) -> str:
        # Missing the first time the form is posted, before the browser has answered
        return self.data.get("credential", "")


class PasskeyRegisterForm(PasskeyForm):
    name = forms.TextField(max_length=100, required=False)

    def parse_name(self) -> str:
        # Plain forms expect every field to be posted, but the input is optional here
        return self.data.get("name", "")


class PasskeyRecoveryRequestForm(forms.Form):
    email = forms.EmailField()
