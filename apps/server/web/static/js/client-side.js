/*
 * Barre de gauche des pages d'un client : cache ce que je n'ai pas le droit de voir (d'après la
 * copie chiffrée) et compte ce qui attend une approbation (dossiers de bibliothèque à relier).
 */
(function () {
  "use strict";

  // Ce script est dans la page, avant client-state.js (en bas de base.html) : il attend que tous
  // les scripts soient chargés, sinon PadClientState n'existe pas encore et rien ne s'affiche.
  // (Un script « defer » tourne quand readyState vaut déjà « interactive » : on attend PadClientState
  // lui-même, pas l'état du document. DOMContentLoaded part après tous les scripts « defer ».)
  if (window.PadClientState) {
    start();
  } else {
    document.addEventListener("DOMContentLoaded", start);
  }

  function start() {
  const S = window.PadClientState;
  const side = document.querySelector("[data-client-side]");
  if (!S || !side) return;
  const myId = parseInt(document.body.dataset.userId, 10);

  // Les entrées marquées data-need sont cachées par défaut (pas de flash) et montrées si j'ai un des
  // droits listés (« a b c » = l'un des trois). La page ouverte sans le droit est remplacée par un
  // message : le serveur ne connaît pas les permissions (elles sont dans la copie chiffrée).
  const main = document.querySelector("[data-client-main]");
  const denied = document.querySelector("[data-client-denied]");

  function apply(state) {
    const me = (state.raw.members || []).find((m) => m.user_id === myId);
    if (me) {
      // « owner » : seulement le propriétaire (Bibliothèque). Chaque droit compte pour lui seul.
      const has = (perm) => me.role === "owner" || (perm !== "owner" && Boolean(me.permissions && me.permissions[perm]));
      const can = (need) => need.split(/\s+/).some(has);
      side.querySelectorAll("[data-need]").forEach((el) => { el.hidden = !can(el.dataset.need); });
      const current = side.querySelector('[aria-current="page"][data-need]');
      if (current && main && denied) {
        const blocked = !can(current.dataset.need);
        denied.hidden = !blocked;
        Array.from(main.children).forEach((child) => { if (child !== denied) child.hidden = blocked; });
      }
    }
    const lib = state.raw.library;
    const waiting = lib ? lib.items.filter((i) => i.status === "review" || i.status === "not_found").length : 0;
    side.querySelectorAll("[data-approval-count]").forEach((el) => {
      el.hidden = !waiting;
      el.textContent = String(waiting);
    });
  }

  // Petit écran (barre en ligne qui défile) : la page ouverte est visible.
  const active = side.querySelector('[aria-current="page"]');
  const nav = side.querySelector(".client-side-nav");
  if (active && nav && nav.scrollWidth > nav.clientWidth) {
    nav.scrollLeft = active.offsetLeft - (nav.clientWidth - active.offsetWidth) / 2;
  }

  S.onChange(apply);
  S.get();
  // Le propriétaire peut changer mes droits pendant que la page est ouverte : relu toutes les 30 s.
  setInterval(() => { if (!document.hidden) S.refresh(); }, 30000);
  }
})();
