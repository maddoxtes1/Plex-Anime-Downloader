/*
 * Actions signées vers un client (PLAN_v2.md D19 / D20).
 * Le navigateur signe l'action avec la clé de l'utilisateur ; le CLIENT vérifie la signature
 * avec la clé qu'il a enregistrée lors de la réclamation. Le serveur ne fait que relayer.
 *
 * <form data-client-action="watchlist.add"> : les champs du formulaire deviennent les données.
 */
(function () {
  "use strict";

  const K = window.PadKeys;
  const messagesEl = document.getElementById("i18n");
  const MESSAGES = messagesEl ? JSON.parse(messagesEl.textContent) : {};

  function t(key) { return MESSAGES[key] || MESSAGES["error.generic"] || key; }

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

  /* Clé de signature : gardée dans l'onglet depuis la connexion, sinon retrouvée avec le mot de passe. */
  async function signingKey(form) {
    const kept = K.stored();
    if (kept) return kept.sign.secretKey;
    const field = form.querySelector("[data-password]");
    field.hidden = false;
    const input = field.querySelector("input");
    if (!input.value) {
      input.focus();
      throw new Error("action.need_password");
    }
    const username = document.body.dataset.username;
    const kdf = await postJSON("/api/v1/auth/kdf", { username });
    const keys = await K.deriveKeys(input.value, kdf.salt, kdf.kdf_params);
    if (!K.matchesAccount(keys)) {
      input.value = "";
      input.focus();
      throw new Error("action.bad_password");
    }
    K.remember(parseInt(document.body.dataset.userId, 10), username, keys);
    input.value = "";
    field.hidden = true;
    return keys.sign.secretKey;
  }

  function formData(form) {
    const data = {};
    form.querySelectorAll("[data-field]").forEach((el) => {
      const kind = el.dataset.field;
      let value = el.value;
      if (kind === "int") value = value === "" ? null : parseInt(value, 10);
      data[el.name] = value;
    });
    return data;
  }

  /* Signe et envoie une action. `container` contient le champ mot de passe ([data-password]). */
  async function send(container, clientId, action, data) {
    const secretKey = await signingKey(container);
    const body = {
      v: 1,
      user_id: parseInt(document.body.dataset.userId, 10),
      client_id: clientId,
      action,
      data,
      ts: Math.floor(Date.now() / 1000),
      nonce: K.b64e(window.nacl.randomBytes(16)),
    };
    const envelope = { body, sig: K.sign(secretKey, K.canonicalBytes(body)) };
    return postJSON(`/api/v1/clients/${clientId}/action`, { envelope });
  }

  async function submit(form) {
    const clientId = parseInt(form.querySelector("[name=client_id]").value, 10);
    return send(form, clientId, form.dataset.clientAction, formData(form));
  }

  window.PadActions = { send, signingKey, postJSON, t };

  document.querySelectorAll("form[data-client-action]").forEach((form) => {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const status = form.querySelector("[data-status]");
      const button = form.querySelector("button[type=submit]");
      status.hidden = true;
      button.disabled = true;
      try {
        const result = await submit(form);
        status.className = "alert ok";
        status.textContent = t(result.pending ? "action.pending" : "action.done");
      } catch (err) {
        status.className = "alert error";
        status.textContent = t(err && err.message ? err.message : "error.generic");
      } finally {
        status.hidden = false;
        button.disabled = false;
      }
    });
  });
})();
