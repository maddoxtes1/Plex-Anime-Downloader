/* Petits comportements communs à toutes les pages (pas de JS inline : CSP stricte). */
(function () {
  "use strict";

  document.documentElement.classList.add("js");

  // Bouton ☰ (petit écran) : ouvre / ferme le menu.
  document.addEventListener("click", (event) => {
    const toggle = event.target.closest && event.target.closest(".nav-toggle");
    if (!toggle) return;
    const nav = document.getElementById(toggle.getAttribute("aria-controls"));
    const open = nav.classList.toggle("open");
    toggle.setAttribute("aria-expanded", String(open));
  });

  // Un <select data-autosubmit> envoie son formulaire dès qu'on change la valeur.
  document.addEventListener("change", (event) => {
    const el = event.target;
    if (el.matches && el.matches("select[data-autosubmit]") && el.form) el.form.requestSubmit();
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

  // Planning : amener la colonne du jour à l'écran.
  // (défilement horizontal seulement : la page ne doit pas descendre)
  const today = document.querySelector(".week .day.today");
  if (today) {
    const week = today.parentElement;
    if (week.scrollWidth > week.clientWidth) week.scrollLeft = today.offsetLeft - week.offsetLeft;
  }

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
})();
