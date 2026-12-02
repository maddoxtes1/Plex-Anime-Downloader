/*
 * Bibliothèque d'un client : tous les animes de ses dossiers (scan + ses téléchargements), d'après
 * sa copie chiffrée. Grille (recherche, bibliothèque) -> fiche d'un anime (#<bibliothèque>/<dossier>) :
 * saisons, fichiers, et suppression d'une série / saison / d'un épisode (action signée, confirmée).
 */
(function () {
  "use strict";

  const A = window.PadActions, K = window.PadKeys, S = window.PadClientState;
  const root = document.getElementById("library");
  if (!A || !K || !S || !root) return;
  const t = A.t;
  const clientId = parseInt(root.dataset.clientId, 10);
  const myId = parseInt(document.body.dataset.userId, 10);
  const $ = (sel) => root.querySelector(sel);
  const grid = $("[data-grid]"), statusEl = $("[data-status]"), actionStatus = $("[data-action-status]");
  const search = $("[data-search]"), libSelect = $("[data-library-select]");
  const confirmDialog = document.querySelector("[data-confirm]");
  const franchises = {};
  let entries = [], canEdit = false, lastKey = null, selected = null, lastView = null, scannedAt = null;
  // Supprimés à l'instant : cachés tout de suite, même si la copie du client n'est pas encore à jour.
  // « bibliothèque/dossier/chemin », ou « bibliothèque/dossier/* » pour toute la série.
  const removed = new Set();

  const KIND = { tv: "Saison", ova: "OAV", special: "Spécial", film: "Film" };
  const keyOf = (e) => `${e.library}/${e.folder}`;

  function say(el, key, kind) {
    el.hidden = false;
    el.className = "alert " + (kind || "");
    el.textContent = t(key);
  }

  async function loadFranchises(ids) {
    const want = [...new Set(ids.filter((id) => id && !(id in franchises)))];
    if (!want.length) return;
    try {
      const response = await fetch(`${root.dataset.metaUrl}?f=${want.join(",")}`, { credentials: "same-origin" });
      if (response.ok) Object.assign(franchises, (await response.json()).franchises || {});
    } catch (err) { /* sans images */ }
    want.forEach((id) => { if (!(id in franchises)) franchises[id] = null; });
  }

  const titleOf = (e) => (franchises[e.franchise_id] && franchises[e.franchise_id].title) || e.title || e.folder;
  const coverOf = (e) => e.cover || (franchises[e.franchise_id] && franchises[e.franchise_id].cover) || null;

  /* --- Grille ------------------------------------------------------------------------------- */

  function renderGrid() {
    const q = search.value.trim().toLowerCase();
    const lib = libSelect.value;
    const shown = entries.filter((e) => (!lib || e.library === lib)
      && (!q || `${titleOf(e)} ${e.folder}`.toLowerCase().includes(q)));
    const tpl = document.getElementById("lib-card");
    grid.replaceChildren(...shown.map((e) => {
      const node = tpl.content.firstElementChild.cloneNode(true);
      node.href = "#" + encodeURIComponent(keyOf(e));
      const img = node.querySelector("[data-cover]");
      const cover = coverOf(e);
      if (cover) { img.src = cover; img.hidden = false; }
      else node.querySelector("[data-initial]").textContent = titleOf(e).slice(0, 1).toUpperCase();
      node.querySelector("[data-title]").textContent = titleOf(e);
      node.querySelector("[data-info]").textContent = t("library.files").replace("{n}", e.files.length);
      return node;
    }));
    if (!entries.length) say(statusEl, "library.empty", "");
    else if (!shown.length) say(statusEl, "library.no_match", "");
    else statusEl.hidden = true;
  }

  /* --- Fiche d'un anime ----------------------------------------------------------------------- */

  function seasonsOf(e) {
    const groups = new Map();
    e.files.forEach(([kind, season, episode, path]) => {
      const key = `${kind}:${season}`;
      if (!groups.has(key)) groups.set(key, { kind, season, files: [] });
      groups.get(key).files.push({ kind, season, episode, path });
    });
    const order = { tv: 0, ova: 1, special: 2, film: 3 };
    return [...groups.values()].sort((a, b) => (order[a.kind] - order[b.kind]) || (a.season - b.season));
  }

  function pick(file, button) {
    selected = file;
    root.querySelectorAll(".lib-ep.selected").forEach((b) => b.classList.remove("selected"));
    if (button) button.classList.add("selected");
    $("[data-file-empty]").hidden = Boolean(file);
    $("[data-file]").hidden = !file;
    if (!file) return;
    const name = file.path.split("/").pop();
    $("[data-file-label]").textContent = `${KIND[file.kind] || ""} ${file.season} · ${t("cl.episode").replace("{n}", file.episode)}`;
    $("[data-file-name]").textContent = name;
    $("[data-file-path]").textContent = `${current().library}/${current().folder}/${file.path}`;
    $("[data-delete-file]").hidden = !canEdit;
  }

  function current() {
    const key = decodeURIComponent(location.hash.slice(1));
    return entries.find((e) => keyOf(e) === key) || null;
  }

  function renderItem(e) {
    $("[data-item-title]").textContent = titleOf(e);
    $("[data-item-path]").textContent = `${e.library}/${e.folder}`;
    $("[data-item-count]").textContent = t("library.files").replace("{n}", e.files.length);
    const img = $("[data-item-cover]");
    const cover = coverOf(e);
    img.hidden = !cover;
    if (cover) img.src = cover;
    const page = $("[data-item-page]");
    page.hidden = !e.franchise_id;
    if (e.franchise_id) page.href = `/anime/${e.franchise_id}`;
    $("[data-delete-series]").hidden = !canEdit;
    const box = $("[data-seasons]");
    const seasonTpl = document.getElementById("lib-season"), epTpl = document.getElementById("lib-ep");
    box.replaceChildren(...seasonsOf(e).map((group) => {
      const node = seasonTpl.content.firstElementChild.cloneNode(true);
      const label = group.kind === "film" ? KIND.film : `${KIND[group.kind]} ${group.season}`;
      node.querySelector("[data-season-title]").textContent = label;
      node.querySelector("[data-season-count]").textContent = t("library.files").replace("{n}", group.files.length);
      const del = node.querySelector("[data-delete-season]");
      del.hidden = !canEdit;
      del.addEventListener("click", () => remove(t("library.delete_season"),
        t("library.confirm_season").replace("{what}", label).replace("{n}", group.files.length),
        group.files.map((f) => f.path)));
      const eps = node.querySelector("[data-eps]");
      group.files.sort((a, b) => a.episode - b.episode).forEach((file) => {
        const ep = epTpl.content.firstElementChild.cloneNode(true);
        ep.querySelector("[data-number]").textContent = group.kind === "film" ? "▶" : `E${String(file.episode).padStart(2, "0")}`;
        ep.querySelector("[data-name]").textContent = file.path.split("/").pop();
        ep.title = file.path;
        ep.addEventListener("click", () => pick(file, ep));
        if (selected && selected.path === file.path) ep.classList.add("selected");
        eps.appendChild(ep);
      });
      return node;
    }));
    if (selected && !e.files.some((f) => f[3] === selected.path)) pick(null);
  }

  function route(scroll) {
    const e = current();
    $("[data-view=grid]").hidden = Boolean(e);
    $("[data-view=item]").hidden = !e;
    if (e) renderItem(e);
    else { pick(null); renderGrid(); }
    if (scroll) window.scrollTo(0, 0);
  }

  /* --- Suppression ---------------------------------------------------------------------------- */

  function ask(title, text) {
    return new Promise((resolve) => {
      confirmDialog.querySelector("[data-confirm-title]").textContent = title;
      confirmDialog.querySelector("[data-confirm-text]").textContent = text;
      confirmDialog.returnValue = "";
      confirmDialog.addEventListener("close", () => resolve(confirmDialog.returnValue === "ok"), { once: true });
      confirmDialog.showModal();
    });
  }

  async function remove(title, text, paths) {
    const e = current();
    if (!e || !(await ask(title, text))) return;
    actionStatus.hidden = true;
    try {
      const result = await A.send(root, clientId, "library.delete", { library: e.library, folder: e.folder, paths });
      say(actionStatus, result.pending ? "action.queued" : "library.deleted", "ok");
      if (!result.pending) {                           // appliqué : on l'enlève de la page tout de suite
        (paths === "all" ? ["*"] : paths).forEach((p) => removed.add(`${keyOf(e)}/${p}`));
        if (selected && (paths === "all" || paths.includes(selected.path))) pick(null);
        if (paths === "all") location.hash = "";
        if (lastView) apply(lastView); else route(false);
        [1500, 4000, 8000, 15000].forEach((ms) => setTimeout(() => S.refresh(), ms));
      }
    } catch (err) {
      say(actionStatus, err && err.message ? err.message : "error.generic", "error");
    }
  }

  $("[data-delete-series]").addEventListener("click", () => {
    const e = current();
    if (e) remove(t("library.delete_series"), t("library.confirm_series").replace("{what}", titleOf(e))
      .replace("{n}", e.files.length), "all");
  });
  $("[data-delete-file]").addEventListener("click", () => {
    if (selected) remove(t("library.delete_episode"), t("library.confirm_episode")
      .replace("{what}", selected.path.split("/").pop()), [selected.path]);
  });
  $("[data-back]").addEventListener("click", (event) => { event.preventDefault(); location.hash = ""; });
  $("[data-scan]").addEventListener("click", async () => {
    try { await A.send(root, clientId, "library.scan", {}); say(actionStatus, "library.scan_started", "ok"); }
    catch (err) { say(actionStatus, err && err.message ? err.message : "error.generic", "error"); }
  });
  search.addEventListener("input", renderGrid);
  libSelect.addEventListener("change", renderGrid);
  window.addEventListener("hashchange", () => route(true));

  /* --- État du client ------------------------------------------------------------------------- */

  async function render(state) {
    const lib = state.raw.library;
    if (!lib || !lib.view) { say(statusEl, "library.old_client", "warn"); return; }
    const me = (state.raw.members || []).find((m) => m.user_id === myId);
    canEdit = Boolean(me) && (me.role === "owner" || Boolean(me.permissions.manage_client));
    const key = JSON.stringify(lib.view) + canEdit;
    if (key === lastKey) return;
    lastKey = key;
    await loadFranchises(lib.view.map((e) => e.franchise_id));
    lastView = lib.view;
    scannedAt = lib.scanned_at;
    apply(lib.view);
  }

  /* La vue du client, moins ce qui vient d'être supprimé (oublié dès que la copie ne l'a plus). */
  function apply(view) {
    const present = new Set();
    view.forEach((e) => e.files.forEach((f) => present.add(`${keyOf(e)}/${f[3]}`)));
    view.forEach((e) => present.add(`${keyOf(e)}/*`));
    [...removed].forEach((k) => { if (!present.has(k)) removed.delete(k); });
    entries = view
      .filter((e) => !removed.has(`${keyOf(e)}/*`))
      .map((e) => ({ ...e, files: e.files.filter((f) => !removed.has(`${keyOf(e)}/${f[3]}`)) }))
      .filter((e) => e.files.length)
      .sort((a, b) => titleOf(a).localeCompare(titleOf(b)));
    renderTools();
  }

  function renderTools() {
    const libs = [...new Set(entries.map((e) => e.library))].sort();
    const keep = libSelect.value;
    libSelect.replaceChildren(libSelect.options[0], ...libs.map((l) => {
      const option = document.createElement("option");
      option.value = option.textContent = l;
      return option;
    }));
    libSelect.value = libs.includes(keep) ? keep : "";
    libSelect.hidden = libs.length < 2;
    $("[data-scan]").hidden = !canEdit;
    $("[data-scanned]").textContent = scannedAt
      ? t("library.scanned").replace("{date}", new Date(scannedAt * 1000).toLocaleString())
      : t("library.never");
    route();
  }

  S.onChange(render);
  S.get().then((state) => {
    if (!state) say(statusEl, K.stored() ? "cs.no_snapshot" : "cs.need_password", "warn");
  });
})();
