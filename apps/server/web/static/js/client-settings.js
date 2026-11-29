/*
 * Réglages d'un client (phase 8, D14 / D16 / D20).
 * 1. Le navigateur récupère la copie chiffrée du client et l'ouvre avec la clé X25519 de l'utilisateur
 *    (le serveur ne peut pas la lire).
 * 2. Il affiche la config, avec un aperçu du nommage calculé ici.
 * 3. « Enregistrer » signe l'action config.set ; c'est le CLIENT qui valide et applique.
 */
(function () {
  "use strict";

  const K = window.PadKeys;
  const A = window.PadActions;
  const root = document.getElementById("cs");
  if (!root || !K || !A) return;
  const t = A.t;
  const clientId = parseInt(root.dataset.clientId, 10);
  const userId = parseInt(document.body.dataset.userId, 10);
  const form = document.getElementById("cs-form");
  const statusEl = document.getElementById("cs-status");
  const saveStatus = document.getElementById("cs-save-status");
  const libsEl = document.getElementById("cs-libs");
  const tpl = document.getElementById("cs-lib-tpl");
  const passwordBox = root.querySelector("[data-password]");
  const OVA_SEASON = JSON.parse(root.dataset.ovaSeason);   // formats par défaut (D53, naming.py)
  const OVA_SERIES = JSON.parse(root.dataset.ovaSeries);
  const FILM = JSON.parse(root.dataset.film);
  const CATEGORIES = ["tv", "ova", "film"];
  let baseVersion = null;

  function status(key, kind) {
    statusEl.hidden = false;
    statusEl.className = "alert " + (kind || "");
    statusEl.textContent = t(key);
  }

  /* --- Ouverture de la copie chiffrée -------------------------------------------------------- */

  function boxSecretKey() {
    const kept = K.stored();
    return kept ? kept.box.secretKey : null;
  }

  function openSealed(sealed, boxSk) {
    const entry = sealed.keys[String(userId)];
    if (!entry) throw new Error("cs.not_recipient");
    const dataKey = window.nacl.box.open(K.b64d(entry.box), K.b64d(entry.nonce), K.b64d(sealed.eph_pk), boxSk);
    if (!dataKey) throw new Error("cs.decrypt_failed");
    const plain = window.nacl.secretbox.open(K.b64d(sealed.ciphertext), K.b64d(sealed.nonce), dataKey);
    if (!plain) throw new Error("cs.decrypt_failed");
    return JSON.parse(new TextDecoder().decode(plain));
  }

  async function load() {
    let response;
    try {
      response = await fetch(`/api/v1/clients/${clientId}/snapshot`, { credentials: "same-origin" });
    } catch (e) {
      status("error.generic", "error");
      return;
    }
    const data = await response.json().catch(() => ({}));
    if (!response.ok) { status(data.error || "error.generic", "error"); return; }
    if (!data.snapshot) { status(data.online ? "cs.waiting" : "cs.no_snapshot", "warn"); return; }
    const boxSk = boxSecretKey();
    if (!boxSk) {
      passwordBox.hidden = false;
      status("cs.need_password", "warn");
      return;
    }
    let state;
    try {
      state = openSealed(data.snapshot, boxSk);
    } catch (e) {
      status(e.message || "cs.decrypt_failed", "error");
      return;
    }
    passwordBox.hidden = true;
    fill(state);
    status(data.online ? "cs.online" : "cs.offline", data.online ? "ok" : "warn");
  }

  document.getElementById("cs-unlock").addEventListener("click", async () => {
    try {
      await A.signingKey(root);          // dérive et garde les clés de l'onglet (signature + chiffrement)
      await load();
    } catch (e) {
      status(e.message || "error.generic", "error");
    }
  });

  /* --- Aperçu du nommage (même règles que apps/shared/naming.py) ----------------------------------- */

  const VARIABLES = ["series", "season", "episode", "lang", "episode_title", "year", "source", "part", "title"];
  const NUMERIC = ["season", "episode", "year"];
  const TOKEN = /\{([a-z_]+)(?::0?([1-4]))?\}/g;
  const FORBIDDEN = /[<>:"/\\|?*\x00-\x1f\x7f]/g;
  const SEPARATORS = " _-.";
  const EMPTY = "\u0000";
  const EXAMPLE = { series: "Fool Night", season: 1, episode: 5, lang: "vf",
                    episode_title: "Le marché des fleurs", year: 2024, source: "anime-sama", part: "", title: "Fool Night" };
  const EXAMPLE_OVA = Object.assign({}, EXAMPLE, { episode: 2, part: "OAV 1", title: "Fool Night: Recollection",
                                                   episode_title: "Souvenirs" });
  const EXAMPLE_FILM = Object.assign({}, EXAMPLE, { episode: 1, part: "Film 1", title: "Fool Night: The Movie",
                                                    episode_title: "", year: 2025 });

  function checkFormat(fmt, kind) {
    if (!fmt || !fmt.trim()) return "naming.empty";
    if (fmt.includes("\\")) return "naming.backslash";
    if ((kind === "file" || kind === "film_file") && fmt.includes("/")) return "naming.slash_in_file";
    if (fmt.startsWith("/")) return "naming.absolute";
    let hasEpisode = false;
    for (const m of fmt.matchAll(TOKEN)) {
      if (!VARIABLES.includes(m[1])) return "naming.unknown_variable";
      if (m[2] && !NUMERIC.includes(m[1])) return "naming.padding_on_text";
      if (m[1] === "episode") hasEpisode = true;
    }
    const literal = fmt.replace(TOKEN, "");
    if (/[{}]/.test(literal)) return "naming.bad_brace";
    if (/[<>:"\\|?*\x00-\x1f\x7f]/.test(literal)) return "naming.forbidden_char";
    if (fmt.split("/").some((s) => ["", ".", ".."].includes(s.trim()))) return "naming.bad_segment";
    if (kind === "file" && !hasEpisode) return "naming.file_needs_episode";
    return null;
  }

  function render(fmt, example) {
    const out = fmt.replace(TOKEN, (_, name, pad) => {
      const value = (example || EXAMPLE)[name];
      if (value === undefined || value === null || value === "") return EMPTY;
      if (NUMERIC.includes(name)) return pad ? String(value).padStart(parseInt(pad, 10), "0") : String(value);
      return String(value).replace(FORBIDDEN, " ").replace(/\s+/g, " ").trim() || EMPTY;
    });
    const sep = SEPARATORS.replace(/[-.]/g, "\\$&");
    return out.replace(new RegExp(`[${sep}]*${EMPTY}`, "g"), "");
  }

  function cleanSegment(segment) {
    let s = segment.replace(FORBIDDEN, " ").replace(/\s+/g, " ");
    while (s && SEPARATORS.includes(s[0])) s = s.slice(1);
    while (s && SEPARATORS.includes(s[s.length - 1])) s = s.slice(0, -1);
    return s.slice(0, 150);
  }

  function preview(library, folderFmt, fileFmt, fileKind, example) {
    const error = checkFormat(folderFmt, "folder") || checkFormat(fileFmt, fileKind || "file");
    if (error) return { error };
    const parts = render(folderFmt, example).split("/").map(cleanSegment);
    return { path: [library || "…", ...parts, cleanSegment(render(fileFmt, example)) + ".mp4"].join("/") };
  }

  /* Ce que la bibliothèque reçoit : cases cochées, et réglages / aperçus qui vont avec. */
  function syncCategories(lib) {
    const on = (c) => lib.querySelector(`[data-category="${c}"]`).checked;
    lib.querySelectorAll("[data-for-category]").forEach((el) => { el.hidden = !on(el.dataset.forCategory); });
    const ova = lib.querySelector('[data-lib="ova_mode"]').value === "series" ? OVA_SERIES : OVA_SEASON;
    lib.querySelector('[data-lib="ova_folder_format"]').placeholder = ova[0];
    lib.querySelector('[data-lib="ova_file_format"]').placeholder = ova[1];
  }

  function showPreview(el, result) {
    el.textContent = result.error ? t(result.error) : result.path;
    el.classList.toggle("error-text", Boolean(result.error));
  }

  function refreshPreviews() {
    const folderFmt = form.elements.default_folder_format.value;
    const fileFmt = form.elements.default_file_format.value;
    const firstLib = libsEl.querySelector('[data-lib="folder"]');
    showPreview(form.querySelector('[data-preview="default"]'),
                preview(firstLib ? firstLib.value : "anime_vf", folderFmt, fileFmt));
    libsEl.querySelectorAll(".cs-lib").forEach((lib) => {
      syncCategories(lib);
      const own = (k) => lib.querySelector(`[data-lib="${k}"]`).value.trim();
      const ova = own("ova_mode") === "series" ? OVA_SERIES : OVA_SEASON;
      showPreview(lib.querySelector('[data-preview="lib"]'),
                  preview(own("folder"), own("folder_format") || folderFmt, own("file_format") || fileFmt));
      showPreview(lib.querySelector('[data-preview="ova"]'),
                  preview(own("folder"), own("ova_folder_format") || ova[0], own("ova_file_format") || ova[1],
                          "file", EXAMPLE_OVA));
      showPreview(lib.querySelector('[data-preview="film"]'),
                  preview(own("folder"), own("film_folder_format") || FILM[0], own("film_file_format") || FILM[1],
                          "film_file", EXAMPLE_FILM));
    });
  }

  /* --- Formulaire ------------------------------------------------------------------------------- */

  function addLibrary(lib) {
    const node = tpl.content.firstElementChild.cloneNode(true);
    const set = (k, v) => { node.querySelector(`[data-lib="${k}"]`).value = v || ""; };
    set("name", lib.name); set("folder", lib.folder);
    set("folder_format", lib.folder_format); set("file_format", lib.file_format);
    ["ova_folder_format", "ova_file_format", "film_folder_format", "film_file_format"].forEach((k) => set(k, lib[k]));
    set("ova_mode", lib.ova_mode || "season");
    node.querySelectorAll("[data-lang]").forEach((box) => { box.checked = (lib.langs || []).includes(box.dataset.lang); });
    const categories = lib.categories || CATEGORIES;            // vieille config : tout
    node.querySelectorAll("[data-category]").forEach((box) => { box.checked = categories.includes(box.dataset.category); });
    if (lib.folder_format || lib.file_format || lib.ova_folder_format || lib.ova_file_format ||
        lib.film_folder_format || lib.film_file_format) node.querySelector("details").open = true;
    node.querySelector("[data-remove]").addEventListener("click", () => { node.remove(); refreshPreviews(); });
    libsEl.appendChild(node);
    refreshPreviews();
    return node;
  }

  function fill(state) {
    const c = state.config;
    baseVersion = state.config_version;
    form.elements.max_parallel_downloads.value = c.max_parallel_downloads;
    form.elements.schedule_enabled.checked = c.schedule.enabled;
    form.elements.schedule_start.value = c.schedule.start;
    form.elements.schedule_end.value = c.schedule.end;
    form.elements.default_folder_format.value = c.default_folder_format;
    form.elements.default_file_format.value = c.default_file_format;
    libsEl.textContent = "";
    c.libraries.forEach(addLibrary);
    const list = document.getElementById("cs-folders");
    list.textContent = "";
    (state.folders || []).forEach((name) => {
      const option = document.createElement("option");
      option.value = name;
      list.appendChild(option);
    });
    form.hidden = false;
    refreshPreviews();
  }

  function collect() {
    const libraries = [...libsEl.querySelectorAll(".cs-lib")].map((lib) => {
      const own = (k) => lib.querySelector(`[data-lib="${k}"]`).value.trim();
      return {
        name: own("name"), folder: own("folder"),
        langs: [...lib.querySelectorAll("[data-lang]:checked")].map((b) => b.dataset.lang),
        categories: [...lib.querySelectorAll("[data-category]:checked")].map((b) => b.dataset.category),
        ova_mode: own("ova_mode") || "season",
        folder_format: own("folder_format") || null, file_format: own("file_format") || null,
        ova_folder_format: own("ova_folder_format") || null, ova_file_format: own("ova_file_format") || null,
        film_folder_format: own("film_folder_format") || null, film_file_format: own("film_file_format") || null,
      };
    });
    return {
      max_parallel_downloads: parseInt(form.elements.max_parallel_downloads.value, 10),
      schedule: { enabled: form.elements.schedule_enabled.checked,
                  start: form.elements.schedule_start.value, end: form.elements.schedule_end.value },
      default_folder_format: form.elements.default_folder_format.value.trim(),
      default_file_format: form.elements.default_file_format.value.trim(),
      libraries,
    };
  }

  function applyPreset(select) {
    const option = select.selectedOptions[0];
    if (!option || !option.value) return;
    const scope = select.dataset.preset === "lib" ? select.closest(".cs-lib") : form;
    const folder = scope.querySelector(select.dataset.preset === "lib" ? '[data-lib="folder_format"]' : "[name=default_folder_format]");
    const file = scope.querySelector(select.dataset.preset === "lib" ? '[data-lib="file_format"]' : "[name=default_file_format]");
    folder.value = option.dataset.folder;
    file.value = option.dataset.file;
    select.value = "";
    refreshPreviews();
  }

  form.addEventListener("input", refreshPreviews);
  form.addEventListener("change", refreshPreviews);
  form.addEventListener("change", (event) => {
    if (event.target.matches("select[data-preset]")) applyPreset(event.target);
  });
  document.getElementById("cs-add-lib").addEventListener("click", () => {
    addLibrary({ name: "", folder: "", langs: [], categories: CATEGORIES }).querySelector('[data-lib="name"]').focus();
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = form.querySelector("button[type=submit]");
    saveStatus.hidden = true;
    const config = collect();
    const bad = config.libraries.find((l) => !l.langs.length || !l.categories.length);
    if (bad) {
      saveStatus.hidden = false;
      saveStatus.className = "alert error";
      saveStatus.textContent = t(bad.langs.length ? "config.library.categories" : "config.library.langs");
      return;
    }
    button.disabled = true;
    try {
      const result = await A.send(root, clientId, "config.set", { config, base_version: baseVersion });
      saveStatus.className = "alert ok";
      saveStatus.textContent = t(result.pending ? "cs.saved_pending" : "cs.saved");
      if (!result.pending) setTimeout(load, 1500);    // le client renvoie sa copie mise à jour
    } catch (err) {
      saveStatus.className = "alert error";
      saveStatus.textContent = t(err && err.message ? err.message : "error.generic");
    } finally {
      saveStatus.hidden = false;
      button.disabled = false;
    }
  });

  load();
})();
