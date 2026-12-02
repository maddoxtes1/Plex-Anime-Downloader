/*
 * Approbation des bibliothèques (comme l'indexation) : les dossiers que le client n'a pas su relier
 * à AniList tout seul (« à vérifier » : plusieurs propositions proches ; « rien trouvé »).
 * Liste -> un dossier (#<id>) : choisir une proposition, donner un ID AniList, ou ignorer.
 * Les choix restent en brouillon (affichés tout de suite) ; « Enregistrer » envoie les actions signées.
 */
(function () {
  "use strict";

  const A = window.PadActions, K = window.PadKeys, S = window.PadClientState;
  const root = document.getElementById("approval");
  if (!A || !K || !S || !root) return;
  const t = A.t;
  const clientId = parseInt(root.dataset.clientId, 10);
  const $ = (sel) => root.querySelector(sel);
  const statusEl = $("[data-status]"), actionStatus = $("[data-action-status]");
  const draft = new Map();          // item_id -> { action, anilist_id, label }
  let items = [], lastKey = null;

  const WAITING = ["review", "not_found"];

  function say(el, key, kind, n) {
    el.hidden = false;
    el.className = "alert " + (kind || "");
    el.textContent = t(key).replace("{n}", String(n === undefined ? "" : n));
  }

  const currentId = () => parseInt(location.hash.slice(1), 10) || null;
  const current = () => items.find((i) => i.id === currentId()) || null;

  /* --- Liste ------------------------------------------------------------------------------------ */

  function renderList() {
    const tpl = document.getElementById("ap-row");
    const waiting = items.filter((i) => WAITING.includes(i.status));
    $("[data-summary]").textContent = waiting.length ? t("ap.summary").replace("{n}", waiting.length) : "";
    $("[data-list]").replaceChildren(...waiting.map((item) => {
      const node = tpl.content.firstElementChild.cloneNode(true);
      node.href = "#" + item.id;
      node.querySelector("[data-folder]").textContent = item.folder;
      node.querySelector("[data-info]").textContent =
        `${item.library} · ${t("library.files").replace("{n}", item.files)}`;
      const badge = node.querySelector("[data-badge]");
      const pending = draft.get(item.id);
      if (pending) { badge.textContent = pending.label; badge.className = "cl-pill soon"; }
      else {
        badge.textContent = t(item.status === "review" ? "ap.state.review" : "ap.state.not_found");
        badge.className = "cl-pill " + (item.status === "review" ? "" : "bad");
      }
      return node;
    }));
    if (waiting.length) statusEl.hidden = true;
    else say(statusEl, "ap.none", "ok");
  }

  /* --- Un dossier --------------------------------------------------------------------------------- */

  function choose(item, action, anilistId, label) {
    draft.set(item.id, { action, anilist_id: anilistId, label });
    renderDraft();
    renderItem(item);
  }

  function renderItem(item) {
    root.querySelector("[data-view=item] [data-folder]").textContent = item.folder;
    $("[data-path]").textContent = `${item.library}/${item.folder}`;
    $("[data-files]").textContent = t("library.files").replace("{n}", item.files);
    const state = $("[data-state]");
    state.textContent = t(item.status === "review" ? "ap.state.review" : "ap.state.not_found");
    state.className = "cl-pill " + (item.status === "review" ? "" : "bad");
    const pending = draft.get(item.id);
    const preview = $("[data-preview]");
    preview.hidden = !pending;
    preview.textContent = pending ? t("ap.preview").replace("{what}", pending.label) : "";
    $("[data-undo]").hidden = !pending;
    const tpl = document.getElementById("ap-candidate");
    const list = item.candidates || [];
    $("[data-no-candidates]").hidden = list.length > 0;
    $("[data-candidates]").replaceChildren(...list.map((c) => {
      const node = tpl.content.firstElementChild.cloneNode(true);
      const img = node.querySelector("[data-cover]");
      if (c.cover) { img.src = c.cover; img.hidden = false; }
      node.querySelector("[data-title]").textContent = c.title;
      node.querySelector("[data-info]").textContent = `${c.format || "?"} · ${c.year || "?"} · ${c.episodes || "?"} ép.`;
      node.querySelector("[data-score]").textContent = t("anilist.score").replace("{n}", c.score);
      const link = node.querySelector("[data-link]");
      link.href = `https://anilist.co/anime/${c.id}`;
      link.addEventListener("click", (event) => event.stopPropagation());
      node.classList.toggle("chosen", Boolean(pending && pending.action === "library.choose" && pending.anilist_id === c.id));
      node.addEventListener("click", () => choose(item, "library.choose", c.id, c.title));
      return node;
    }));
    $("[data-save-next]").hidden = !nextAfter(item);
  }

  function nextAfter(item) {
    const waiting = items.filter((i) => WAITING.includes(i.status));
    const index = waiting.findIndex((i) => i.id === item.id);
    return waiting.slice(index + 1).find((i) => !draft.has(i.id)) || null;
  }

  function route(scroll) {
    const item = current();
    $("[data-view=list]").hidden = Boolean(item);
    $("[data-view=item]").hidden = !item;
    if (item) renderItem(item); else renderList();
    if (scroll) window.scrollTo(0, 0);
  }

  /* --- Brouillon --------------------------------------------------------------------------------- */

  function renderDraft() {
    const bar = $("[data-draftbar]");
    bar.hidden = draft.size === 0;
    $("[data-draft-count]").textContent = t("ap.draft").replace("{n}", draft.size);
  }

  async function save(goNext) {
    const next = goNext && current() ? nextAfter(current()) : null;
    actionStatus.hidden = true;
    let done = 0;
    try {
      for (const [itemId, change] of [...draft]) {
        await A.send(root, clientId, change.action, { item_id: itemId, anilist_id: change.anilist_id });
        draft.delete(itemId);
        done += 1;
      }
      say(actionStatus, "ap.saved", "ok", done);
      renderDraft();
      setTimeout(() => S.refresh(), 1500);
      location.hash = next ? String(next.id) : "";
      route(true);
    } catch (err) {
      say(actionStatus, err && err.message ? err.message : "error.generic", "error");
      renderDraft();
    }
  }

  $("[data-save]").addEventListener("click", () => save(false));
  $("[data-save-next]").addEventListener("click", () => save(true));
  $("[data-discard]").addEventListener("click", () => { draft.clear(); renderDraft(); route(false); });
  $("[data-undo]").addEventListener("click", () => {
    const item = current();
    if (item) { draft.delete(item.id); renderDraft(); renderItem(item); }
  });
  $("[data-ignore]").addEventListener("click", () => {
    const item = current();
    if (item) choose(item, "library.ignore", null, t("ap.ignored"));
  });
  $("[data-manual]").addEventListener("submit", (event) => {
    event.preventDefault();
    const item = current();
    const raw = event.target.anilist.value.trim().replace(/^.*anilist\.co\/anime\/(\d+).*$/, "$1");
    const id = parseInt(raw, 10);
    if (item && id > 0) {
      choose(item, "library.choose", id, t("ap.anilist_id").replace("{n}", id));
      event.target.reset();
    }
  });
  $("[data-back]").addEventListener("click", (event) => { event.preventDefault(); location.hash = ""; });
  window.addEventListener("hashchange", () => route(true));
  window.addEventListener("beforeunload", (event) => {
    if (draft.size) { event.preventDefault(); event.returnValue = ""; }
  });

  function render(state) {
    const lib = state.raw.library;
    if (!lib) { say(statusEl, "library.old_client", "warn"); return; }
    const key = JSON.stringify(lib.items.filter((i) => WAITING.includes(i.status)));
    if (key === lastKey) return;
    lastKey = key;
    items = lib.items;
    [...draft.keys()].forEach((id) => {                   // déjà réglé ailleurs : plus de brouillon
      const item = items.find((i) => i.id === id);
      if (!item || !WAITING.includes(item.status)) draft.delete(id);
    });
    renderDraft();
    route(false);
  }

  S.onChange(render);
  S.get().then((state) => {
    if (!state) say(statusEl, K.stored() ? "cs.no_snapshot" : "cs.need_password", "warn");
  });
  setInterval(() => { if (!document.hidden && !draft.size) S.refresh(); }, 30000);
})();
