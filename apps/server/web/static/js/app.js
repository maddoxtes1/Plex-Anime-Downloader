/* Petits comportements communs à toutes les pages (pas de JS inline : CSP stricte). */
(function () {
  "use strict";

  document.documentElement.classList.add("js");

  // Chargement : barre fine en haut de l'écran (et résultats grisés) pendant une requête HTMX ou un
  // changement de page. Les rafraîchissements automatiques (« every 3s ») ne la montrent pas.
  const counted = new WeakSet();
  let pending = 0;
  const busy = (on) => {
    pending = Math.max(0, pending + (on ? 1 : -1));
    document.documentElement.classList.toggle("is-loading", pending > 0);
  };
  document.addEventListener("htmx:beforeRequest", (event) => {
    if (/every/.test(event.detail.elt.getAttribute("hx-trigger") || "")) return;
    counted.add(event.detail.xhr);
    busy(true);
  });
  document.addEventListener("htmx:afterRequest", (event) => {
    if (counted.has(event.detail.xhr)) { counted.delete(event.detail.xhr); busy(false); }
  });
  document.addEventListener("click", (event) => {
    const link = event.target.closest && event.target.closest("a[href]");
    if (!link || event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey
        || link.target || link.hasAttribute("download") || link.hasAttribute("hx-get")) return;
    const url = new URL(link.href, location.href);
    if (url.origin !== location.origin || (url.pathname === location.pathname && url.search === location.search)) return;
    pending = 0;
    busy(true);                                       // la page suivante remplace celle-ci
  });
  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!event.defaultPrevented && !form.hasAttribute("hx-get") && !form.hasAttribute("hx-post")
        && (form.getAttribute("method") || "get").toLowerCase() !== "dialog") busy(true);
  });
  window.addEventListener("pageshow", () => { pending = 0; document.documentElement.classList.remove("is-loading"); });

  // Formulaires à confirmer (supprimer, révoquer…) : <form data-confirm="Question ?">.
  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (form.matches && form.matches("form[data-confirm]") && !window.confirm(form.dataset.confirm)) {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }, true);

  // Barre du haut.
  document.addEventListener("click", (event) => {
    // Menu du compte (avatar) : se ferme d'un clic à côté.
    const menu = document.querySelector("[data-user-menu][open]");
    if (menu && !menu.contains(event.target)) menu.open = false;
  });
  document.addEventListener("keydown", (event) => {
    const menu = document.querySelector("[data-user-menu][open]");
    if (event.key === "Escape" && menu) {
      menu.open = false;
      menu.querySelector("summary").focus();
    }
  });

  // Catalogue (petit écran) : bouton « Filtres » qui ouvre la colonne des tags.
  document.addEventListener("click", (event) => {
    const toggle = event.target.closest && event.target.closest(".filters-toggle");
    if (!toggle) return;
    const tags = document.getElementById(toggle.getAttribute("aria-controls"));
    toggle.setAttribute("aria-expanded", String(tags.classList.toggle("open")));
  });

  // Catalogue : nombre de tags actifs sur le bouton « Filtres ».
  function countTags() {
    const form = document.getElementById("browse");
    const badge = form && form.querySelector("[data-active-count]");
    if (!badge) return;
    const n = form.querySelectorAll(".browse-tags input:checked:not([data-blur-toggle])").length;
    badge.hidden = !n;
    badge.textContent = String(n);
  }
  countTags();
  document.addEventListener("change", countTags);

  // Affiches 18+ floutées par défaut ; l'interrupteur est gardé dans ce navigateur.
  const BLUR_KEY = "pad.blur_adult";
  function applyBlur() {
    const off = localStorage.getItem(BLUR_KEY) === "0";
    document.documentElement.classList.toggle("no-blur", off);
    document.querySelectorAll("[data-blur-toggle]").forEach((box) => { box.checked = !off; });
  }
  applyBlur();
  document.addEventListener("change", (event) => {
    if (!event.target.matches || !event.target.matches("[data-blur-toggle]")) return;
    event.stopPropagation();                      // pas un tag : ne recharge pas les résultats
    localStorage.setItem(BLUR_KEY, event.target.checked ? "1" : "0");
    applyBlur();
  }, true);

  // Catalogue : adresse propre (pas de « q= » vide ni de tri par défaut) et menu du haut à jour.
  document.addEventListener("htmx:configRequest", (event) => {
    if (!event.detail.elt || !event.detail.elt.closest || !event.detail.elt.closest("#browse")) return;
    const params = event.detail.parameters;
    const drop = (key, value) => {
      if (params instanceof FormData) {
        if (params.get(key) === value) params.delete(key);
      } else if (params[key] === value) delete params[key];
    };
    drop("q", ""); drop("sort", "title"); drop("view", "catalogue");
  });
  document.addEventListener("htmx:afterSwap", (event) => {
    const results = event.target.id === "browse-results" ? event.target : null;
    if (!results) return;
    const planning = results.dataset.view === "planning";
    document.querySelectorAll("#main-nav a").forEach((a) => {
      const url = new URL(a.href, location.href);
      if (url.pathname !== "/catalogue") return;
      const isPlanning = url.searchParams.get("view") === "planning";
      if (isPlanning === planning) a.setAttribute("aria-current", "page");
      else a.removeAttribute("aria-current");
    });
    document.title = document.title.replace(/^[^·]+/, (planning ? "Planning" : "Catalogue") + " ");
  });

  // Un <select data-autosubmit> (ou un bouton radio data-autosubmit-radio) envoie son formulaire.
  document.addEventListener("change", (event) => {
    const el = event.target;
    if (el.matches && el.matches("select[data-autosubmit], input[data-autosubmit-radio]") && el.form) el.form.requestSubmit();
  });

  // Image morte (ex. vieille vignette Crunchyroll) : on affiche l'image de secours.
  document.addEventListener("error", (event) => {
    const img = event.target;
    if (img.tagName === "IMG" && img.dataset.fallback && img.src !== img.dataset.fallback) {
      img.src = img.dataset.fallback;
      img.classList.add("thumb-fallback");
    }
  }, true);

  // Heures écrites en UTC par le serveur -> heure locale du navigateur.
  function localTimes(root) {
    root.querySelectorAll("time[data-local-time]").forEach((el) => {
      const date = new Date(el.getAttribute("datetime"));
      if (!isNaN(date)) el.textContent = date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    });
  }
  localTimes(document);
  document.addEventListener("htmx:afterSwap", (event) => localTimes(event.target));

  // Planning : amener la colonne du jour à l'écran (aussi après un changement de vue / de tags).
  // (défilement horizontal seulement : la page ne doit pas descendre)
  function showToday(root) {
    const today = root.querySelector(".week .day.today");
    if (!today) return;
    const week = today.parentElement;
    if (week.scrollWidth > week.clientWidth) week.scrollLeft = today.offsetLeft - week.offsetLeft;
  }
  showToday(document);
  document.addEventListener("htmx:afterSwap", (event) => showToday(event.target));

  // Formulaire à confirmer (pas de JS inline à cause de la CSP).
  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (form.dataset && form.dataset.confirm && !window.confirm(form.dataset.confirm)) event.preventDefault();
  }, true);

  // Déconnexion : on oublie aussi les clés gardées dans l'onglet.
  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (form.action && form.action.endsWith("/logout")) sessionStorage.removeItem("pad.keys");
  });

  // Anime 18+ : « J'ai 18 ans ou plus » ouvre la page (retenu jusqu'à la fermeture du navigateur) ;
  // « Non » ramène au catalogue (simple lien).
  const ADULT_KEY = "pad.adult_ok";
  const gate = document.querySelector("[data-adult-gate]");
  if (gate) {
    const open = () => { gate.remove(); document.body.classList.remove("adult-page"); };
    if (sessionStorage.getItem(ADULT_KEY) === "1") open();
    else {
      const yes = gate.querySelector("[data-adult-yes]");
      yes.addEventListener("click", () => { sessionStorage.setItem(ADULT_KEY, "1"); open(); });
      yes.focus();
    }
  }
})();
