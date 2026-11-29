/*
 * Membres d'un client (D8 / D50) : liste et permissions lues dans la copie chiffrée du client,
 * changements envoyés en actions signées (c'est le CLIENT qui vérifie et applique).
 * Inviter : le navigateur tire un secret, en dérive une clé ; seule la clé publique part au client.
 * Le lien /invite/<client>#secret n'est montré qu'ici, une fois.
 */
(function () {
  "use strict";

  const A = window.PadActions, K = window.PadKeys, S = window.PadClientState;
  const root = document.getElementById("members");
  if (!A || !K || !S || !root) return;
  const t = A.t;
  const clientId = parseInt(root.dataset.clientId, 10);
  const myId = parseInt(document.body.dataset.userId, 10);
  const PERMS = JSON.parse(document.getElementById("perm-list").textContent);
  const statusEl = root.querySelector("[data-status]");
  const actionStatus = root.querySelector("[data-action-status]");
  const enc = new TextEncoder();
  let me = null;

  function say(el, key, kind) {
    el.hidden = false;
    el.className = "alert " + (kind || "");
    el.textContent = t(key);
  }

  async function act(action, data) {
    actionStatus.hidden = true;
    try {
      const result = await A.send(root, clientId, action, data);
      say(actionStatus, result.pending ? "action.queued" : "action.applied", "ok");
      setTimeout(() => S.refresh(), 1200);
      return true;
    } catch (err) {
      say(actionStatus, err && err.message ? err.message : "error.generic", "error");
      return false;
    }
  }

  function permBoxes(container, perms, editable) {
    container.textContent = "";
    PERMS.forEach((p) => {
      const label = document.createElement("label");
      label.className = "checkbox";
      const box = document.createElement("input");
      box.type = "checkbox";
      box.value = p;
      box.checked = Boolean(perms[p]);
      box.disabled = !editable || (p === "manage_client" && me.role !== "owner");
      label.append(box, " " + t("perm." + p));
      container.appendChild(label);
    });
  }

  function render(state) {
    const members = state.raw.members || [];
    me = members.find((m) => m.user_id === myId) || null;
    if (!me) { say(statusEl, "members.not_member", "error"); return; }
    statusEl.hidden = true;
    const canManage = me.role === "owner" || me.permissions.manage_client;

    const rows = root.querySelector("[data-member-rows]");
    rows.textContent = "";
    const tpl = document.getElementById("member-row");
    members.forEach((m) => {
      const node = tpl.content.firstElementChild.cloneNode(true);
      node.querySelector("[data-name]").textContent = m.username + (m.user_id === myId ? " (" + t("members.you") + ")" : "");
      node.querySelector("[data-role]").textContent = t("members.role." + m.role);
      const perms = node.querySelector("[data-perms]");
      const isOwner = m.role === "owner";
      // Seul le propriétaire touche à un membre qui a « gérer le client ».
      const editable = canManage && !isOwner && (me.role === "owner" || !m.permissions.manage_client);
      if (isOwner) perms.textContent = t("members.owner_all");
      else permBoxes(perms, m.permissions, editable && m.user_id !== myId);
      const save = node.querySelector("[data-save]");
      if (editable && m.user_id !== myId) {
        save.hidden = false;
        save.addEventListener("click", () => {
          const permissions = {};
          perms.querySelectorAll("input").forEach((b) => { permissions[b.value] = b.checked; });
          act("member.set", { user_id: m.user_id, permissions });
        });
      }
      const remove = node.querySelector("[data-remove]");
      if (!isOwner && (m.user_id === myId || editable)) {
        remove.hidden = false;
        remove.textContent = t(m.user_id === myId ? "members.leave" : "members.remove");
        remove.addEventListener("click", () => {
          if (window.confirm(t(m.user_id === myId ? "members.leave_confirm" : "members.remove_confirm").replace("{name}", m.username))) {
            act("member.remove", { user_id: m.user_id });
          }
        });
      }
      rows.appendChild(node);
    });
    root.querySelector("[data-members]").hidden = false;

    const inviteBox = root.querySelector("[data-invite]");
    inviteBox.hidden = !canManage;
    if (canManage) {
      inviteBox.querySelectorAll("[data-owner-only]").forEach((el) => { el.hidden = me.role !== "owner"; });
      const list = inviteBox.querySelector("[data-invite-rows]");
      list.textContent = "";
      (state.raw.invites || []).forEach((inv) => {
        const row = document.createElement("div");
        row.className = "row";
        const granted = PERMS.filter((p) => inv.permissions[p]).map((p) => t("perm." + p)).join(", ") || "—";
        const when = new Date(inv.expires_at * 1000).toLocaleString();
        row.innerHTML = '<div class="row-main"><strong></strong> <span class="muted small"></span></div>';
        row.querySelector("strong").textContent = inv.label || t("members.invite_nolabel");
        row.querySelector(".muted").textContent = `${granted} · ${t("members.until")} ${when} · ${inv.created_by}`;
        const revoke = document.createElement("button");
        revoke.type = "button";
        revoke.className = "small-button danger";
        revoke.textContent = t("members.revoke_invite");
        revoke.addEventListener("click", () => act("invite.revoke", { id: inv.id }));
        row.appendChild(revoke);
        list.appendChild(row);
      });
      if (!list.children.length) {
        const empty = document.createElement("p");
        empty.className = "muted small";
        empty.textContent = t("members.no_invite");
        list.appendChild(empty);
      }
    }
  }

  /* --- Inviter ---------------------------------------------------------------------------------- */
  const form = root.querySelector("[data-invite-form]");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const secretBytes = window.nacl.randomBytes(24);
    const secret = K.b64e(secretBytes).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
    const keys = window.nacl.sign.keyPair.fromSeed(window.nacl.hash(enc.encode("pad-invite:" + secret)).slice(0, 32));
    const permissions = {};
    form.querySelectorAll("[name=perm]").forEach((b) => { permissions[b.value] = b.checked && !b.closest("[hidden]"); });
    const ok = await act("invite.create", {
      invite_pk: K.b64e(keys.publicKey), permissions, label: form.label.value.trim(),
      expires_in: parseInt(form.expires_in.value, 10),
    });
    if (!ok) return;
    const box = root.querySelector("[data-invite-link]");
    box.querySelector("[data-link]").textContent = `${window.location.origin}/invite/${clientId}#${secret}`;
    box.hidden = false;
    form.reset();
  });
  root.querySelector("[data-copy]").addEventListener("click", () => {
    const text = root.querySelector("[data-link]").textContent;
    if (navigator.clipboard) navigator.clipboard.writeText(text);
  });

  S.onChange(render);
  S.get().then((state) => {
    if (!state) say(statusEl, K.stored() ? "cs.no_snapshot" : "cs.need_password", "warn");
  });
})();
