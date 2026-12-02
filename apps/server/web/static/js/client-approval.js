/*
 * Approbation des bibliothèques (comme l'indexation) : les dossiers que le client n'a pas su relier
 * tout seul. Pour un dossier (#<id>) :
 *   1. trouver l'anime : catalogue du serveur (saisons + versions) ou AniList ;
 *   2. répartir ses épisodes par tranches : « Saison 1 E01–E28 -> Saison 1, version Kai, ép. 1… ».
 * Ou : un ID AniList seul, ou ignorer le dossier. Tout reste en brouillon jusqu'à « Enregistrer ».
 */
(function () {
  "use strict";

  const A = window.PadActions, K = window.PadKeys, S = window.PadClientState;
  const root = document.getElementById("approval");
  if (!A || !K || !S || !root) return;
  const t = A.t;
  const clientId = parseInt(root.dataset.clientId, 10);
  const findUrl = root.dataset.findUrl;
  const item$ = (sel) => root.querySelector("[data-view=item] " + sel);
  const $ = (sel) => root.querySelector(sel);
  const statusEl = $("[data-status]"), actionStatus = $("[data-action-status]");
  const draft = new Map();          // item_id -> { action, data, label }
  const KIND = { tv: "Saison", ova: "OAV", special: "Spécial", film: "Film" };
  const WAITING = ["review", "not_found"];
  let items = [], lastKey = null;
  let split = null;                 // { item, franchise, ranges: [...] } pendant la répartition

  function say(el, key, kind, n) {
    el.hidden = false;
    el.className = "alert " + (kind || "");
    el.textContent = t(key).replace("{n}", String(n === undefined ? "" : n));
  }
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const pad = (n) => String(n).padStart(2, "0");
  const groupLabel = (g) => (g[0] === "film" ? KIND.film : `${KIND[g[0]] || g[0]} ${g[1]}`);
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
        `${item.library} · ${(item.groups || []).map((g) => `${groupLabel(g)} (${g[4]})`).join(", ") || t("library.files").replace("{n}", item.files)}`;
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

  /* --- Recherche ---------------------------------------------------------------------------------- */

  async function find(params) {
    const response = await fetch(`${findUrl}?${new URLSearchParams(params)}`, { credentials: "same-origin" });
    if (!response.ok) throw new Error("error.generic");
    return response.json();
  }

  function resultCard({ cover, title, info, badge, onPick }) {
    const node = document.getElementById("ap-result").content.firstElementChild.cloneNode(true);
    const img = node.querySelector("[data-cover]");
    if (cover) { img.src = cover; img.hidden = false; }
    node.querySelector("[data-title]").textContent = title;
    node.querySelector("[data-info]").textContent = info || "";
    node.querySelector("[data-badge]").textContent = badge || "";
    node.addEventListener("click", () => {
      root.querySelectorAll(".ap-card.chosen").forEach((c) => c.classList.remove("chosen"));
      node.classList.add("chosen");
      onPick();
    });
    return node;
  }

  function catalogCard(f, item) {
    const variants = f.works.reduce((n, w) => n + w.variants.length, 0);
    const info = t("ap.works").replace("{n}", f.works.length) + (variants ? " · " + t("ap.versions").replace("{n}", variants) : "");
    return resultCard({ cover: f.cover, title: f.title, info, badge: t("ap.in_catalog"), onPick: () => startSplit(item, f) });
  }

  async function pickAnilist(item, r) {
    if (r.franchise_id) {
      const data = await find({ f: r.franchise_id });
      if (data.catalog && data.catalog[0]) { startSplit(item, data.catalog[0]); return; }
    }
    choose(item, "library.choose", { item_id: item.id, anilist_id: r.id }, r.title);   // hors catalogue : l'ID seul
  }

  function anilistCard(r, item) {
    const info = `${r.format || "?"} · ${r.year || "?"} · ${r.episodes || "?"} ép.`;
    return resultCard({ cover: r.cover, title: r.title, info,
                        badge: r.franchise_id ? t("ap.in_catalog") : t("ap.anilist_only"), onPick: () => pickAnilist(item, r) });
  }

  async function search(item, text, where) {
    const status = item$("[data-search-status]");
    const box = item$("[data-results]");
    status.hidden = false;
    status.textContent = t("add.loading");
    box.replaceChildren();
    try {
      const data = await find(where === "anilist" ? { q: text, anilist: 1 } : { q: text });
      const cards = where === "anilist" ? (data.anilist || []).map((r) => anilistCard(r, item))
                                        : (data.catalog || []).map((f) => catalogCard(f, item));
      box.replaceChildren(...cards);
      status.textContent = data.error ? t(data.error) : (cards.length ? "" : t("ap.no_result"));
      status.hidden = !status.textContent;
    } catch (err) {
      status.textContent = t("error.generic");
    }
  }

  /* --- Répartition par tranches ------------------------------------------------------------------- */

  function defaultTarget(f, group) {
    const sameKind = f.works.filter((w) => w.kind === group[0]);
    return (sameKind.find((w) => w.number === group[1]) || sameKind[0] || f.works[0] || {}).media_id;
  }

  function work(f, mediaId) {
    for (const w of f.works) {
      if (w.media_id === mediaId) return { work: w, version: null };
      const v = w.variants.find((x) => x.media_id === mediaId);
      if (v) return { work: w, version: v };
    }
    return { work: null, version: null };
  }

  /* Numéro de départ : la suite de la tranche précédente vers la même œuvre, sinon le numéro local. */
  function restart(ranges) {
    const next = new Map();
    ranges.forEach((r) => {
      if (!r.startEdited) r.start = next.has(r.media_id) ? next.get(r.media_id) : r.from;
      next.set(r.media_id, r.start + (r.to - r.from + 1));
    });
  }

  function startSplit(item, f) {
    const ranges = (item.groups || []).map((g) => ({ kind: g[0], season: g[1], from: g[2], to: g[3],
                                                     media_id: defaultTarget(f, g) }));
    restart(ranges);
    split = { item, franchise: f, ranges };
    renderSplit();
    item$("[data-split]").scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function renderSplit() {
    const box = item$("[data-split]");
    box.hidden = !split;
    if (!split) return;
    const f = split.franchise;
    item$("[data-split-title]").textContent = "· " + f.title;
    const tpl = document.getElementById("ap-range");
    item$("[data-ranges]").replaceChildren(...split.ranges.map((r, index) => {
      const node = tpl.content.firstElementChild.cloneNode(true);
      node.querySelector("[data-local]").textContent = groupLabel([r.kind, r.season]);
      const from = node.querySelector("[data-from]"), to = node.querySelector("[data-to]"), start = node.querySelector("[data-start]");
      from.value = r.from; to.value = r.to; start.value = r.start;
      const { work: w, version } = work(f, r.media_id);
      const select = node.querySelector("[data-work]");
      f.works.forEach((x) => {
        const option = el("option", "", `${x.label}${x.title ? " · " + x.title : ""} (${x.count} ép.)`);
        option.value = String(x.media_id);
        select.appendChild(option);
      });
      if (w) select.value = String(w.media_id);
      const versions = node.querySelector("[data-versions]");
      if (w && w.variants.length) {
        [{ media_id: w.media_id, label: t("anime.version_original") }, ...w.variants].forEach((v) => {
          const pill = el("button", "ap-version" + (v.media_id === r.media_id ? " on" : ""), v.label);
          pill.type = "button";
          pill.addEventListener("click", () => { r.media_id = v.media_id; restart(split.ranges); renderSplit(); });
          versions.appendChild(pill);
        });
      }
      const target = version || w;
      const last = r.start + (r.to - r.from);
      node.querySelector("[data-result]").textContent = target
        ? t("ap.result").replace("{a}", r.start).replace("{b}", last) + (target.count && last > target.count ? " ⚠ " + t("ap.too_far").replace("{n}", target.count) : "")
        : "";
      const set = (key, input) => input.addEventListener("change", () => {
        const n = Math.max(0, parseInt(input.value, 10) || 0);
        r[key] = n;
        if (key === "start") r.startEdited = true;
        if (r.from > r.to) [r.from, r.to] = [r.to, r.from];
        restart(split.ranges);
        renderSplit();
      });
      set("from", from); set("to", to); set("start", start);
      select.addEventListener("change", () => { r.media_id = parseInt(select.value, 10); r.startEdited = false; restart(split.ranges); renderSplit(); });
      node.querySelector("[data-cut]").addEventListener("click", () => {
        if (r.to <= r.from) return;
        const middle = Math.floor((r.from + r.to) / 2);
        split.ranges.splice(index + 1, 0, { ...r, from: middle + 1, startEdited: false });
        r.to = middle;
        restart(split.ranges);
        renderSplit();
      });
      const drop = node.querySelector("[data-drop]");
      drop.hidden = split.ranges.length < 2;
      drop.addEventListener("click", () => { split.ranges.splice(index, 1); restart(split.ranges); renderSplit(); });
      return node;
    }));
  }

  item$("[data-apply-split]").addEventListener("click", () => {
    if (!split) return;
    const f = split.franchise;
    const ranges = split.ranges.map((r) => ({ kind: r.kind, season: r.season, from: r.from, to: r.to,
                                              media_id: r.media_id, start: r.start }));
    const label = `${f.title} · ${t("ap.ranges").replace("{n}", ranges.length)}`;
    choose(split.item, "library.map", { item_id: split.item.id, franchise_id: f.franchise_id, title: f.title,
                                        cover: f.cover, ranges }, label);
  });

  /* --- Un dossier --------------------------------------------------------------------------------- */

  function choose(item, action, data, label) {
    draft.set(item.id, { action, data, label });
    renderDraft();
    renderHead(item);
  }

  function renderHead(item) {
    item$("[data-folder]").textContent = item.folder;
    item$("[data-path]").textContent = `${item.library}/${item.folder}`;
    item$("[data-groups]").textContent = (item.groups || [])
      .map((g) => `${groupLabel(g)} : E${pad(g[2])}–E${pad(g[3])} (${g[4]})`).join(" · ");
    const state = item$("[data-state]");
    state.textContent = t(item.status === "review" ? "ap.state.review" : "ap.state.not_found");
    state.className = "cl-pill " + (item.status === "review" ? "" : "bad");
    const pending = draft.get(item.id);
    const preview = item$("[data-preview]");
    preview.hidden = !pending;
    preview.textContent = pending ? t("ap.preview").replace("{what}", pending.label) : "";
    item$("[data-undo]").hidden = !pending;
    $("[data-save-next]").hidden = !nextAfter(item);
  }

  function cleanName(folder) {
    return folder.replace(/\[[^\]]*\]|\([^)]*\)|\{[^}]*\}/g, " ").replace(/[._]+/g, " ")
      .replace(/\b(vostfr|vf|multi|1080p|720p|480p|x26[45]|hevc|bluray)\b/gi, " ").replace(/\s+/g, " ").trim();
  }

  function renderItem(item) {
    renderHead(item);
    const form = item$("[data-search]");
    if (form.dataset.item !== String(item.id)) {
      form.dataset.item = String(item.id);
      form.q.value = cleanName(item.folder);
      split = null;
      renderSplit();
      item$("[data-results]").replaceChildren();
      item$("[data-search-status]").hidden = true;
      const suggest = item$("[data-suggest]");
      suggest.replaceChildren(...(item.candidates || []).map((c) =>
        anilistCard({ id: c.id, title: c.title, cover: c.cover, format: c.format, year: c.year, episodes: c.episodes,
                      franchise_id: null }, item)));
      item$("[data-suggest-box]").hidden = !(item.candidates || []).length;
      // Les propositions du client sont des fiches AniList : on regarde si le catalogue les a.
      (item.candidates || []).forEach(async (c, index) => {
        try {
          const data = await find({ q: c.title, anilist: 1 });
          const hit = (data.anilist || []).find((r) => r.id === c.id);
          if (hit && hit.franchise_id && form.dataset.item === String(item.id)) {
            suggest.children[index].replaceWith(anilistCard(hit, item));
          }
        } catch (err) { /* reste une fiche AniList */ }
      });
      if (form.q.value) search(item, form.q.value, "catalog");
    }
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
    $("[data-draftbar]").hidden = draft.size === 0;
    $("[data-draft-count]").textContent = t("ap.draft").replace("{n}", draft.size);
  }

  async function save(goNext) {
    const next = goNext && current() ? nextAfter(current()) : null;
    actionStatus.hidden = true;
    let done = 0;
    try {
      for (const [itemId, change] of [...draft]) {
        await A.send(root, clientId, change.action, change.data);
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

  item$("[data-search]").addEventListener("submit", (event) => {
    event.preventDefault();
    const item = current();
    const text = event.target.q.value.trim();
    if (item && text) search(item, text, event.target.where.value);
  });
  item$("[data-search]").addEventListener("change", (event) => {
    if (event.target.name === "where") event.target.form.requestSubmit();
  });
  $("[data-save]").addEventListener("click", () => save(false));
  $("[data-save-next]").addEventListener("click", () => save(true));
  $("[data-discard]").addEventListener("click", () => { draft.clear(); renderDraft(); route(false); });
  item$("[data-undo]").addEventListener("click", () => {
    const item = current();
    if (item) { draft.delete(item.id); renderDraft(); renderHead(item); }
  });
  item$("[data-ignore]").addEventListener("click", () => {
    const item = current();
    if (item) choose(item, "library.ignore", { item_id: item.id }, t("ap.ignored"));
  });
  item$("[data-manual]").addEventListener("submit", (event) => {
    event.preventDefault();
    const item = current();
    const raw = event.target.anilist.value.trim().replace(/^.*anilist\.co\/anime\/(\d+).*$/, "$1");
    const id = parseInt(raw, 10);
    if (item && id > 0) {
      choose(item, "library.choose", { item_id: item.id, anilist_id: id }, t("ap.anilist_id").replace("{n}", id));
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
    [...draft.keys()].forEach((id) => {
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
