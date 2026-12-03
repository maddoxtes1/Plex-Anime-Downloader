/*
 * Pages d'un client remplies depuis sa copie chiffrée : Historique, Suivis, Demandes.
 * La copie donne des ID ; le serveur donne les titres, images, « Saison 2 » et la prochaine sortie
 * (/clients/<id>/meta, infos publiques du catalogue).
 */
(function () {
  "use strict";

  const A = window.PadActions, K = window.PadKeys, S = window.PadClientState;
  const root = document.getElementById("cl-page");
  if (!A || !K || !S || !root) return;
  const t = A.t;
  const page = root.dataset.clientPage;
  const clientId = parseInt(root.dataset.clientId, 10);
  const myId = parseInt(document.body.dataset.userId, 10);
  const statusEl = root.querySelector("[data-status]");
  const actionStatus = root.querySelector("[data-action-status]");
  const rowsEl = root.querySelector("[data-rows]");
  const filter = document.querySelector("[data-filter]");
  const DAYS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"];
  const meta = { episodes: {}, franchises: {}, works: {} };
  let lastKey = null, lastState = null;

  function say(el, key, kind, n) {
    el.hidden = false;
    el.className = "alert " + (kind || "");
    el.textContent = t(key).replace("{n}", String(n || ""));
  }

  /* Infos du catalogue pour les ID qu'on n'a pas encore. */
  async function loadMeta(e, f, m) {
    const want = (list, have) => [...new Set(list.filter((id) => id !== null && id !== undefined && !(id in have)))];
    const ep = want(e, meta.episodes), fr = want(f, meta.franchises), wk = want(m, meta.works);
    if (!ep.length && !fr.length && !wk.length) return;
    const url = `${root.dataset.metaUrl}?e=${ep.join(",")}&f=${fr.join(",")}&m=${wk.join(",")}`;
    try {
      const response = await fetch(url, { credentials: "same-origin" });
      if (!response.ok) return;
      const data = await response.json();
      for (const kind of ["episodes", "franchises", "works"]) {
        Object.entries(data[kind] || {}).forEach(([id, value]) => { meta[kind][id] = value; });
      }
      const missing = (list, have) => list.forEach((id) => { if (!(id in have)) have[id] = null; });
      missing(ep, meta.episodes); missing(fr, meta.franchises); missing(wk, meta.works);
    } catch (err) { /* hors ligne : on affiche sans images */ }
  }

  function date(ts) {
    return ts ? new Date(ts * 1000).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : "";
  }

  function nextLabel(next) {
    if (!next) return null;
    if (next.ts && next.ts * 1000 > Date.now() - 3600e3) {
      const d = new Date(next.ts * 1000);
      return t("cl.next").replace("{when}", d.toLocaleString(undefined, { weekday: "long", day: "numeric",
        month: "short", hour: "2-digit", minute: "2-digit" }));
    }
    if (next.weekday >= 0 && next.weekday < 7) return t("cl.next").replace("{when}", t("planning.day." + DAYS[next.weekday]));
    return null;
  }

  function row({ franchiseId, cover, title, when, who, what, side }) {
    const node = document.getElementById("cl-row").content.firstElementChild.cloneNode(true);
    const f = meta.franchises[franchiseId];
    const img = node.querySelector("[data-cover]");
    const src = cover || (f && f.cover);
    if (src) { img.src = src; img.hidden = false; }
    const link = node.querySelector("[data-title]");
    link.textContent = (f && f.title) || title || "#" + franchiseId;
    link.href = `/anime/${franchiseId}`;
    node.querySelector("[data-date]").textContent = when || "";
    const whoEl = node.querySelector("[data-who]");
    whoEl.textContent = who || "";
    whoEl.hidden = !who;
    const whatEl = node.querySelector("[data-what]");
    what.forEach((part, i) => {
      if (i) { const sep = document.createElement("span"); sep.className = "cl-sep"; sep.textContent = "·"; whatEl.appendChild(sep); }
      whatEl.appendChild(part);
    });
    node.querySelector("[data-side]").appendChild(side);
    return node;
  }

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  /* Ce qu'une ligne de suivi / demande couvre : « Tout l'anime (+ films, OAV) », « Saison 2 », « 3 ép. ». */
  function scope(item) {
    const parts = [el("span", "badge", item.lang.toUpperCase())];
    if (item.media_id === null || item.media_id === undefined) {
      let text = t("cl.whole");
      const extra = [item.include_films && t("cl.with_films"), item.include_ova && t("cl.with_ova")].filter(Boolean);
      if (extra.length) text += ` (${extra.join(", ")})`;
      parts.push(el("span", "", text));
    } else {
      const w = meta.works[item.media_id];
      parts.push(el("span", "", w ? w.label : t("cl.one_work")));
    }
    if (item.episodes && item.episodes.length) {
      parts.push(el("span", "", t("cl.eps_chosen").replace("{n}", String(item.episodes.length))));
    }
    return parts;
  }

  function can(state, perm) {
    const me = (state.raw.members || []).find((m) => m.user_id === myId);
    return Boolean(me) && (me.role === "owner" || Boolean(me.permissions[perm]) || Boolean(me.permissions.manage_client));
  }

  async function act(action, data) {
    actionStatus.hidden = true;
    try {
      const result = await A.send(root, clientId, action, data);
      say(actionStatus, result.pending ? "action.queued" : "action.applied", "ok");
      setTimeout(() => S.refresh(), 1200);
    } catch (err) {
      say(actionStatus, err && err.message ? err.message : "error.generic", "error");
    }
  }

  /* --- Les trois pages ------------------------------------------------------------------- */

  async function history(state) {
    const list = state.raw.history || [];
    await loadMeta(list.map((h) => h.episode_id), list.map((h) => h.franchise_id), []);
    const wanted = filter ? filter.querySelector("input:checked").value : "all";
    return list.filter((h) => wanted === "all" || h.status === wanted).map((h) => {
      const e = meta.episodes[h.episode_id];
      const what = [el("span", "badge", h.lang.toUpperCase())];
      if (e && e.kind === "film") what.push(el("span", "", e.title || e.label));
      else if (e) what.push(el("span", "", e.label), el("span", "", t("cl.episode").replace("{n}", e.number)));
      const ok = h.status === "done";
      const pill = el("span", "cl-pill " + (ok ? "ok" : "bad"), t(ok ? "cl.done" : "cl.failed"));
      if (!ok && h.error) pill.title = h.error;
      return row({ franchiseId: (e && e.franchise_id) || h.franchise_id, cover: e && e.cover, when: date(h.at),
                   who: h.by ? t("cl.added_by").replace("{name}", h.by) : "", what, side: pill });
    });
  }

  async function follows(state) {
    const list = state.raw.watchlist || [];
    await loadMeta([], list.map((w) => w.franchise_id), list.map((w) => w.media_id));
    const edit = can(state, "manage_queue");
    return list.map((w) => {
      const f = meta.franchises[w.franchise_id];
      const box = el("div", "cl-side-stack");
      let label;
      if (w.mode !== "auto") label = el("span", "cl-pill", t("cl.once"));
      else {
        const next = f && nextLabel(f.next);
        label = el("span", "cl-pill " + (next ? "soon" : ""), next || t("cl.no_news"));
      }
      box.appendChild(label);
      if (edit) {
        const remove = el("button", "link small cl-remove", t("cl.remove"));
        remove.type = "button";
        remove.addEventListener("click", () => {
          if (window.confirm(t("cl.remove_confirm").replace("{title}", (f && f.title) || w.title))) {
            act("watchlist.remove", { id: w.id });
          }
        });
        box.appendChild(remove);
      }
      return row({ franchiseId: w.franchise_id, title: w.title, when: date(w.added_at),
                   who: w.added_by ? t("cl.added_by").replace("{name}", w.added_by) : "", what: scope(w), side: box });
    });
  }

  async function requests(state) {
    const decide = can(state, "manage_queue");
    // Sans le droit de décider, je ne vois que mes demandes (et je peux les annuler).
    const list = (state.raw.requests || []).filter((r) => decide || r.user_id === myId);
    await loadMeta([], list.map((r) => r.franchise_id), list.map((r) => r.media_id));
    return list.map((r) => {
      let side;
      const cancel = () => {
        const b = el("button", "link small cl-remove", t("requests.cancel"));
        b.type = "button";
        b.addEventListener("click", () => {
          if (window.confirm(t("requests.cancel_confirm").replace("{title}", r.title || ""))) {
            act("request.cancel", { id: r.id });
          }
        });
        return b;
      };
      if (decide) {
        side = el("div", "cl-decide");
        const yes = el("button", "primary", t("requests.approve"));
        const no = el("button", "", t("requests.refuse"));
        yes.type = no.type = "button";
        yes.addEventListener("click", () => act("request.approve", { id: r.id }));
        no.addEventListener("click", () => act("request.refuse", { id: r.id }));
        side.append(yes, no);
        if (r.user_id === myId) side.append(cancel());
      } else {
        side = el("div", "cl-side-stack");
        side.append(el("span", "cl-pill", t("cl.pending")), cancel());
      }
      return row({ franchiseId: r.franchise_id, title: r.title, when: date(r.created_at),
                   who: t("cl.requested_by").replace("{name}", r.username), what: scope(r), side });
    });
  }

  const PAGES = { history, follows, requests };
  const EMPTY = { history: "cl.empty.history", follows: "cl.empty.follows", requests: "requests.none" };

  async function render(state) {
    lastState = state;
    const key = JSON.stringify([state.raw.history, state.raw.watchlist, state.raw.requests, state.raw.members,
                                filter && filter.querySelector("input:checked").value]);
    if (key === lastKey) return;
    lastKey = key;
    const nodes = await PAGES[page](state);
    rowsEl.replaceChildren(...nodes);
    if (nodes.length) statusEl.hidden = true;
    else say(statusEl, EMPTY[page], "");
  }

  if (filter) filter.addEventListener("change", () => { if (lastState) render(lastState); });
  S.onChange(render);
  S.get().then((state) => {
    if (!state) say(statusEl, K.stored() ? "cs.no_snapshot" : "cs.need_password", "warn");
  });
})();
