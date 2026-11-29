/*
 * Demandes en attente sur un client (D8 / D50) : un membre qui a seulement « demander » ajoute un
 * anime -> le client le garde en attente. Un membre « gérer les téléchargements » (ou le propriétaire)
 * approuve ou refuse, par une action signée.
 */
(function () {
  "use strict";

  const A = window.PadActions, K = window.PadKeys, S = window.PadClientState;
  const root = document.getElementById("requests");
  if (!A || !K || !S || !root) return;
  const t = A.t;
  const clientId = parseInt(root.dataset.clientId, 10);
  const myId = parseInt(document.body.dataset.userId, 10);
  const statusEl = root.querySelector("[data-status]");
  const actionStatus = root.querySelector("[data-action-status]");

  function say(el, key, kind) {
    el.hidden = false;
    el.className = "alert " + (kind || "");
    el.textContent = t(key);
  }

  async function decide(action, id) {
    actionStatus.hidden = true;
    try {
      const result = await A.send(root, clientId, action, { id });
      say(actionStatus, result.pending ? "action.queued" : "action.applied", "ok");
      setTimeout(() => S.refresh(), 1200);
    } catch (err) {
      say(actionStatus, err && err.message ? err.message : "error.generic", "error");
    }
  }

  function render(state) {
    const me = (state.raw.members || []).find((m) => m.user_id === myId);
    const canDecide = me && (me.role === "owner" || me.permissions.manage_queue);
    const list = state.raw.requests || [];
    const rows = root.querySelector("[data-request-rows]");
    rows.textContent = "";
    if (!list.length) { say(statusEl, "requests.none", ""); return; }
    statusEl.hidden = true;
    const tpl = document.getElementById("request-row");
    list.forEach((r) => {
      const node = tpl.content.firstElementChild.cloneNode(true);
      const link = node.querySelector("[data-title]");
      link.textContent = r.title || "#" + r.series_id;
      link.href = `/anime/${r.series_id}` + (r.season_id ? `?season=${r.season_id}` : "");
      node.querySelector("[data-lang]").textContent = r.lang.toUpperCase();
      node.querySelector("[data-mode]").textContent = t(r.mode === "auto" ? "add.mode_auto_short" : "add.mode_once_short");
      node.querySelector("[data-who]").textContent = `${r.username} · ${new Date(r.created_at * 1000).toLocaleString()}`;
      if (canDecide) {
        node.querySelector("[data-decide]").hidden = false;
        node.querySelector("[data-approve]").addEventListener("click", () => decide("request.approve", r.id));
        node.querySelector("[data-refuse]").addEventListener("click", () => decide("request.refuse", r.id));
      }
      rows.appendChild(node);
    });
  }

  S.onChange(render);
  S.get().then((state) => {
    if (!state) say(statusEl, K.stored() ? "cs.no_snapshot" : "cs.need_password", "warn");
  });
})();
