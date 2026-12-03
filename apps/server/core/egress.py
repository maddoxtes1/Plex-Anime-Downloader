"""Sorties réseau : instances Flaresolverr, éventuellement derrière un Gluetun (D15).

L'app ne gère jamais de VPN : une sortie = une URL Flaresolverr. Ce module sait :
- valider une URL de sortie,
- parler à Flaresolverr (`request.get`),
- tester une sortie (santé + IP publique vue par elle),
- compter les échecs d'une sortie (jamais de pause : on réessaie toujours).
"""
from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlparse

import requests

from apps.shared.db import Database
from apps.shared.log import get_logger

log = get_logger("egress")

NAME = re.compile(r"^[A-Za-z0-9_.\-]{1,40}$")
RAM_PER_EGRESS_MB = 400           # estimation affichée sur le site (Chrome headless)
DEFAULT_IP_CHECK_URL = "https://api.ipify.org?format=json"
_IP = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b|\b[0-9a-fA-F:]{6,}\b")


class EgressError(Exception):
    def __init__(self, key: str, detail: str = ""):
        super().__init__(f"{key}: {detail}" if detail else key)
        self.key = key
        self.detail = detail


def normalize_url(url) -> str:
    """http(s)://hôte[:port], sans chemin ni identifiants."""
    if not isinstance(url, str) or not url.strip():
        raise EgressError("egress.bad_url")
    url = url.strip().rstrip("/")
    if url.endswith("/v1"):
        url = url[:-3]
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise EgressError("egress.bad_url")
    if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ("", "/"):
        raise EgressError("egress.bad_url")
    return f"{parsed.scheme}://{parsed.netloc}"


def validate_name(name) -> str:
    if not isinstance(name, str) or not NAME.match(name.strip()):
        raise EgressError("egress.bad_name")
    return name.strip()


@dataclass
class FlaresolverrResponse:
    status: int
    url: str
    body: str
    cookies: list
    user_agent: str


class FlaresolverrClient:
    """Client minimal de l'API Flaresolverr v1."""

    def __init__(self, base_url: str, session: requests.Session | None = None, timeout_ms: int = 60_000):
        self.base_url = normalize_url(base_url)
        self.session = session or requests.Session()
        self.timeout_ms = timeout_ms

    def health(self) -> bool:
        try:
            response = self.session.get(f"{self.base_url}/health", timeout=(5, 10))
            return response.status_code == 200 and response.json().get("status") == "ok"
        except (requests.RequestException, ValueError):
            return False

    def create_session(self, name: str) -> None:
        """Session Flaresolverr : un navigateur gardé ouvert, ses cookies (cf_clearance) aussi. Les
        pages suivantes ne repassent pas le défi Cloudflare. Déjà existante : rien à faire."""
        try:
            data = self.session.post(f"{self.base_url}/v1", json={"cmd": "sessions.create", "session": name},
                                     timeout=(5, 90)).json()
        except requests.RequestException as exc:
            raise EgressError("egress.unreachable", str(exc)) from exc
        except ValueError as exc:
            raise EgressError("egress.bad_response") from exc
        if data.get("status") != "ok" and "exist" not in str(data.get("message", "")).lower():
            raise EgressError("egress.solver_error", str(data.get("message", ""))[:200])

    def get(self, url: str, timeout_ms: int | None = None, session: str | None = None,
            session_ttl_minutes: int | None = None) -> FlaresolverrResponse:
        timeout_ms = timeout_ms or self.timeout_ms
        payload = {"cmd": "request.get", "url": url, "maxTimeout": timeout_ms}
        if session:
            payload["session"] = session
            if session_ttl_minutes:
                payload["session_ttl_minutes"] = session_ttl_minutes
        try:
            response = self.session.post(
                f"{self.base_url}/v1",
                json=payload,
                timeout=(5, timeout_ms / 1000 + 15),
            )
            data = response.json()
        except requests.RequestException as exc:
            raise EgressError("egress.unreachable", str(exc)) from exc
        except ValueError as exc:
            raise EgressError("egress.bad_response") from exc
        if data.get("status") != "ok":
            raise EgressError("egress.solver_error", str(data.get("message", ""))[:200])
        solution = data.get("solution") or {}
        return FlaresolverrResponse(
            status=int(solution.get("status") or 0),
            url=str(solution.get("url") or url),
            body=str(solution.get("response") or ""),
            cookies=list(solution.get("cookies") or []),
            user_agent=str(solution.get("userAgent") or ""),
        )


_sessions: set[tuple[str, str]] = set()          # (sortie, nom) : sessions Flaresolverr déjà créées
_sessions_lock = threading.Lock()


def get_in_session(client: FlaresolverrClient, url: str, name: str, ttl_minutes: int = 60) -> FlaresolverrResponse:
    """`client.get` dans une session Flaresolverr gardée ouverte (créée au besoin) : le défi Cloudflare
    n'est passé qu'une fois, les pages suivantes répondent en 1–2 s au lieu de 10–30 s. Session perdue
    (Flaresolverr redémarré) : recréée et la page redemandée une fois."""
    key = (client.base_url, name)
    for attempt in (1, 2):
        with _sessions_lock:
            ready = key in _sessions
        if not ready:
            client.create_session(name)
            with _sessions_lock:
                _sessions.add(key)
        try:
            return client.get(url, session=name, session_ttl_minutes=ttl_minutes)
        except EgressError as exc:
            if attempt == 2 or exc.key != "egress.solver_error" or "session" not in exc.detail.lower():
                raise
            with _sessions_lock:
                _sessions.discard(key)
    raise AssertionError("inaccessible")


def strip_pre(body: str) -> str:
    """Flaresolverr enveloppe un JSON/texte brut dans <html><body><pre>…</pre>."""
    match = re.search(r"<pre[^>]*>(.*?)</pre>", body, re.DOTALL | re.IGNORECASE)
    return match.group(1).strip() if match else body.strip()


def extract_ip(body: str) -> str | None:
    text = strip_pre(body)
    try:
        data = json.loads(text)
        if isinstance(data, dict) and isinstance(data.get("ip"), str):
            return data["ip"][:64]
    except ValueError:
        pass
    match = _IP.search(text)
    return match.group(0)[:64] if match else None


# --- Base de données ----------------------------------------------------------

def list_egresses(db: Database):
    return db.all(
        "SELECT e.*, (SELECT COUNT(*) FROM crawlers c WHERE c.egress_id = e.id) AS crawler_count "
        "FROM egresses e ORDER BY e.name"
    )


def add_egress(db: Database, name, url) -> int:
    name, url = validate_name(name), normalize_url(url)
    if db.one("SELECT 1 FROM egresses WHERE name = ? OR flaresolverr_url = ?", (name, url)):
        raise EgressError("egress.duplicate")
    return db.execute("INSERT INTO egresses (name, flaresolverr_url) VALUES (?, ?)", (name, url)).lastrowid


def delete_egress(db: Database, egress_id: int) -> None:
    # Les crawlers qui l'utilisaient passent à egress_id NULL : un crawler de liens
    # sans sortie s'arrête (vérifié par le crawler), un crawler de catalogue passe en direct.
    db.execute("DELETE FROM egresses WHERE id = ?", (egress_id,))


def record_ok(db: Database, egress_id: int, ip: str | None) -> None:
    db.execute(
        "UPDATE egresses SET status = 'ok', fail_streak = 0, paused_until = NULL, "
        "last_ip = COALESCE(?, last_ip), last_check = ? WHERE id = ?",
        (ip, int(time.time()), egress_id),
    )


def record_failure(db: Database, egress_id: int, banned: bool = False) -> None:
    """Un échec est seulement compté : la sortie n'est jamais mise en pause, on réessaie toujours.
    `banned` (Cloudflare pas passé, réponse de ban) : elle reste utilisable. Sinon (ne répond pas à
    /health) : hors ligne jusqu'au prochain test automatique (EgressMonitor, toutes les 2 min)."""
    now = int(time.time())
    db.execute("UPDATE egresses SET fail_streak = fail_streak + 1, fail_count = fail_count + 1, last_fail_at = ?, "
               "last_check = ?" + ("" if banned else ", status = 'offline'") + " WHERE id = ?", (now, now, egress_id))
    if banned:
        log.warning("Sortie %s : échec (Cloudflare / blocage), on réessaiera", egress_id)


def usable_egresses(db: Database, now: int | None = None):
    """Sorties qui répondent (jamais mises en pause, `now` gardé pour les anciens appels)."""
    return db.all("SELECT * FROM egresses WHERE status = 'ok' ORDER BY id")


def ram_estimate_mb(count: int) -> int:
    return count * RAM_PER_EGRESS_MB


# --- Test d'une sortie ---------------------------------------------------------

def check_egress(db: Database, egress, ip_check_url: str = DEFAULT_IP_CHECK_URL,
                 client_factory=FlaresolverrClient) -> dict:
    """Teste une sortie : /health, puis l'IP publique vue par elle. Met à jour la base."""
    client = client_factory(egress["flaresolverr_url"])
    if not client.health():
        record_failure(db, egress["id"])
        return {"ok": False, "status": "offline", "ip": egress["last_ip"]}
    ip = None
    try:
        ip = extract_ip(client.get(ip_check_url, timeout_ms=30_000).body)
    except EgressError as exc:
        log.info("Sortie %s : santé OK, IP inconnue (%s)", egress["name"], exc.key)
    record_ok(db, egress["id"], ip)
    return {"ok": True, "status": "ok", "ip": ip}


class EgressMonitor:
    """Re-teste toutes les sorties régulièrement (thread de fond, un seul par process)."""

    def __init__(self, db: Database, interval: int = 120, ip_check_url: str = DEFAULT_IP_CHECK_URL):
        self.db = db
        self.interval = interval
        self.ip_check_url = ip_check_url
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="egress-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def check_now(self) -> None:
        self._wake.set()

    def run_once(self) -> None:
        for egress in list_egresses(self.db):
            if self._stop.is_set():
                return
            try:
                check_egress(self.db, egress, self.ip_check_url)
            except Exception:  # une sortie cassée ne doit pas tuer la surveillance
                log.exception("Erreur pendant le test de la sortie %s", egress["name"])
        from apps.server.core import proxies
        for proxy in proxies.list_proxies(self.db):
            if self._stop.is_set():
                return
            try:
                proxies.check_proxy(self.db, proxy, self.ip_check_url)
            except Exception:
                log.exception("Erreur pendant le test du proxy %s", proxy["name"])

    def _run(self) -> None:
        while not self._stop.is_set():
            self.run_once()
            self._wake.wait(self.interval)
            self._wake.clear()
