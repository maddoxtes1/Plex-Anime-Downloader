"""Sorties réseau : instances Flaresolverr, éventuellement derrière un Gluetun (D15).

L'app ne gère jamais de VPN : une sortie = une URL Flaresolverr. Ce module sait :
- valider une URL de sortie,
- parler à Flaresolverr (`request.get`),
- tester une sortie (santé + IP publique vue par elle),
- mettre une sortie en pause avec un délai croissant, et la remettre en route.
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
PAUSE_BASE = 30 * 60              # 30 min, doublé à chaque échec consécutif
PAUSE_MAX = 6 * 3600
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


def pause_seconds(fail_streak: int) -> int:
    return min(PAUSE_BASE * (2 ** max(fail_streak - 1, 0)), PAUSE_MAX)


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

    def get(self, url: str, timeout_ms: int | None = None) -> FlaresolverrResponse:
        timeout_ms = timeout_ms or self.timeout_ms
        try:
            response = self.session.post(
                f"{self.base_url}/v1",
                json={"cmd": "request.get", "url": url, "maxTimeout": timeout_ms},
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


def normalize_proxy(url) -> str | None:
    """Proxy HTTP du Gluetun (facultatif) : http://hôte:port. Vide = pas de proxy."""
    if url is None or not str(url).strip():
        return None
    try:
        return normalize_url(url)
    except EgressError as exc:
        raise EgressError("egress.bad_proxy") from exc


def add_egress(db: Database, name, url, proxy_url=None) -> int:
    name, url, proxy = validate_name(name), normalize_url(url), normalize_proxy(proxy_url)
    if db.one("SELECT 1 FROM egresses WHERE name = ? OR flaresolverr_url = ?", (name, url)):
        raise EgressError("egress.duplicate")
    return db.execute("INSERT INTO egresses (name, flaresolverr_url, proxy_url) VALUES (?, ?, ?)",
                      (name, url, proxy)).lastrowid


def proxy_ip(proxy_url: str, ip_check_url: str = DEFAULT_IP_CHECK_URL, session=None) -> str | None:
    """IP publique vue À TRAVERS le proxy (doit être celle du VPN). None si le proxy ne répond pas."""
    session = session or requests.Session()
    try:
        response = session.get(ip_check_url, proxies={"http": proxy_url, "https": proxy_url}, timeout=(5, 20))
        return extract_ip(response.text)
    except requests.RequestException:
        return None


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


def record_failure(db: Database, egress_id: int, banned: bool = False) -> int:
    """Échec (hors ligne) ou ban (pause). Retourne la durée de pause appliquée (0 si aucune)."""
    row = db.one("SELECT fail_streak FROM egresses WHERE id = ?", (egress_id,))
    if row is None:
        return 0
    streak = row["fail_streak"] + 1
    now = int(time.time())
    if banned:
        pause = pause_seconds(streak)
        db.execute(
            "UPDATE egresses SET status = 'paused', fail_streak = ?, paused_until = ?, last_check = ? WHERE id = ?",
            (streak, now + pause, now, egress_id),
        )
        log.warning("Sortie %s en pause %d min (échec n°%d)", egress_id, pause // 60, streak)
        return pause
    db.execute("UPDATE egresses SET status = 'offline', fail_streak = ?, last_check = ? WHERE id = ?",
               (streak, now, egress_id))
    return 0


def usable_egresses(db: Database, now: int | None = None):
    now = int(time.time()) if now is None else now
    return db.all(
        "SELECT * FROM egresses WHERE status = 'ok' AND (paused_until IS NULL OR paused_until <= ?) ORDER BY id",
        (now,),
    )


def ram_estimate_mb(count: int) -> int:
    return count * RAM_PER_EGRESS_MB


# --- Test d'une sortie ---------------------------------------------------------

def check_egress(db: Database, egress, ip_check_url: str = DEFAULT_IP_CHECK_URL,
                 client_factory=FlaresolverrClient) -> dict:
    """Teste une sortie : /health, puis l'IP publique vue par elle. Met à jour la base."""
    now = int(time.time())
    if egress["status"] == "paused" and egress["paused_until"] and egress["paused_until"] > now:
        return {"ok": False, "status": "paused", "ip": egress["last_ip"]}

    client = client_factory(egress["flaresolverr_url"])
    if not client.health():
        record_failure(db, egress["id"])
        return {"ok": False, "status": "offline", "ip": egress["last_ip"]}
    ip = None
    try:
        ip = extract_ip(client.get(ip_check_url, timeout_ms=30_000).body)
    except EgressError as exc:
        log.info("Sortie %s : santé OK, IP inconnue (%s)", egress["name"], exc.key)
    proxy = egress["proxy_url"] if "proxy_url" in egress.keys() else None
    seen_by_proxy = None
    if proxy:
        seen_by_proxy = proxy_ip(proxy, ip_check_url)
        if seen_by_proxy is None:
            record_failure(db, egress["id"])        # le proxy fait partie de la sortie
            return {"ok": False, "status": "offline", "ip": ip, "proxy_ip": None}
        db.execute("UPDATE egresses SET proxy_ip = ? WHERE id = ?", (seen_by_proxy, egress["id"]))
    record_ok(db, egress["id"], ip)
    return {"ok": True, "status": "ok", "ip": ip, "proxy_ip": seen_by_proxy}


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

    def _run(self) -> None:
        while not self._stop.is_set():
            self.run_once()
            self._wake.wait(self.interval)
            self._wake.clear()
