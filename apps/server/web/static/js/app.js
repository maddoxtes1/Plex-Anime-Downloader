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
