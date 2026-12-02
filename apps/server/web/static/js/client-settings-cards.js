/*
 * Paramètres d'un client en cartes : la vue d'ensemble montre un résumé de chaque partie
 * (téléchargements, bibliothèques, nommage, membres) ; un clic ouvre la partie (#downloads…).
 * Les formulaires eux-mêmes restent ceux de client-settings.js et client-members.js.
 */
(function () {
  "use strict";

  const root = document.querySelector("[data-st-root]");
  if (!root) return;
  const A = window.PadActions, S = window.PadClientState;
  const t = A ? A.t : (k) => k;
  const PANELS = ["downloads", "libraries", "naming", "members"];
  const title = root.querySelector("[data-st-title]");
  const back = root.querySelector("[data-st-back]");

  function route() {
    const panel = PANELS.includes(location.hash.slice(1)) ? location.hash.slice(1) : null;
    root.dataset.show = panel || "";
    root.querySelector("[data-st-overview]").hidden = Boolean(panel);
    back.hidden = !panel;
    title.textContent = panel ? t("st." + panel) : title.dataset.default;
    root.querySelectorAll("[data-panel]").forEach((el) => { el.hidden = el.dataset.panel !== panel; });
  }

  back.addEventListener("click", (event) => { event.preventDefault(); location.hash = ""; });
  window.addEventListener("hashchange", () => { route(); window.scrollTo(0, 0); });
  route();

  function sum(key, text) {
    const el = root.querySelector(`[data-sum="${key}"]`);
    if (el) el.textContent = text;
  }

  function summarize(state) {
    const c = state.raw.config;
    if (c) {
      const when = c.schedule && c.schedule.enabled ? `${c.schedule.start}–${c.schedule.end}` : t("st.sum.always");
      sum("downloads", t("st.sum.downloads").replace("{n}", c.max_parallel_downloads).replace("{when}", when));
      const libs = c.libraries || [];
      sum("libraries", libs.length
        ? t("st.sum.libraries").replace("{n}", libs.length).replace("{names}", libs.map((l) => l.name).join(", "))
        : t("st.sum.no_library"));
      sum("naming", `${c.default_folder_format} / ${c.default_file_format}`);
    }
    sum("members", t("st.sum.members").replace("{n}", (state.raw.members || []).length)
      .replace("{k}", (state.raw.invites || []).length));
  }

  if (S) {
    S.onChange(summarize);
    S.get().then((state) => {
      if (!state) PANELS.forEach((key) => sum(key, t("st.locked")));
    });
  }
})();
