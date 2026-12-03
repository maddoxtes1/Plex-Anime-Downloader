/*
 * Ce que le client choisi dans l'en-tête a déjà : épisodes téléchargés, en cours, animes suivis.
 * La liste vient de la copie chiffrée du client (seul le navigateur d'un membre peut l'ouvrir) ;
 * l'état « en cours » vient aussi du direct (ce que le client envoie pendant ses téléchargements).
 *
 * Marque les éléments [data-episode-id] (fiche d'un anime) et [data-franchise-id] (catalogue, planning).
 * window.PadClientState.get() -> Promise de l'état (ou null), utilisé par la popup « Ajouter ».
 */
(function () {
  "use strict";

  const K = window.PadKeys;
  const A = window.PadActions;
  const clientId = parseInt(document.body.dataset.clientId, 10);
  const userId = parseInt(document.body.dataset.userId, 10);
  if (!K || !A || !clientId) return;
  const t = A.t;
  const lock = document.getElementById("cstate-lock");
  const listeners = [];
  let state = null;          // { downloads: Map(episode -> Set(lang)), series: Set, followed: Set, active: Map, raw }
  let loading = null;

  const LIVE = { queued: "…", running: "⟳", waiting_links: "⏸", failed: "!" };

  function wanted() {
    // [data-client-side] : toute page d'un client (sa barre dépend des permissions de la copie).
    return document.querySelector("[data-episode-id], [data-franchise-id], #add-dialog, [data-client-page], "
                                  + "[data-requests-count], [data-client-side]") !== null;
  }

  function openSealed(sealed, boxSk) {
    const entry = sealed.keys[String(userId)];
    if (!entry) return null;
    const dataKey = window.nacl.box.open(K.b64d(entry.box), K.b64d(entry.nonce), K.b64d(sealed.eph_pk), boxSk);
    if (!dataKey) return null;
    const plain = window.nacl.secretbox.open(K.b64d(sealed.ciphertext), K.b64d(sealed.nonce), dataKey);
    return plain ? JSON.parse(new TextDecoder().decode(plain)) : null;
  }

  async function getJSON(url) {
    const response = await fetch(url, { credentials: "same-origin" });
    if (!response.ok) throw new Error("error.generic");
    return response.json();
  }

  function build(raw, live) {
    const downloads = new Map();
    (raw.downloads || []).forEach(([episode, lang]) => {
      if (!downloads.has(episode)) downloads.set(episode, new Set());
      downloads.get(episode).add(lang);
    });
    const active = new Map((raw.active || []).map(([episode, status]) => [episode, status]));
    // Le direct est plus récent que la copie (sauf « terminé », qui est dans la copie).
    (live || []).slice().reverse().forEach((job) => {
      if (job.status === "done") active.delete(job.episode_id);
      else active.set(job.episode_id, job.status);
    });
    return {
      raw, downloads, active,
      series: new Set(raw.franchises || []),
      library: new Set(raw.library_episodes || []),       // D55 : trouvés au scan des bibliothèques
      followed: new Set((raw.watchlist || []).map((w) => w.franchise_id)),
      // Suivis « nouveaux épisodes aussi » (les autres : téléchargés une fois).
      followedAuto: new Set((raw.watchlist || []).filter((w) => w.mode === "auto").map((w) => w.franchise_id)),
    };
  }

  async function load() {
    const kept = K.stored();
    if (!kept) {
      showLock();
      return null;
    }
    const [snap, live] = await Promise.all([
      getJSON(`/api/v1/clients/${clientId}/snapshot`),
      getJSON(`/api/v1/clients/${clientId}/jobs`).catch(() => ({ jobs: [] })),
    ]);
    if (!snap.snapshot) return null;
    const raw = openSealed(snap.snapshot, kept.box.secretKey);
    if (!raw) return null;
    lock.hidden = true;
    state = build(raw, live.jobs);
    decorate(document);
    listeners.forEach((fn) => fn(state));
    return state;
  }

  function refresh() {
    loading = load().catch(() => null);
    return loading;
  }

  /* --- Affichage -------------------------------------------------------------------------- */

  function decorate(root) {
    if (!state) return;
    // Demandes en attente (onglet « Demandes ») : visible seulement pour qui peut décider.
    const me = (state.raw.members || []).find((m) => m.user_id === userId);
    const pending = (state.raw.requests || []).length;
    document.querySelectorAll("[data-requests-count]").forEach((el) => {
      el.hidden = !pending || !me || !(me.role === "owner" || me.permissions.manage_queue);
      el.textContent = String(pending);
    });
    const section = document.getElementById("episodes");
    const lang = section ? section.dataset.lang : "";
    root.querySelectorAll("[data-episode-id]").forEach((card) => {
      const id = parseInt(card.dataset.episodeId, 10);
      const badge = card.querySelector("[data-episode-state]");
      const note = card.querySelector("[data-episode-note]");
      const langs = state.downloads.get(id);
      const live = state.active.get(id);
      let text = "", kind = "", label = "";
      if (langs && langs.has(lang)) {
        text = "✓"; kind = "done"; label = t("cstate.done");
      } else if (live) {
        text = LIVE[live] || "…"; kind = live; label = t("cstate.status." + live);
      } else if (langs) {
        text = "✓ " + [...langs].join("/").toUpperCase(); kind = "done";
        label = t("cstate.done_other").replace("{langs}", [...langs].join(", ").toUpperCase());
      } else if (state.library.has(id)) {
        text = "✓"; kind = "done"; label = t("cstate.in_library");
      }
      card.classList.toggle("is-done", kind === "done");
      if (badge) {
        badge.hidden = !text;
        badge.textContent = text;
        badge.className = "episode-state " + kind;
        badge.title = label;
      }
      if (note) note.textContent = label ? " · " + label : "";
    });
    root.querySelectorAll("[data-franchise-id]").forEach((card) => {
      const ids = [parseInt(card.dataset.franchiseId, 10)];
      const badge = card.querySelector("[data-series-state]");
      const follow = card.querySelector("[data-follow-state]");
      const has = ids.some((id) => state.series.has(id)), followed = ids.some((id) => state.followed.has(id));
      if (badge) {                                     // ✓ : des épisodes sont déjà sur le client
        badge.hidden = !has;
        badge.className = "poster-badge";
        badge.textContent = "✓";
        badge.title = t("cstate.series_has");
      }
      if (follow) {                                    // ↓ : suivi, sera téléchargé
        const auto = ids.some((id) => state.followedAuto.has(id));
        follow.hidden = !followed;
        follow.classList.toggle("once", followed && !auto);
        follow.title = t(auto ? "cstate.follow_auto" : "cstate.follow_once");
        follow.setAttribute("aria-label", follow.title);
      }
    });
  }

  /* --- Clés absentes : petit bandeau pour les retrouver -------------------------------------- */

  function showLock() {
    if (lock && wanted()) lock.hidden = false;
  }

  if (lock) {
    lock.querySelector("[data-cstate-unlock]").addEventListener("click", async () => {
      const error = lock.querySelector("[data-cstate-error]");
      error.hidden = true;
      try {
        await A.signingKey(lock);
        await refresh();
      } catch (e) {
        if (e.message !== "action.need_password") {
          error.textContent = t(e.message || "error.generic");
          error.hidden = false;
        }
      }
    });
    lock.querySelector("input").addEventListener("keydown", (event) => {
      if (event.key === "Enter") lock.querySelector("[data-cstate-unlock]").click();
    });
  }

  document.addEventListener("htmx:afterSwap", (event) => decorate(event.target));

  /* Menu de l'avatar : « ! n » à côté de « Gérer le client » = ce qui attend une action de ma part
     (demandes à approuver, dossiers de bibliothèque à vérifier). */
  function attention(st) {
    const me = (st.raw.members || []).find((m) => m.user_id === userId);
    const can = (perm) => Boolean(me) && (me.role === "owner" || Boolean(me.permissions[perm])
                                          || Boolean(me.permissions.manage_client));
    const requests = can("manage_queue") ? (st.raw.requests || []).length : 0;
    const folders = can("manage_client") && st.raw.library
      ? st.raw.library.items.filter((i) => i.status === "review" || i.status === "not_found").length : 0;
    const n = requests + folders;
    document.querySelectorAll("[data-attention]").forEach((el) => {
      el.hidden = !n;
      el.textContent = "! " + n;
      el.title = t("nav.count_todo").replace("{r}", requests).replace("{f}", folders);
    });
    const dot = document.querySelector("[data-avatar-dot]");
    if (dot && n) dot.hidden = false;
  }
  listeners.push(attention);

  window.PadClientState = {
    get: () => loading || refresh(),
    refresh,
    onChange: (fn) => listeners.push(fn),
  };

  if (wanted()) {
    refresh();
    // Tant que des épisodes sont en cours, on rafraîchit de temps en temps.
    setInterval(() => {
      if (state && state.active.size && !document.hidden) refresh();
    }, 20000);
  }
})();
