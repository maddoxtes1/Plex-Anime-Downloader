/*
 * Réclamer un client (PLAN_v2.md D9 / D20).
 * Le secret est après « # » dans l'URL : le navigateur ne l'envoie JAMAIS au serveur.
 * Il sert à calculer HMAC-SHA512(secret, mes clés publiques) ; le client vérifie avec son secret.
 */
(function () {
  "use strict";

  const K = window.PadKeys;
  const messagesEl = document.getElementById("i18n");
  const MESSAGES = messagesEl ? JSON.parse(messagesEl.textContent) : {};
  const area = document.getElementById("claim-area");
  if (!area) return;
  const clientId = parseInt(area.dataset.clientId, 10);
  const secret = decodeURIComponent(window.location.hash.slice(1));
  const enc = new TextEncoder();
  const PARAMS = { alg: "argon2id", v: 1, m: 65536, t: 3, p: 1, len: 64 };

  function t(key) { return MESSAGES[key] || MESSAGES["error.generic"] || key; }

  if (!secret) {
    document.querySelector("[data-no-secret]").hidden = false;
    area.hidden = true;
    return;
  }
  // Le secret ne doit pas rester dans l'historique ni être copié par erreur.
  history.replaceState(null, "", window.location.pathname);

  /* HMAC-SHA512 avec nacl.hash (fonctionne aussi en http:// sur le réseau local, sans WebCrypto). */
  function hmacSha512(keyBytes, message) {
    const block = 128;
    let key = keyBytes.length > block ? window.nacl.hash(keyBytes) : keyBytes;
    const padded = new Uint8Array(block);
    padded.set(key);
    const inner = new Uint8Array(block + message.length);
    const outer = new Uint8Array(block + 64);
    for (let i = 0; i < block; i++) {
      inner[i] = padded[i] ^ 0x36;
      outer[i] = padded[i] ^ 0x5c;
    }
    inner.set(message, block);
    outer.set(window.nacl.hash(inner), block);
    return Array.from(window.nacl.hash(outer), (b) => b.toString(16).padStart(2, "0")).join("");
  }

  function proofFor(username, keys) {
    const message = K.canonicalBytes({
      purpose: "pad.claim", client_id: clientId, username: username,
      sign_pk: K.b64e(keys.sign.publicKey), box_pk: K.b64e(keys.box.publicKey),
    });
    return hmacSha512(enc.encode(secret), message);
  }

  async function postJSON(url, body) {
    const response = await fetch(url, {
      method: "POST", credentials: "same-origin", body: JSON.stringify(body),
      headers: { "Content-Type": "application/json", "X-Requested-With": "fetch" },
    });
    let data = {};
    try { data = await response.json(); } catch (e) { /* vide */ }
    if (!response.ok) throw new Error(data.error || "error.generic");
    return data;
  }

  async function loginKeys(username, password) {
    const kdf = await postJSON("/api/v1/auth/kdf", { username });
    return K.deriveKeys(password, kdf.salt, kdf.kdf_params);
  }

  async function login(username, keys) {
    const ch = await postJSON("/api/v1/auth/challenge", { username });
    const message = K.canonicalBytes({ purpose: "pad.login", host: window.location.host, username, challenge: ch.challenge });
    const result = await postJSON("/api/v1/auth/login", {
      challenge_id: ch.challenge_id, signature: K.sign(keys.sign.secretKey, message),
    });
    K.remember(result.user_id, result.username, keys);
  }

  function done(recoveryCode) {
    area.hidden = true;
    const box = document.getElementById("claim-done");
    if (recoveryCode) {
      box.querySelector("[data-recovery]").hidden = false;
      box.querySelector("[data-recovery-code]").textContent = recoveryCode;
    }
    box.hidden = false;
  }

  /* Déjà connecté sur ce site : on retrouve ses clés avec le mot de passe, puis on réclame. */
  async function claimMe(form) {
    const username = form.username.value;
    const keys = await loginKeys(username, form.password.value);
    await postJSON(`/api/v1/clients/${clientId}/claim`, { mode: "login", proof: proofFor(username, keys) });
    K.remember(null, username, keys);
    done(null);
  }

  /* J'ai déjà un compte : connexion, puis réclamation. */
  async function claimLogin(form) {
    const username = form.username.value.trim();
    const keys = await loginKeys(username, form.password.value);
    await login(username, keys);
    await postJSON(`/api/v1/clients/${clientId}/claim`, { mode: "login", proof: proofFor(username, keys) });
    done(null);
  }

  /* Nouveau compte : créé en même temps que la réclamation (et supprimé si le client refuse). */
  async function claimRegister(form) {
    const username = form.username.value.trim();
    const password = form.password.value;
    if (password.length < 12) throw new Error("password.too_short");
    if (password !== form.password_confirm.value) throw new Error("password.mismatch");
    const salt = K.newSalt();
    const keys = await K.deriveKeys(password, salt, PARAMS);
    const recoveryCode = K.newRecoveryCode();
    const recovery = K.recoveryKeyPair(recoveryCode);
    const body = {
      mode: "register", username, salt, kdf_params: PARAMS,
      sign_pk: K.b64e(keys.sign.publicKey), box_pk: K.b64e(keys.box.publicKey), recovery_pk: K.b64e(recovery.publicKey),
    };
    const registerMessage = K.canonicalBytes({
      purpose: "pad.register", host: window.location.host, username, salt,
      sign_pk: body.sign_pk, box_pk: body.box_pk, recovery_pk: body.recovery_pk,
    });
    const claim = { ...body, proof: proofFor(username, keys) };
    claim.proof_key = K.sign(keys.sign.secretKey, registerMessage);
    await postJSON(`/api/v1/clients/${clientId}/claim`, claim);
    K.remember(null, username, keys);
    done(recoveryCode);
  }

  function bind(id, handler) {
    const form = document.getElementById(id);
    if (!form) return;
    const meter = form.querySelector("[data-strength]");
    if (meter) form.password.addEventListener("input", () => { meter.value = K.strength(form.password.value); });
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const error = form.querySelector("[data-error]");
      error.hidden = true;
      form.querySelector("[data-working]").hidden = false;
      form.querySelector("button[type=submit]").disabled = true;
      try {
        await handler(form);
      } catch (err) {
        error.textContent = t(err && err.message ? err.message : "error.generic");
        error.hidden = false;
      } finally {
        form.querySelector("[data-working]").hidden = true;
        form.querySelector("button[type=submit]").disabled = false;
      }
    });
  }

  document.querySelectorAll("[data-tab]").forEach((tab) => {
    tab.addEventListener("click", (event) => {
      event.preventDefault();
      document.querySelectorAll("[data-tab]").forEach((other) => {
        other.removeAttribute("aria-current");
        document.getElementById(other.dataset.tab).hidden = true;
      });
      tab.setAttribute("aria-current", "page");
      document.getElementById(tab.dataset.tab).hidden = false;
    });
  });

  bind("claim-me", claimMe);
  bind("claim-login", claimLogin);
  bind("claim-register", claimRegister);
})();
