/*
 * Rejoindre un client par invitation (D50).
 * Le secret est après « # » : jamais envoyé au serveur. Il donne une clé Ed25519 (sha512("pad-invite:"+secret))
 * dont le client connaît la clé publique. On signe avec elle « ce compte, ces clés » : le serveur ne peut
 * pas changer les clés sans casser la signature.
 */
(function () {
  "use strict";

  const K = window.PadKeys;
  const messagesEl = document.getElementById("i18n");
  const MESSAGES = messagesEl ? JSON.parse(messagesEl.textContent) : {};
  const area = document.getElementById("invite-area");
  if (!area || !K) return;
  const clientId = parseInt(area.dataset.clientId, 10);
  const STORE = "pad.invite." + clientId;
  const PARAMS = { alg: "argon2id", v: 1, m: 65536, t: 3, p: 1, len: 64 };
  const enc = new TextEncoder();

  function t(key) { return MESSAGES[key] || MESSAGES["error.generic"] || key; }

  // Le secret survit au passage par la page de connexion (gardé dans l'onglet seulement).
  let secret = decodeURIComponent(window.location.hash.slice(1));
  if (secret) sessionStorage.setItem(STORE, secret);
  else secret = sessionStorage.getItem(STORE) || "";
  if (!secret) {
    document.querySelector("[data-no-secret]").hidden = false;
    area.hidden = true;
    return;
  }
  history.replaceState(null, "", window.location.pathname);

  const inviteKeys = window.nacl.sign.keyPair.fromSeed(window.nacl.hash(enc.encode("pad-invite:" + secret)).slice(0, 32));
  const invitePk = K.b64e(inviteKeys.publicKey);

  function inviteSig(member) {
    return K.sign(inviteKeys.secretKey, K.canonicalBytes({
      purpose: "pad.invite", client_id: clientId, invite_pk: invitePk, username: member.username,
      sign_pk: member.sign_pk, box_pk: member.box_pk, recovery_pk: member.recovery_pk,
    }));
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

  function done(recoveryCode) {
    sessionStorage.removeItem(STORE);
    area.hidden = true;
    const box = document.getElementById("invite-done");
    if (recoveryCode) {
      box.querySelector("[data-recovery]").hidden = false;
      box.querySelector("[data-recovery-code]").textContent = recoveryCode;
    }
    box.hidden = false;
  }

  /* Déjà connecté : on signe avec les clés publiques du compte (celles que le serveur enverra au client). */
  async function joinMe(form) {
    const ds = document.body.dataset;
    // Les clés de l'onglet prouvent qu'on est bien ce compte (sinon : mot de passe).
    if (!K.stored()) {
      const field = form.querySelector("[data-password]");
      field.hidden = false;
      if (!form.password.value) { form.password.focus(); throw new Error("action.need_password"); }
      const kdf = await postJSON("/api/v1/auth/kdf", { username: ds.username });
      const keys = await K.deriveKeys(form.password.value, kdf.salt, kdf.kdf_params);
      if (!K.matchesAccount(keys)) throw new Error("action.bad_password");
      K.remember(parseInt(ds.userId, 10), ds.username, keys);
    }
    const member = { username: ds.username, sign_pk: ds.signPk, box_pk: ds.boxPk, recovery_pk: ds.recoveryPk };
    await postJSON(`/api/v1/clients/${clientId}/invite`, { mode: "login", invite_pk: invitePk, sig: inviteSig(member) });
    done(null);
  }

  /* Nouveau compte : créé avec l'invitation (et supprimé si le client refuse). */
  async function joinRegister(form) {
    const username = form.username.value.trim();
    const password = form.password.value;
    if (password.length < 12) throw new Error("password.too_short");
    if (password !== form.password_confirm.value) throw new Error("password.mismatch");
    const salt = K.newSalt();
    const keys = await K.deriveKeys(password, salt, PARAMS);
    const recoveryCode = K.newRecoveryCode();
    const recovery = K.recoveryKeyPair(recoveryCode);
    const member = {
      username, sign_pk: K.b64e(keys.sign.publicKey), box_pk: K.b64e(keys.box.publicKey),
      recovery_pk: K.b64e(recovery.publicKey),
    };
    const registerMessage = K.canonicalBytes({
      purpose: "pad.register", host: window.location.host, username, salt,
      sign_pk: member.sign_pk, box_pk: member.box_pk, recovery_pk: member.recovery_pk,
    });
    const result = await postJSON(`/api/v1/clients/${clientId}/invite`, {
      mode: "register", salt, kdf_params: PARAMS, ...member,
      proof_key: K.sign(keys.sign.secretKey, registerMessage), invite_pk: invitePk, sig: inviteSig(member),
    });
    K.remember(result.user_id || null, username, keys);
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

  bind("invite-me", joinMe);
  bind("invite-register", joinRegister);
})();
