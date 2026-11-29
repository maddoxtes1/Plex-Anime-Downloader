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
  if (!A || !dialog || !opener) return;
  const t = A.t;
  const form = dialog.querySelector("form");
  const submit = dialog.querySelector("[data-submit]");
  const status = dialog.querySelector("[data-status]");
  const seriesId = parseInt(dialog.dataset.seriesId, 10);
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
        out.push({ season_id: parseInt(pick.dataset.seasonPick, 10), lang: box.dataset.lang,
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
    const mine = (state.raw.watchlist || []).filter((w) => w.series_id === seriesId);
    dialog.querySelectorAll(".add-season").forEach((section) => {
      const seasonId = parseInt(section.dataset.season, 10);
      const rows = mine.filter((w) => w.season_id === seasonId || w.season_id === null);
      const line = section.querySelector("[data-existing]");
      line.hidden = rows.length === 0;
      line.textContent = rows.length ? t("add.already").replace("{what}", rows.map((w) =>
        `${w.lang.toUpperCase()} (${t(w.mode === "auto" ? "add.mode_auto_short" : "add.mode_once_short")})`).join(", ")) : "";
    });
  }

  opener.hidden = false;
  opener.addEventListener("click", () => {
    status.hidden = true;
    // Une seule saison : cochée d'office. Une seule langue dans une saison : cochée d'office.
    const picks = dialog.querySelectorAll("[data-season-pick]");
    if (picks.length === 1) picks[0].checked = true;
    dialog.querySelectorAll(".add-season").forEach((section) => {
      const langs = section.querySelectorAll("[data-lang]");
      if (langs.length === 1) langs[0].checked = true;
    });
    update();
    dialog.showModal();
    if (window.PadClientState) window.PadClientState.get().then(showExisting);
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
          series_id: seriesId, season_id: choice.season_id, lang: choice.lang, mode: choice.mode,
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
