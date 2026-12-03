"""Résolveurs des liens (étage 2, D13 / D39) : un lien du site -> l'URL du lecteur.

La file (qui résoudre, dans quel ordre, que faire du résultat) est dans resolve.py (plan v3).
"""
from __future__ import annotations

import json

import requests

from apps.shared.log import get_logger

log = get_logger("links")

BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


class LinkError(Exception):
    """Échec pour CE lien (réessayé plus tard)."""


class RateLimited(Exception):
    def __init__(self, retry_after: float | None):
        super().__init__(f"limité ({retry_after or '?'} s)")
        self.retry_after = retry_after


class Blocked(Exception):
    """La sortie semble bannie (403 répétés, réponses de ban)."""


class SolverBlocked(Blocked):
    """La sortie Flaresolverr n'a pas passé Cloudflare (FrAnime, page watch2)."""


class NetworkError(Exception):
    """Réseau en panne : le lien est rendu à la file sans compter d'échec."""


def fetch_headers(base_url: str, referer: str) -> dict:
    """Les en-têtes d'un appel JavaScript (fetch) fait par la page de la saison, comme le fait le site.
    lien.php répond « origine » aux requêtes marquées `Sec-Fetch-Site: none` (URL ouverte
    directement) — c'est ce qu'envoie le Chrome de Flaresolverr, d'où le passage en direct ou par
    un proxy HTTP Gluetun (D45 / D46)."""
    return {"Referer": referer, "Origin": base_url, "Accept": "*/*", "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-origin"}


class AnimeSamaResolver:
    """`GET /api/lien.php?j=<epsJeton>&l=<ID>` -> {"u": "https://…"} (D22)."""

    def __init__(self, base_url: str, proxy_url: str | None = None, session: requests.Session | None = None):
        self.base_url = base_url.rstrip("/")
        self.session = session or requests.Session()
        if proxy_url:
            self.session.proxies.update({"http": proxy_url, "https": proxy_url})
        self.session.headers.update({"User-Agent": BROWSER_UA, "Accept": "*/*"})

    def resolve(self, link) -> str:
        if not link["jeton"]:
            raise LinkError("jeton manquant (saison à recrawler)")
        url = f"{self.base_url}/api/lien.php"
        referer = f"{self.base_url}{link['season_path']}/"
        try:
            response = self.session.get(url, params={"j": link["jeton"], "l": link["link_key"]},
                                        headers=fetch_headers(self.base_url, referer), timeout=(10, 30))
        except (requests.exceptions.ProxyError, requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
            raise NetworkError(str(exc)[:200]) from exc
        except requests.RequestException as exc:
            raise NetworkError(str(exc)[:200]) from exc

        retry_after = response.headers.get("Retry-After")
        body = response.text.strip()
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        error = data.get("erreur") if isinstance(data, dict) else None
        if response.status_code == 429 or error == "trop":
            try:
                raise RateLimited(float(retry_after) if retry_after else None)
            except ValueError:
                raise RateLimited(None) from None
        if response.status_code == 403:
            raise Blocked("HTTP 403")
        if response.status_code >= 500:
            raise NetworkError(f"HTTP {response.status_code}")
        if error:
            raise LinkError(f"lien.php : {error}")
        if response.status_code >= 400:
            raise LinkError(f"HTTP {response.status_code}")
        if isinstance(data, dict):
            for key in ("u", "url", "lien", "link"):
                value = data.get(key)
                if isinstance(value, str) and value.startswith("http"):
                    return value.strip()
        raise LinkError(f"réponse inattendue : {body[:80]}")


# --- Résolveur FrAnime (D23 / D51) -------------------------------------------------------------

class FranimeResolver:
    """Deux temps, constatés le 2026-11-29 :
    1. `GET <api><link_key>` (requête normale, en direct ou par le proxy du crawler) -> texte
       `https://franime.fr/watch2/?a=…`. Par Flaresolverr, l'API répond `https://franime.fr` (inutile).
    2. La page watch2 est derrière Cloudflare : chargée par une sortie Flaresolverr, on y lit
       l'`iframe src` = lien du lecteur.
    Une URL sibnet `shell.php` rendue à l'étape 1 à la place de watch2 = IP bannie (v1)."""

    needs_flaresolverr = True
    default_delay_ms = 12000           # v1 : 10–15 s entre deux liens

    def __init__(self, base_url: str, proxy_url: str | None = None, api_url: str | None = None,
                 flaresolverr_url: str | None = None, session: requests.Session | None = None, solver=None):
        from apps.server.core.egress import FlaresolverrClient
        self.base_url = base_url.rstrip("/")
        self.api_url = (api_url or "https://api.franime.fr").rstrip("/")
        self.session = session or requests.Session()
        if proxy_url:
            self.session.proxies.update({"http": proxy_url, "https": proxy_url})
        self.session.headers.update({"User-Agent": BROWSER_UA, "Accept": "application/json, text/plain, */*",
                                     "Referer": self.base_url + "/", "Origin": self.base_url})
        self.solver = solver or (FlaresolverrClient(flaresolverr_url) if flaresolverr_url else None)

    def resolve(self, link) -> str:
        from apps.server.core.egress import EgressError
        from apps.server.scrapers.franime import iframe_src, is_ban_answer, watch_url_ok
        try:
            response = self.session.get(self.api_url + link["link_key"], timeout=(10, 30))
        except requests.RequestException as exc:
            raise NetworkError(str(exc)[:200]) from exc
        if response.status_code == 429:
            retry = response.headers.get("Retry-After")
            raise RateLimited(float(retry) if retry and retry.isdigit() else None)
        if response.status_code == 403:
            raise Blocked("HTTP 403")
        if response.status_code >= 500:
            raise NetworkError(f"HTTP {response.status_code}")
        if response.status_code >= 400:
            raise LinkError(f"HTTP {response.status_code}")
        text = response.text.strip().strip('"')
        if is_ban_answer(text):
            raise Blocked("FrAnime : réponse de ban (sibnet shell.php)")
        if not watch_url_ok(text, self.base_url):
            raise LinkError(f"réponse inattendue : {text[:80]}")
        if self.solver is None:
            raise NetworkError("aucune sortie Flaresolverr pour la page watch2")
        try:
            # Session gardée : le défi Cloudflare de watch2 n'est passé qu'une fois (≈ 10 s de moins par lien).
            from apps.server.core.egress import get_in_session
            page = get_in_session(self.solver, text, "pad-franime")
        except EgressError as exc:
            if exc.key == "egress.solver_error":
                raise SolverBlocked(f"Flaresolverr : {exc.detail}") from exc
            raise NetworkError(exc.key) from exc
        if page.status == 403:
            raise SolverBlocked("watch2 : Cloudflare non résolu")
        src = iframe_src(page.body)
        if not src:
            raise LinkError("watch2 : pas de lecteur dans la page")
        return src


# --- Nakanime ----------------------------------------------------------------------------------

class NakanimeResolver:
    """Nakanime donne déjà l'URL du lecteur (API déchiffrée pendant le crawl du catalogue) :
    `link_key` = l'URL, rien à demander au site."""

    default_delay_ms = 200

    def __init__(self, base_url: str, proxy_url: str | None = None, **_):
        self.base_url = base_url.rstrip("/")

    def resolve(self, link) -> str:
        url = str(link["link_key"] or "").strip()
        if not url.startswith("https://"):
            raise LinkError(f"lien inattendu : {url[:80]}")
        return url


# --- Anikoto ------------------------------------------------------------------------------------

class AnikotoResolver:
    """`<data-ids>#<sub|dub>` -> `/ajax/server/list?servers=<data-ids>` (boutons SUB / DUB) ->
    `/ajax/server?get=<data-link-id>` -> URL MegaPlay. Le serveur « Vidstream-2 » (segments MPEG-TS
    ordinaires) passe avant « HD-1 / HD-2 » (même vidéo, `?s=tcdn` retiré par mp4mdl). La langue du
    lien choisit les sous-titres que mp4mdl intègre : `#subs=fr|en|none`."""

    default_delay_ms = 1500
    PREFERRED = ("e54", "323")         # data-sv-id : Vidstream-2, HD-1 / HD-2

    def __init__(self, base_url: str, proxy_url: str | None = None, session: requests.Session | None = None, **_):
        self.base_url = base_url.rstrip("/")
        self.session = session or requests.Session()
        if proxy_url:
            self.session.proxies.update({"http": proxy_url, "https": proxy_url})
        self.session.headers.update({"User-Agent": BROWSER_UA, "X-Requested-With": "XMLHttpRequest",
                                     "Accept": "application/json, text/javascript, */*; q=0.01"})

    def _ajax(self, path: str, referer: str):
        try:
            response = self.session.get(self.base_url + path, headers={"Referer": referer}, timeout=(10, 30))
        except requests.RequestException as exc:
            raise NetworkError(str(exc)[:200]) from exc
        if response.status_code == 429:
            retry = response.headers.get("Retry-After")
            raise RateLimited(float(retry) if retry and retry.isdigit() else None)
        if response.status_code == 403:
            raise Blocked("HTTP 403")
        if response.status_code >= 500:
            raise NetworkError(f"HTTP {response.status_code}")
        if response.status_code >= 400:
            raise LinkError(f"HTTP {response.status_code}")
        try:
            return json.loads(response.text).get("result")
        except (ValueError, AttributeError) as exc:
            raise LinkError(f"réponse inattendue : {response.text[:80]}") from exc

    def resolve(self, link) -> str:
        import re
        from urllib.parse import quote, urlparse, urlunparse
        from apps.server.scrapers.anikoto import VERSIONS
        ids, _, site_type = str(link["link_key"]).partition("#")
        version = VERSIONS.get(link["lang"])
        if not ids or site_type not in ("sub", "dub") or version is None:
            raise LinkError(f"lien inattendu : {str(link['link_key'])[:60]}")
        referer = f"{self.base_url}{str(link['season_path']).split('?')[0]}"
        fragment = self._ajax(f"/ajax/server/list?servers={quote(ids, safe='')}", referer)
        if not isinstance(fragment, str):
            raise LinkError("liste des serveurs vide")
        block = re.search(r'data-type="%s"(.*?)(?:data-type="|$)' % site_type, fragment, re.S)
        servers = re.findall(r'data-sv-id="([^"]+)"[^>]*data-link-id="([^"]+)"', block.group(1) if block else "")
        if not servers:
            raise LinkError(f"aucun serveur {site_type.upper()}")
        servers.sort(key=lambda s: self.PREFERRED.index(s[0]) if s[0] in self.PREFERRED else len(self.PREFERRED))
        found = None
        for _, link_id in servers:
            result = self._ajax(f"/ajax/server?get={quote(link_id, safe='')}", referer)
            url = result.get("url") if isinstance(result, dict) else None
            if isinstance(url, str) and url.startswith("https://"):
                found = found or url
                if (urlparse(url).hostname or "").lower() == "megaplay.buzz":
                    found = url
                    break
        if found is None:
            raise LinkError("aucun lecteur dans les serveurs")
        parsed = urlparse(found)
        if (parsed.hostname or "").lower() == "megaplay.buzz":
            found = urlunparse(parsed._replace(query="", fragment=f"subs={version[1]}"))
        return found


RESOLVERS = {"anime-sama": AnimeSamaResolver, "franime": FranimeResolver, "nakanime": NakanimeResolver,
             "anikoto": AnikotoResolver}
