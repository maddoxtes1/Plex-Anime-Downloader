/* Pages de connexion et de premier démarrage (setup). */
(function () {
  "use strict";

  const K = window.PadKeys;
  const messagesEl = document.getElementById("i18n");
  const MESSAGES = messagesEl ? JSON.parse(messagesEl.textContent) : {};
  const MIN_PASSWORD = 12;

  function t(key) {
    return MESSAGES[key] || MESSAGES["error.generic"] || key;
  }

  async function postJSON(url, body) {
    const response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Requested-With": "fetch" },
      credentials: "same-origin",
      body: JSON.stringify(body),
    });
    let data = {};
    try { data = await response.json(); } catch (e) { /* réponse vide */ }
    if (!response.ok) throw new Error(data.error || "error.generic");
    return data;
  }

  function busy(form, on) {
    form.querySelector("[data-working]").hidden = !on;
    form.querySelector("button[type=submit]").disabled = on;
    form.querySelectorAll("input").forEach((i) => { i.readOnly = on; });
  }

  function showError(form, key) {
    const el = form.querySelector("[data-error]");
    el.textContent = t(key);
    el.hidden = false;
  }

  function clearError(form) {
    form.querySelector("[data-error]").hidden = true;
  }

  /* --- Connexion ---------------------------------------------------------- */
  async function login(form) {
    const username = form.username.value.trim();
    const password = form.password.value;
    const kdf = await postJSON("/api/v1/auth/kdf", { username });
    const keys = await K.deriveKeys(password, kdf.salt, kdf.kdf_params);
    const ch = await postJSON("/api/v1/auth/challenge", { username });
    const message = K.canonicalBytes({
      purpose: "pad.login", host: window.location.host, username, challenge: ch.challenge,
    });
    const result = await postJSON("/api/v1/auth/login", {
      challenge_id: ch.challenge_id, signature: K.sign(keys.sign.secretKey, message),
    });
    K.remember(result.user_id, result.username, keys);
    window.location.assign(form.dataset.next || "/catalogue");
  }

  /* --- Premier démarrage : compte admin --------------------------------- */
  async function setup(form) {
    const username = form.username.value.trim();
    const password = form.password.value;
    if (password.length < MIN_PASSWORD) throw new Error("password.too_short");
    if (password !== form.password_confirm.value) throw new Error("password.mismatch");

    const salt = K.newSalt();
    const params = { alg: "argon2id", v: 1, m: 65536, t: 3, p: 1, len: 64 };
    const keys = await K.deriveKeys(password, salt, params);
    const recoveryCode = K.newRecoveryCode();
    const recovery = K.recoveryKeyPair(recoveryCode);

    const body = {
      username,
      salt,
      kdf_params: params,
      sign_pk: K.b64e(keys.sign.publicKey),
      box_pk: K.b64e(keys.box.publicKey),
      recovery_pk: K.b64e(recovery.publicKey),
    };
    const message = K.canonicalBytes({
      purpose: "pad.register", host: window.location.host, username, salt,
      sign_pk: body.sign_pk, box_pk: body.box_pk, recovery_pk: body.recovery_pk,
    });
    body.proof = K.sign(keys.sign.secretKey, message);
    body.setup_code = form.setup_code.value.trim();

    const result = await postJSON("/api/v1/auth/setup", body);
    K.remember(result.user_id, username, keys);

    form.hidden = true;
    const box = document.getElementById("recovery");
    box.querySelector("[data-recovery-code]").textContent = recoveryCode;
    box.hidden = false;
  }

  function bind(id, handler) {
    const form = document.getElementById(id);
    if (!form) return;
    const meter = form.querySelector("[data-strength]");
    if (meter) {
      form.password.addEventListener("input", () => { meter.value = K.strength(form.password.value); });
    }
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      clearError(form);
      busy(form, true);
      try {
        await handler(form);
      } catch (err) {
        showError(form, err && err.message ? err.message : "error.generic");
      } finally {
        busy(form, false);
      }
    });
  }

  bind("login-form", login);
  bind("setup-form", setup);
})();
