/* Reconnaissance, page d'un anime : mode brouillon.
   Les choix (œuvre, ID, plages, décalage, état, variante, annuler) ne partent pas tout de suite :
   ils s'ajoutent à une liste, la page ne bouge pas. « Sauvegarder » les envoie dans l'ordre.
   Quitter la page avec des changements en attente demande d'abord. La recherche AniList, elle,
   reste immédiate (elle ne change rien). */
(function () {
  "use strict";

  const bar = document.querySelector("[data-draftbar]");
  if (!bar) return;

  let messages = {};
  try { messages = JSON.parse(document.getElementById("i18n").textContent || "{}"); } catch (e) { messages = {}; }
  const t = (key, vars) => Object.entries(vars || {}).reduce(
    (text, [name, value]) => text.split("{" + name + "}").join(String(value)), messages[key] || key);

  const STATES = ["pending", "unknown", "ignored"];
  const OPEN_KEY = "pad.rc_open:" + location.pathname;
  let queue = [];
  let seq = 0;
  let leaving = false;

  const $ = (sel) => bar.querySelector(sel);
  const count = $("[data-draft-count]");
  const items = $("[data-draft-items]");
  const details = $("[data-draft-details]");
  const status = $("[data-draft-status]");
  const discard = $("[data-draft-discard]");
  const saveButtons = bar.querySelectorAll("[data-draft-go]");

  function seasonLabel(li) {
    const page = li && li.closest(".rc-page");
    const name = li ? (li.querySelector(".rc-site strong") || {}).textContent || "" : "";
    const pageName = page ? (page.querySelector(".rc-title") || {}).textContent || "" : "";
    return [pageName.trim(), name.trim()].filter(Boolean).join(" · ");
  }

  function describe(form, data, submitter) {
    const action = data.get("action") || "undo";
    switch (action) {
      case "choose":
        return "→ " + ((form.querySelector(".rc-cand-title") || {}).textContent || data.get("media_id")).trim();
      case "manual":
        return "→ AniList " + (data.get("manual_id") || "").trim();
      case "add_part": {
        const select = form.querySelector("select[name=part_media]");
        const picked = (data.get("part_manual") || "").trim() ||
          (select && select.selectedIndex > 0 ? select.options[select.selectedIndex].text : "?");
        return t("rcd.part", { from: data.get("part_from"), to: data.get("part_to"), work: picked });
      }
      case "clear_parts": return t("rcd.clear_parts");
      case "offset": return t("rcd.offset", { n: data.get("offset") || 0 });
      case "variant": return t("rcd.variant", { label: (data.get("variant_label") || "").trim() });
      case "undo": return t("rcd.undo");
      default: return ((submitter || form.querySelector("button")) || {}).textContent.trim() || action;
    }
  }

  // Un formulaire de l'éditeur : gardé dans la liste au lieu d'être envoyé.
  document.addEventListener("submit", (event) => {
    const form = event.target.closest && event.target.closest("form[data-draft]");
    if (!form) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    const data = new FormData(form, event.submitter || undefined);
    const li = form.closest("li.rc-season");
    const season = li ? li.dataset.season : "";
    const action = data.get("action") || "undo";
    // Un nouveau choix d'œuvre (ou d'état) remplace le précédent pour la même saison.
    const group = ["choose", "manual"].includes(action) ? ["choose", "manual"] : STATES.includes(action) ? STATES : null;
    if (group) queue = queue.filter((q) => !(q.season === season && group.includes(q.action)));
    // getAttribute : form.action serait le champ caché <input name="action">.
    queue.push({ id: ++seq, season, action, url: form.getAttribute("action"), data: [...data.entries()],
                 media: data.get("media_id"), desc: describe(form, data, event.submitter), where: seasonLabel(li) });
    status.hidden = true;
    render();
  }, true);

  function render() {
    const n = queue.length;
    count.textContent = n ? t("rcd.count", { n }) : t("rcd.none");
    bar.classList.toggle("dirty", n > 0);
    details.hidden = !n;
    discard.hidden = !n;
    items.replaceChildren(...queue.map((q) => {
      const li = document.createElement("li");
      const text = document.createElement("span");
      text.textContent = (q.where ? q.where + " : " : "") + q.desc;
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "link-button";
      remove.dataset.draftRemove = String(q.id);
      remove.textContent = t("rcd.remove");
      li.append(text, " ", remove);
      return li;
    }));
    // Sur chaque saison touchée : un badge « en attente » et le candidat choisi en surbrillance.
    document.querySelectorAll(".rc-draft-badge").forEach((b) => b.remove());
    document.querySelectorAll(".rc-cand.is-pick").forEach((c) => c.classList.remove("is-pick"));
    document.querySelectorAll("li.rc-season.has-draft").forEach((li) => li.classList.remove("has-draft"));
    const bySeason = {};
    queue.forEach((q) => { if (q.season) (bySeason[q.season] = bySeason[q.season] || []).push(q); });
    Object.entries(bySeason).forEach(([season, list]) => {
      const li = document.querySelector(`li.rc-season[data-season="${season}"]`);
      if (!li) return;
      li.classList.add("has-draft");
      const row = li.querySelector(".rc-row");
      const badge = document.createElement("span");
      badge.className = "rc-draft-badge";
      badge.textContent = list[list.length - 1].desc;
      badge.title = t("rcd.pending_badge");
      const state = row && row.querySelector(".rc-state");
      if (state) row.insertBefore(badge, state);
      const pick = list.filter((q) => q.action === "choose").pop();
      if (pick) {
        li.querySelectorAll(".rc-cand").forEach((card) => {
          const input = card.querySelector("input[name=media_id]");
          card.classList.toggle("is-pick", Boolean(input && input.value === pick.media));
        });
      }
    });
  }

  bar.addEventListener("click", (event) => {
    const remove = event.target.closest("[data-draft-remove]");
    if (remove) {
      queue = queue.filter((q) => String(q.id) !== remove.dataset.draftRemove);
      render();
    }
  });
  discard.addEventListener("click", () => { queue = []; status.hidden = true; render(); });

  // L'éditeur remplacé par une recherche : on remet les marques du brouillon.
  document.body.addEventListener("htmx:afterSwap", render);

  function rememberOpen() {
    const open = [...document.querySelectorAll("li.rc-season[data-season] > details[open]")]
      .map((d) => "s" + d.parentElement.dataset.season)
      .concat([...document.querySelectorAll(".rc-page[id] > details.rc-fold")]
        .map((d) => (d.open ? "p+" : "p-") + d.parentElement.id));
    try { sessionStorage.setItem(OPEN_KEY, JSON.stringify(open)); } catch (e) { /* stockage plein */ }
  }

  function restoreOpen() {
    let saved;
    try { saved = JSON.parse(sessionStorage.getItem(OPEN_KEY) || "null"); sessionStorage.removeItem(OPEN_KEY); } catch (e) { saved = null; }
    if (!saved) return;
    saved.forEach((key) => {
      if (key.startsWith("s")) {
        const d = document.querySelector(`li.rc-season[data-season="${key.slice(1)}"] > details`);
        if (d) d.open = true;
      } else {
        const d = document.querySelector(`#${CSS.escape(key.slice(2))} > details.rc-fold`);
        if (d) d.open = key[1] === "+";
      }
    });
  }

  async function save() {
    if (!queue.length) return true;
    saveButtons.forEach((b) => { b.disabled = true; });
    status.hidden = false;
    status.className = "small";
    status.textContent = t("rcd.saving");
    const failed = [];
    for (const q of queue) {
      const body = new URLSearchParams();
      q.data.forEach(([key, value]) => body.append(key, value));
      try {
        const response = await fetch(q.url, { method: "POST", body, credentials: "same-origin",
                                                headers: { "X-Draft": "1", "X-Requested-With": "fetch" } });
        if (!response.ok) failed.push(q);
      } catch (e) {
        failed.push(q);
      }
    }
    queue = failed;
    render();
    saveButtons.forEach((b) => { b.disabled = false; });
    if (failed.length) {
      status.className = "small alert error";
      status.textContent = t("rcd.failed", { n: failed.length });
      return false;
    }
    status.className = "small alert ok";
    status.textContent = t("rcd.saved");
    return true;
  }

  function go(url) {
    leaving = true;
    if (url) location.href = url; else { rememberOpen(); location.reload(); }
  }

  saveButtons.forEach((button) => button.addEventListener("click", async () => {
    const target = button.dataset.draftGo || "";
    if (await save()) go(target);
  }));

  // Quitter avec des changements en attente : on demande.
  const dialog = document.querySelector("[data-leave-dialog]");
  let pendingHref = null;
  document.addEventListener("click", (event) => {
    const link = event.target.closest && event.target.closest("a[href]");
    if (!link || !queue.length || link.target === "_blank" || link.getAttribute("href").startsWith("#")) return;
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.button !== 0) return;
    event.preventDefault();
    pendingHref = link.href;
    dialog.querySelector("[data-leave-count]").textContent = t("rcd.leave_text", { n: queue.length });
    dialog.showModal();
  });
  if (dialog) {
    dialog.addEventListener("click", async (event) => {
      const choice = event.target.closest("[data-leave]");
      if (!choice) return;
      const what = choice.dataset.leave;
      if (what === "stay") { dialog.close(); return; }
      if (what === "save" && !(await save())) { dialog.close(); return; }
      dialog.close();
      go(pendingHref);
    });
  }
  window.addEventListener("beforeunload", (event) => {
    if (queue.length && !leaving) {
      event.preventDefault();
      event.returnValue = "";
    }
  });

  restoreOpen();
  render();
})();
