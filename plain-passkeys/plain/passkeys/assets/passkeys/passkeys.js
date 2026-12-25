// Completes <form data-passkey="create"> and <form data-passkey="get"> with a passkey.
//
// Submitting the form asks the server for options, asks the browser for a passkey,
// puts the answer in the form's "credential" input, and submits the form normally.
(() => {
  const NO_SUPPORT = "This browser doesn't support passkeys.";

  const MESSAGES = {
    // The person closed the prompt, or it timed out. Browsers don't say which.
    NotAllowedError: "No passkey was used. Please try again.",
    // Only when creating: one of the account's passkeys is already here.
    InvalidStateError: "This device already has a passkey for your account.",
    // The page's domain doesn't match PASSKEYS_RP_ID.
    SecurityError: "Passkeys aren't set up for this address.",
  };

  function isSupported() {
    return Boolean(
      window.PublicKeyCredential &&
      PublicKeyCredential.parseCreationOptionsFromJSON &&
      PublicKeyCredential.parseRequestOptionsFromJSON,
    );
  }

  function showError(form, message) {
    const element = form.querySelector("[data-passkey-error]");
    if (!element) {
      console.error(`Passkey error: ${message}`);
      return;
    }
    element.textContent = message;
    element.hidden = !message;
  }

  function setButtonsDisabled(form, disabled) {
    for (const button of form.querySelectorAll("button, input[type=submit]")) {
      button.disabled = disabled;
    }
  }

  async function getOptions(form) {
    const body = new FormData(form);
    body.set("passkey_step", "begin");
    const response = await fetch(form.action, {
      method: "POST",
      body,
      headers: { Accept: "application/json" },
    });
    if (response.redirected) {
      // The person has to log in or confirm first. Loading the page redirects it too.
      // reload() would repeat the POST if this page is the result of a failed attempt.
      window.location.replace(window.location.pathname + window.location.search);
      return null;
    }
    if (!response.headers.get("Content-Type")?.includes("application/json")) {
      throw new Error("Something went wrong. Please try again.");
    }
    const data = await response.json();
    if (!response.ok) throw new Error(data.error);
    return data;
  }

  async function getCredential(form, options) {
    if (form.dataset.passkey === "create") {
      return navigator.credentials.create({
        publicKey: PublicKeyCredential.parseCreationOptionsFromJSON(options),
      });
    }
    return navigator.credentials.get({
      publicKey: PublicKeyCredential.parseRequestOptionsFromJSON(options),
    });
  }

  async function complete(form) {
    if (!isSupported()) {
      showError(form, NO_SUPPORT);
      return;
    }

    showError(form, "");
    setButtonsDisabled(form, true);

    try {
      const options = await getOptions(form);
      if (!options) return;
      const credential = await getCredential(form, options);
      form.elements.credential.value = JSON.stringify(credential);
      // Doesn't fire another submit event, unlike requestSubmit()
      form.submit();
    } catch (error) {
      showError(form, MESSAGES[error.name] || error.message);
      setButtonsDisabled(form, false);
    }
  }

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!form.matches("form[data-passkey]")) return;
    event.preventDefault();
    complete(form);
  });

  // Coming back with the back button can restore the page with its buttons disabled
  window.addEventListener("pageshow", (event) => {
    if (!event.persisted) return;
    for (const form of document.querySelectorAll("form[data-passkey]")) {
      form.elements.credential.value = "";
      setButtonsDisabled(form, false);
    }
  });
})();
