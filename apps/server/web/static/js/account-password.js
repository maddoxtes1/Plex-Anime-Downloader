/*
 * Mon compte : changer de mot de passe.
 * Les clés sont tirées du mot de passe (Argon2id) : un nouveau mot de passe = de nouvelles clés.
 *  1. l'ancien mot de passe redonne les clés actuelles (vérifiées contre celles du compte) ;
 *  2. un nouveau sel + le nouveau mot de passe donnent les nouvelles clés ;
 *  3. l'ANCIENNE clé signe le certificat « ancienne clé -> nouvelle clé » (les clients le vérifient) ;
 *  4. la NOUVELLE clé signe ses infos (preuve qu'elle est à moi).
 * Aucun mot de passe ne quitte la page : seulement des clés publiques et des signatures.
 */
(function () {
  "use strict";

  const K = window.PadKeys;
  const form = document.querySelector("[data-password-form]");
  if (!K || !form) return;
  const t = (key) => {
    const node = document.getElementById("i18n");
    try { return (node && JSON.parse(node.textContent)[key]) || key; } catch (e) { return key; }
  };
  const status = form.querySelector("[data-pw-status]");
  const meter = form.querySelector("[data-pw-strength]");
  const button = form.querySelector("button[type=submit]");
  const ds = document.body.dataset;

  function say(key, kind) {
    status.hidden = false;
    status.className = "alert " + (kind || "");
    status.textContent = t(key);
  }

  async function post(url, body) {
    const response = await fetch(url, {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-Requested-With": "fetch" },
      body: JSON.stringify(body),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "error.generic");
    return data;
  }

  form.new_password.addEventListener("input", () => {
    meter.value = K.strength(form.new_password.value);
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const current = form.current_password.value, fresh = form.new_password.value;
    status.hidden = true;
    if (fresh.length < 10) { say("acc.pw.too_short", "error"); return; }
    if (fresh !== form.confirm_password.value) { say("acc.pw.mismatch", "error"); return; }
    if (fresh === current) { say("auth.same_password", "error"); return; }
    button.disabled = true;
    say("acc.pw.working", "");
    try {
      // 1. Clés actuelles (doivent être celles du compte).
      const info = await post("/api/v1/auth/kdf", { username: ds.username });
      const old = await K.deriveKeys(current, info.salt, info.kdf_params);
      if (K.b64e(old.sign.publicKey) !== ds.signPk) throw new Error("acc.pw.wrong_current");
      // 2. Nouvelles clés.
      const salt = K.newSalt();
      const next = await K.deriveKeys(fresh, salt, info.kdf_params);
      const signPk = K.b64e(next.sign.publicKey), boxPk = K.b64e(next.box.publicKey);
      // 3. Certificat signé par l'ancienne clé ; 4. preuve signée par la nouvelle.
      const body = { purpose: "pad.rekey", user_id: parseInt(ds.userId, 10), old_sign_pk: ds.signPk,
                     new_sign_pk: signPk, new_box_pk: boxPk, ts: Math.floor(Date.now() / 1000) };
      const cert = { body, sig: K.sign(old.sign.secretKey, K.canonicalBytes(body)) };
      const proof = K.sign(next.sign.secretKey, K.canonicalBytes({
        purpose: "pad.password", host: location.host, username: ds.username, salt, sign_pk: signPk, box_pk: boxPk }));
      await post("/api/v1/auth/password", { salt, kdf_params: info.kdf_params, sign_pk: signPk, box_pk: boxPk, cert, proof });
      // Les nouvelles clés deviennent celles de l'onglet.
      ds.signPk = signPk;
      ds.boxPk = boxPk;
      K.remember(parseInt(ds.userId, 10), ds.username, next);
      form.reset();
      meter.value = 0;
      say("acc.pw.done", "ok");
    } catch (err) {
      say(err && err.message ? err.message : "error.generic", "error");
    } finally {
      button.disabled = false;
    }
  });
})();
