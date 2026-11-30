/*
 * Bibliothèque d'un client (D55) : animes déjà présents dans ses dossiers, reconnus sur AniList par
 * le client lui-même. La liste vient de la copie chiffrée ; le propriétaire (ou « gérer le client »)
 * choisit, corrige ou ignore par une action signée.
 */
(function () {
  "use strict";

  const A = window.PadActions, K = window.PadKeys, S = window.PadClientState;
  const root = document.getElementById("library");
  if (!A || !K || !S || !root) return;
  const t = A.t;
  const clientId = parseInt(root.dataset.clientId, 10);
  const myId = parseInt(document.body.dataset.userId, 10);
  const statusEl = root.querySelector("[data-status]");
  const actionStatus = root.querySelector("[data-action-status]");
  const filterEl = root.querySelector("[data-filter]");
  const GROUP = { review: "review", not_found: "not_found", new: "new", matched: "matched", manual: "matched",
                  ignored: "ignored" };
  let last = null;

  function say(el, key, kind) {
    el.hidden = false;
    el.className = "alert " + (kind || "");
    el.textContent = t(key);
  }

  async function send(action, data) {
    actionStatus.hidden = true;
    try {
      const result = await A.send(root, clientId, action, data);
      say(actionStatus, result.pending ? "action.queued" : "action.applied", "ok");
      setTimeout(() => S.refresh(), 1500);
    } catch (err) {
      say(actionStatus, err && err.message ? err.message : "error.generic", "error");
    }
  }

  function anilistUrl(id) { return `https://anilist.co/anime/${id}`; }

  function candidate(c, item, canEdit) {
    const node = document.getElementById("library-candidate").content.firstElementChild.cloneNode(true);
    const img = node.querySelector("[data-cover]");
    if (c.cover) img.src = c.cover; else img.remove();
    const link = node.querySelector("[data-title]");
    link.textContent = c.title;
    link.href = anilistUrl(c.id);
    node.querySelector("[data-info]").textContent =
      `${c.format || "?"} · ${c.year || "?"} · ${c.episodes || "?"} ép.`;
    node.querySelector("[data-score]").textContent = t("anilist.score").replace("{n}", c.score);
    if (canEdit) {
      const button = node.querySelector("[data-choose]");
      button.hidden = false;
      button.addEventListener("click", () => send("library.choose", { item_id: item.id, anilist_id: c.id }));
    }
    return node;
  }

  function row(item, canEdit) {
    const node = document.getElementById("library-row").content.firstElementChild.cloneNode(true);
    node.dataset.search = `${item.folder} ${item.title || ""}`.toLowerCase();
    node.querySelector("[data-folder]").textContent = item.folder;
    node.querySelector("[data-lib]").textContent = item.library;
    node.querySelector("[data-files]").textContent = t("library.files").replace("{n}", item.files);
    if (item.anilist_id) {
      node.querySelector("[data-match]").hidden = false;
      const img = node.querySelector("[data-cover]");
      if (item.cover) { img.src = item.cover; img.hidden = false; }
      const link = node.querySelector("[data-anilist]");
      link.textContent = (item.title || "#" + item.anilist_id) + (item.status === "manual" ? " ✎" : "");
      link.href = anilistUrl(item.anilist_id);
      const catalog = node.querySelector("[data-catalog]");
      if (item.franchise_id) {
        const a = document.createElement("a");
        a.href = `/anime/${item.franchise_id}`;
        a.textContent = t("library.in_catalog").replace("{n}", item.present);
        catalog.appendChild(a);
      } else {
        catalog.textContent = t(item.linked ? "library.not_in_catalog" : "library.linking");
      }
    }
    const list = node.querySelector("[data-candidates]");
    (item.candidates || []).forEach((c) => list.appendChild(candidate(c, item, canEdit)));
    if (canEdit) {
      node.querySelector("[data-actions]").hidden = false;
      node.querySelector("[data-manual]").addEventListener("submit", (event) => {
        event.preventDefault();
        const raw = event.target.anilist_id.value.trim().replace(/^.*anilist\.co\/anime\/(\d+).*$/, "$1");
        const id = parseInt(raw, 10);
        if (id > 0) send("library.choose", { item_id: item.id, anilist_id: id });
      });
      node.querySelector("[data-reset]").addEventListener("click", () => send("library.reset", { item_id: item.id }));
      const ignore = node.querySelector("[data-ignore]");
      if (item.status === "ignored") ignore.remove();
      else ignore.addEventListener("click", () => send("library.ignore", { item_id: item.id }));
    }
    return node;
  }

  function applyFilter() {
    const q = filterEl.value.trim().toLowerCase();
    root.querySelectorAll("[data-group] .row").forEach((r) => { r.hidden = q && !r.dataset.search.includes(q); });
  }

  function render(state) {
    const lib = state.raw.library;
    if (!lib) { say(statusEl, "library.old_client", "warn"); return; }
    const me = (state.raw.members || []).find((m) => m.user_id === myId);
    const canEdit = !!me && (me.role === "owner" || me.permissions.manage_client);
    const key = JSON.stringify(lib) + canEdit;
    if (key === last) return;                       // rafraîchi sans changement : garder le défilement
    last = key;
    statusEl.hidden = true;
    root.querySelector("[data-body]").hidden = false;
    root.querySelector("[data-scan]").hidden = !canEdit;
    root.querySelector("[data-scanned]").textContent = lib.scanned_at
      ? t("library.scanned").replace("{date}", new Date(lib.scanned_at * 1000).toLocaleString())
      : t("library.never");

    const groups = {};
    lib.items.forEach((item) => { (groups[GROUP[item.status]] = groups[GROUP[item.status]] || []).push(item); });
    const stats = root.querySelector("[data-stats]");
    stats.textContent = "";
    ["matched", "review", "not_found", "new"].forEach((g) => {
      const box = document.createElement("div");
      box.className = "stat";
      box.innerHTML = '<span class="stat-value"></span><span class="muted"></span>';
      box.firstChild.textContent = String((groups[g] || []).length);
      box.lastChild.textContent = t("library.group." + g);
      stats.appendChild(box);
    });
    root.querySelectorAll("[data-group]").forEach((section) => {
      const items = groups[section.dataset.group] || [];
      section.hidden = !items.length;
      section.querySelector("[data-count]").textContent = String(items.length);
      const rows = section.querySelector("[data-rows]");
      rows.textContent = "";
      items.forEach((item) => rows.appendChild(row(item, canEdit)));
    });
    if (!lib.items.length) say(statusEl, lib.scanned_at ? "library.empty" : "library.waiting", "");
    applyFilter();
  }

  root.querySelector("[data-scan]").addEventListener("click", () => send("library.scan", {}));
  filterEl.addEventListener("input", applyFilter);
  S.onChange(render);
  S.get().then((state) => {
    if (!state) say(statusEl, K.stored() ? "cs.no_snapshot" : "cs.need_password", "warn");
  });
  // Pendant la reconnaissance (AniList : une requête toutes les 2,5 s), la liste avance toute seule.
  setInterval(() => { if (!document.hidden) S.refresh(); }, 30000);
})();
