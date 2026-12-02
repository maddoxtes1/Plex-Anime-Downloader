/*
 * Popup « Ajouter à <client> » (fiche d'un anime).
 * Une ligne par saison / OAV / spécial / film : on la coche, on choisit la langue, la version
 * (originale, Kai, sans fillers…) et « tous les épisodes » ou une sélection (la ligne se déplie).
 * En haut : tout cocher d'une catégorie, une langue pour tout. En bas : « suivre » — si toutes les
 * saisons TV sont prises en entier dans une même langue, c'est « tout l'anime » (prochaines saisons
 * comprises). « Télécharger » envoie une action signée watchlist.add par ligne au client choisi.
 */
(function () {
  "use strict";

  const A = window.PadActions;
  const dialog = document.getElementById("add-dialog");
  const opener = document.querySelector("[data-open-add]");
  if (!A || !dialog) return;
  const t = A.t;
  const form = dialog.querySelector("form");
  const submit = dialog.querySelector("[data-submit]");
  const count = dialog.querySelector("[data-count]");
  const status = dialog.querySelector("[data-status]");
  const follow = dialog.querySelector("[data-follow]");
  const quickLang = dialog.querySelector("[data-quick-lang]");
  const franchiseId = parseInt(dialog.dataset.franchiseId, 10);
  const clientId = parseInt(dialog.dataset.clientId, 10);
  const title = dialog.dataset.title;
  const episodesUrl = dialog.dataset.episodesUrl;
  const rows = [...dialog.querySelectorAll("[data-row]")];

  const q = (row, selector) => row.querySelector(selector);
  const picked = (row) => q(row, "[data-pick]").checked;
  const lang = (row) => q(row, "[data-lang]").value;
  const media = (row) => parseInt((q(row, "[data-version]") || {}).value || row.dataset.row, 10);
  const original = (row) => media(row) === parseInt(row.dataset.row, 10);
  const mode = (row) => { const m = q(row, "[data-mode]:checked"); return m ? m.value : "all"; };
  const setMode = (row, value) => { const m = q(row, `[data-mode][value="${value}"]`); if (m) m.checked = true; };
  const chips = (row) => [...row.querySelectorAll("[data-ep]")];
  const chosenEpisodes = (row) => chips(row).filter((b) => b.checked).map((b) => parseInt(b.dataset.ep, 10));
  const ofKind = (kind) => rows.filter((r) => r.dataset.kind === kind);
  const main = (r) => r.dataset.variant === "0";

  /* La version choisie a ses propres langues. */
  function versionLangs(row) {
    const version = q(row, "[data-version]");
    if (!version) return;
    const langs = version.selectedOptions[0].dataset.langs.split(",").filter(Boolean);
    const shown = q(row, "[data-row-count]");
    if (shown) shown.textContent = t("add.ep_count").replace("{n}", version.selectedOptions[0].dataset.count);
    const select = q(row, "[data-lang]");
    const keep = quickLang && quickLang.value && langs.includes(quickLang.value) ? quickLang.value : select.value;
    select.replaceChildren(...langs.map((l) => {
      const option = document.createElement("option");
      option.value = l;
      option.textContent = l.toUpperCase();
      return option;
    }));
    if (langs.includes(keep)) select.value = keep;
  }

  /* Épisodes de la ligne (œuvre + langue choisies), chargés quand elle est dépliée. */
  async function loadEpisodes(row) {
    const grid = q(row, "[data-eps-grid]");
    if (!grid || q(row, "[data-eps]").hidden) return;
    const key = `${media(row)}:${lang(row)}`;
    if (grid.dataset.key === key) return;
    grid.dataset.key = key;
    grid.textContent = t("add.loading");
    try {
      const response = await fetch(`${episodesUrl}?media=${media(row)}&lang=${encodeURIComponent(lang(row))}`,
                                   { credentials: "same-origin" });
      if (!response.ok) throw new Error(String(response.status));
      const html = await response.text();
      if (grid.dataset.key !== key) return;          // changé entre-temps
      grid.innerHTML = html;
      chips(row).forEach((box) => { box.checked = mode(row) === "all"; });
    } catch (err) {
      grid.dataset.key = "";
      grid.textContent = t("error.generic");
    }
    update();
  }

  function expand(row, open) {
    const panel = q(row, "[data-eps]");
    if (!panel) return;
    panel.hidden = !open;
    q(row, "[data-expand]").setAttribute("aria-expanded", String(open));
    row.classList.toggle("open", open);
    if (open) loadEpisodes(row);
  }

  function resetEpisodes(row) {
    const grid = q(row, "[data-eps-grid]");
    if (grid) { grid.dataset.key = ""; grid.replaceChildren(); }
    loadEpisodes(row);
  }

  /* Ce qui sera envoyé : « tout l'anime » si possible, sinon une entrée par ligne. */
  function choices() {
    const chosen = rows.filter((r) => picked(r) && (mode(r) === "all" || chosenEpisodes(r).length));
    const out = [];
    const covered = new Set();
    const tv = ofKind("tv").filter(main);
    if (follow.checked && tv.length) {
      for (const l of new Set(chosen.map(lang))) {
        const whole = (r) => picked(r) && mode(r) === "all" && original(r) && lang(r) === l;
        if (!tv.every(whole)) continue;
        const all = (kinds) => {
          const list = rows.filter((r) => kinds.includes(r.dataset.kind) && main(r));
          return list.length && list.every(whole) ? list : null;
        };
        const films = all(["film"]), ova = all(["ova", "special"]);
        [...tv, ...(films || []), ...(ova || [])].forEach((r) => covered.add(r));
        out.push({ media_id: null, lang: l, mode: "auto", kind: "tv", episodes: null,
                   include_films: Boolean(films), include_ova: Boolean(ova) });
      }
    }
    chosen.filter((r) => !covered.has(r)).forEach((r) => {
      const pick = mode(r) === "pick";
      out.push({ media_id: media(r), lang: lang(r), kind: r.dataset.kind, include_films: false, include_ova: false,
                 mode: follow.checked && !pick && original(r) && r.dataset.airing === "1" ? "auto" : "once",
                 episodes: pick ? chosenEpisodes(r) : null });
    });
    return out;
  }

  function update() {
    rows.forEach((r) => r.classList.toggle("picked", picked(r)));
    dialog.querySelectorAll("[data-quick-kind]").forEach((button) => {
      const list = ofKind(button.dataset.quickKind);
      button.setAttribute("aria-pressed", String(list.length > 0 && list.every((r) => picked(r) && mode(r) === "all")));
    });
    const n = rows.filter((r) => picked(r) && (mode(r) === "all" || chosenEpisodes(r).length)).length;
    submit.disabled = choices().length === 0;
    count.textContent = n ? `(${n})` : "";
  }

  function toast(text) {
    const box = document.createElement("div");
    box.className = "toast";
    box.setAttribute("role", "status");
    box.textContent = text;
    document.body.appendChild(box);
    setTimeout(() => box.classList.add("out"), 4500);
    setTimeout(() => box.remove(), 5000);
  }

  /* Ce que le client suit déjà pour cette série (copie chiffrée, si ouverte). */
  function describe(w) {
    const what = t(w.mode === "auto" ? "add.mode_auto_short" : "add.mode_once_short");
    const eps = w.episodes && w.episodes.length ? `, ${t("add.eps_n").replace("{n}", String(w.episodes.length))}` : "";
    return `${w.lang.toUpperCase()} (${what}${eps})`;
  }
  function showExisting(state) {
    if (!state) return;
    const list = (state.raw.watchlist || []).filter((w) => w.franchise_id === franchiseId);
    rows.forEach((r) => {
      const ids = new Set([parseInt(r.dataset.row, 10),
        ...[...r.querySelectorAll("[data-version] option")].map((o) => parseInt(o.value, 10))]);
      const mine = list.filter((w) => ids.has(w.media_id));
      const line = q(r, "[data-existing]");
      line.hidden = mine.length === 0;
      line.textContent = mine.length ? t("add.already").replace("{what}", mine.map(describe).join(", ")) : "";
    });
    const whole = list.filter((w) => w.media_id === null);
    const line = dialog.querySelector("[data-existing-whole]");
    line.hidden = whole.length === 0;
    line.textContent = whole.length ? t("add.already_whole").replace("{what}", whole.map(describe).join(", ")) : "";
  }

  /* Ouvre le popup. `film` = id d'un film (clic sur sa carte) : seulement lui coché.
     Sinon : toutes les saisons TV cochées (= tout l'anime avec « suivre »). */
  function open(film) {
    status.hidden = true;
    rows.forEach((r) => {
      q(r, "[data-pick]").checked = film ? r.dataset.row === String(film) : r.dataset.kind === "tv" && main(r);
    });
    if (!film && !rows.some(picked) && rows.length === 1) q(rows[0], "[data-pick]").checked = true;
    update();
    dialog.showModal();
    const target = film && rows.find((r) => r.dataset.row === String(film));
    if (target) target.scrollIntoView({ block: "nearest" });
    if (window.PadClientState) window.PadClientState.get().then(showExisting);
  }

  if (opener) {
    opener.hidden = false;
    opener.addEventListener("click", () => open(null));
  }
  document.querySelectorAll("[data-open-film]").forEach((button) => {
    button.addEventListener("click", () => open(button.dataset.openFilm));
  });
  dialog.querySelectorAll("[data-close]").forEach((b) => b.addEventListener("click", () => dialog.close()));
  dialog.addEventListener("click", (event) => { if (event.target === dialog) dialog.close(); });   // clic à côté

  dialog.addEventListener("click", (event) => {
    const button = event.target.closest("[data-quick-kind], [data-expand], [data-eps-all], [data-eps-none]");
    if (!button) return;
    if (button.dataset.quickKind) {
      const list = ofKind(button.dataset.quickKind);
      const on = !list.every((r) => picked(r) && mode(r) === "all");
      list.forEach((r) => {
        q(r, "[data-pick]").checked = on;
        if (on) { setMode(r, "all"); chips(r).forEach((b) => { b.checked = true; }); }
      });
    } else {
      const row = button.closest("[data-row]");
      if (button.hasAttribute("data-expand")) {
        expand(row, q(row, "[data-eps]").hidden);
      } else {
        const all = button.hasAttribute("data-eps-all");
        chips(row).forEach((b) => { b.checked = all; });
        setMode(row, "pick");
        q(row, "[data-pick]").checked = true;
      }
    }
    update();
  });

  form.addEventListener("change", (event) => {
    const field = event.target;
    const row = field.closest("[data-row]");
    if (field === quickLang && quickLang.value) {
      rows.forEach((r) => {
        versionLangs(r);
        const select = q(r, "[data-lang]");
        if ([...select.options].some((o) => o.value === quickLang.value) && select.value !== quickLang.value) {
          select.value = quickLang.value;
          resetEpisodes(r);
        }
      });
    } else if (row && field.matches("[data-version]")) {
      versionLangs(row);
      resetEpisodes(row);
      q(row, "[data-pick]").checked = true;
    } else if (row && field.matches("[data-lang]")) {
      resetEpisodes(row);
      q(row, "[data-pick]").checked = true;
    } else if (row && field.matches("[data-mode]")) {
      q(row, "[data-pick]").checked = true;
      if (field.value === "pick") {
        chips(row).forEach((b) => { b.checked = false; });
        expand(row, true);
      } else {
        chips(row).forEach((b) => { b.checked = true; });
      }
    } else if (row && field.matches("[data-ep]")) {
      // Toucher un épisode : la ligne passe en « sélection » (les autres cases restent comme elles sont).
      setMode(row, "pick");
      q(row, "[data-pick]").checked = true;
    }
    update();
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const list = choices();
    if (!list.length) return;
    submit.disabled = true;
    status.hidden = true;
    let pending = false, asked = false;
    try {
      for (const choice of list) {
        const result = await A.send(dialog, clientId, "watchlist.add", {
          franchise_id: franchiseId, media_id: choice.media_id, lang: choice.lang, mode: choice.mode,
          include_films: choice.include_films, include_ova: choice.include_ova, episodes: choice.episodes,
          kind: choice.kind, title, library_folder: "",
        });
        pending = pending || Boolean(result.pending);
        asked = asked || result.info === "request.pending";
      }
      // Envoyé : le panneau se ferme, une bulle le confirme en bas de l'écran.
      toast(t(pending ? "add.sent_pending" : asked ? "add.sent_request" : "add.sent").replace("{n}", String(list.length)));
      dialog.close();
      if (window.PadClientState) setTimeout(() => window.PadClientState.refresh().then(showExisting), 1500);
      return;
    } catch (err) {
      status.className = "alert error";
      status.textContent = t(err && err.message ? err.message : "error.generic");
    } finally {
      status.hidden = !dialog.open;                  // fermé (envoyé) : la bulle a déjà tout dit
      submit.disabled = choices().length === 0;
    }
  });
})();
