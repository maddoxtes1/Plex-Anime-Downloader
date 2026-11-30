/*
 * Popup « Ajouter à <client> » (fiche d'un anime).
 * On coche les saisons, puis pour chacune les langues, et « suivre les nouveaux épisodes » seulement
 * si la saison est au planning. « Télécharger » envoie une action signée watchlist.add par saison et
 * par langue au client choisi dans l'en-tête.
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
  const status = dialog.querySelector("[data-status]");
  const franchiseId = parseInt(dialog.dataset.franchiseId, 10);
  const clientId = parseInt(dialog.dataset.clientId, 10);
  const title = dialog.dataset.title;

  function block(seasonId) {
    return dialog.querySelector(`.add-season[data-season="${seasonId}"]`);
  }

  function choices() {
    const out = [];
    dialog.querySelectorAll("[data-season-pick]:checked").forEach((pick) => {
      const section = block(pick.dataset.seasonPick);
      const auto = section.querySelector("[data-auto]");
      section.querySelectorAll("[data-lang]:checked").forEach((box) => {
        const whole = pick.dataset.seasonPick === "all";        // tout l'anime (franchise)
        const include = (name) => Boolean(section.querySelector(`[data-include="${name}"]:checked`));
        out.push({ media_id: whole ? null : parseInt(pick.dataset.seasonPick, 10), lang: box.dataset.lang,
                   include_films: whole && include("films"), include_ova: whole && include("ova"),
                   mode: auto && auto.checked ? "auto" : "once", kind: section.dataset.kind || "tv" });
      });
    });
    return out;
  }

  function update() {
    dialog.querySelectorAll("[data-season-pick]").forEach((pick) => {
      block(pick.dataset.seasonPick).hidden = !pick.checked;
    });
    submit.disabled = choices().length === 0;
  }

  /* Ce que le client suit déjà pour cette série (copie chiffrée, si ouverte). */
  function showExisting(state) {
    if (!state) return;
    dialog.querySelectorAll(".add-season").forEach((section) => {
      const mediaId = section.dataset.season === "all" ? null : parseInt(section.dataset.season, 10);
      const rows = (state.raw.watchlist || []).filter((w) => w.franchise_id === franchiseId
        && (w.media_id === mediaId || w.media_id === null));
      const line = section.querySelector("[data-existing]");
      line.hidden = rows.length === 0;
      line.textContent = rows.length ? t("add.already").replace("{what}", rows.map((w) =>
        `${w.lang.toUpperCase()} (${w.media_id === null ? t("add.whole_short") + ", " : ""}`
        + `${t(w.mode === "auto" ? "add.mode_auto_short" : "add.mode_once_short")})`).join(", ")) : "";
    });
  }

  /* Ouvre le popup. `film` = id d'une saison « film » : seulement ce film (clic sur sa carte).
     Sinon : les saisons / OAV / spéciaux (les films ont leurs cartes), ou tout s'il n'y a que des films. */
  const picksBox = dialog.querySelector("[data-season-picks]");
  const subtitle = dialog.querySelector("[data-add-subtitle]");
  function open(film) {
    status.hidden = true;
    const all = [...dialog.querySelectorAll("[data-season-pick]")];
    const series = all.filter((p) => p.closest("[data-pick-kind]").dataset.pickKind !== "film");
    const shown = film ? all.filter((p) => p.dataset.seasonPick === String(film)) : (series.length ? series : all);
    const whole = all.find((p) => p.dataset.seasonPick === "all");
    all.forEach((pick) => {
      pick.closest("[data-pick-kind]").hidden = !shown.includes(pick);
      if (!shown.includes(pick)) pick.checked = false;
    });
    if (film) shown.forEach((pick) => { pick.checked = true; });
    else if (shown.length === 1) shown[0].checked = true;          // une seule saison : cochée d'office
    else if (whole && !shown.some((p) => p.checked)) whole.checked = true;   // par défaut : tout l'anime
    picksBox.hidden = Boolean(film);
    const section = film && block(film);
    subtitle.textContent = section ? `${title} · ${section.querySelector("h3").textContent}` : title;
    dialog.querySelectorAll(".add-season").forEach((s) => {
      const langs = s.querySelectorAll("[data-lang]");
      if (langs.length === 1) langs[0].checked = true;            // une seule langue : cochée d'office
    });
    update();
    dialog.showModal();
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
  form.addEventListener("change", update);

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
          include_films: choice.include_films, include_ova: choice.include_ova,
          kind: choice.kind, title, library_folder: "",
        });
        pending = pending || Boolean(result.pending);
        asked = asked || result.info === "request.pending";
      }
      status.className = "alert ok";
      status.textContent = t(pending ? "add.sent_pending" : asked ? "add.sent_request" : "add.sent")
        .replace("{n}", String(list.length));
      if (window.PadClientState) setTimeout(() => window.PadClientState.refresh().then(showExisting), 1500);
    } catch (err) {
      status.className = "alert error";
      status.textContent = t(err && err.message ? err.message : "error.generic");
    } finally {
      status.hidden = false;
      submit.disabled = choices().length === 0;
    }
  });
})();
