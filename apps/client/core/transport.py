"""Canal WebSocket du client vers le serveur, avec reconnexion infinie (system_client_server.md §8.3, §16.1).

- Token dans l'en-tête `Authorization`, jamais dans l'URL.
- Reconnexion : 1, 2, 4… secondes, plafonné à 60 s. Ne quitte jamais sur une erreur réseau (VPN qui tombe).
- Pas de nouvelles du serveur pendant 90 s : la connexion est considérée morte et refaite.
- Token refusé (401) : le client le dit dans ses logs et arrête d'insister.
"""
from __future__ import annotations

import platform
import threading
import time
from typing import Callable

import requests

from apps.client.core import claim as claim_mod
from apps.client.core.connection import websocket_url
from apps.shared import protocol
from apps.shared.db import Database
from apps.shared.log import get_logger

log = get_logger("client.ws")
SILENCE_LIMIT = 90
MAX_BACKOFF = 60


class TokenRejected(Exception):
    pass


def _check_token(server_url: str, token: str) -> None:
    """Avant d'ouvrir le WebSocket : un 401 veut dire « token révoqué »."""
    try:
        response = requests.get(f"{server_url}/api/v1/client/me", headers={"Authorization": f"Bearer {token}"},
                                timeout=(5, 15))
    except requests.RequestException:
        return  # réseau : on laisse la tentative WebSocket échouer et réessayer
    if response.status_code == 401:
        raise TokenRejected()


class ClientLink:
    def __init__(self, db: Database, connection: dict, stop: threading.Event, local_trusted: bool = False,
                 ws_factory: Callable | None = None):
        self.db = db
        self.connection = connection
        self.stop = stop
        self.local_trusted = local_trusted
        self.ws_factory = ws_factory or self._default_ws
        self.secret: claim_mod.ClaimSecret | None = None
        self.connected = threading.Event()

    def _default_ws(self, url: str, token: str):
        import simple_websocket
        return simple_websocket.Client.connect(url, headers={"Authorization": f"Bearer {token}"})

    def send(self, ws, kind: str, **fields) -> None:
        ws.send(protocol.encode(kind, "to_server", **fields))

    def run(self) -> None:
        backoff = 1
        server = self.connection["server_url"]
        while not self.stop.is_set():
            try:
                _check_token(server, self.connection["token"])
                ws = self.ws_factory(websocket_url(server), self.connection["token"])
            except TokenRejected:
                log.error("Le serveur %s refuse ce client (révoqué ?). Supprime /data/connection.json et "
                          "relance avec un nouveau LINK.", server)
                return
            except Exception as exc:
                log.warning("Serveur %s injoignable (%s), nouvel essai dans %d s", server, type(exc).__name__, backoff)
                self.stop.wait(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF)
                continue
            backoff = 1
            try:
                self._session(ws)
            except Exception as exc:
                log.warning("Connexion perdue (%s), reconnexion…", type(exc).__name__)
            finally:
                self.connected.clear()
                try:
                    ws.close()
                except Exception:
                    pass
            self.stop.wait(1)

    def _session(self, ws) -> None:
        self.send(ws, "hello", protocol=protocol.PROTOCOL_VERSION, client_version=protocol.APP_VERSION,
                  platform=f"{platform.system().lower()}/{platform.machine().lower()}", active_jobs=[])
        last = time.monotonic()
        while not self.stop.is_set():
            raw = ws.receive(timeout=5)
            if raw is None:
                if time.monotonic() - last > SILENCE_LIMIT:
                    log.warning("Aucune nouvelle du serveur depuis %d s", SILENCE_LIMIT)
                    return
                continue
            last = time.monotonic()
            try:
                message = protocol.decode(raw, "to_client")
            except protocol.ProtocolError as exc:
                log.warning("Message du serveur refusé : %s", exc)
                continue
            self._handle(ws, message)

    def _handle(self, ws, message: dict) -> None:
        kind = message["type"]
        if kind == "hello":
            if message["protocol"] != protocol.PROTOCOL_VERSION:
                log.error("Protocole du serveur (%s) incompatible avec ce client (%s) : mets-le à jour.",
                          message["protocol"], protocol.PROTOCOL_VERSION)
                self.stop.set()
                return
            self.connection["client_id"] = message["client_id"]
            log.info("Connecté à « %s » (%s) en tant que client #%s.", message["server_name"],
                     self.connection["server_url"], message["client_id"])
            if not claim_mod.has_owner(self.db) and not self.local_trusted:
                self.secret = claim_mod.ClaimSecret()
                log.info("=" * 60)
                log.info("Ce client n'a pas encore de propriétaire. Ouvre ce lien pour le réclamer :")
                # Le secret ne passe JAMAIS par le serveur ni par un autre log : affiché ici seulement.
                # PUBLIC_URL du serveur si elle est connue (le client peut le joindre par une adresse
                # interne, ex. http://app:8080, que le navigateur ne connaît pas).
                base = message["public_url"] or self.connection["server_url"]
                print(f"  {self.secret.url(base, message['client_id'])}", flush=True)
                log.info("=" * 60)
            self.connected.set()
        elif kind == "claim_offer":
            error = claim_mod.handle_offer(self.db, self.secret, self.connection["client_id"], message["owner"],
                                           message["proof"])
            if not error:
                self.secret = None
            self.send(ws, "claim_result", request_id=message["request_id"], ok=not error, error=error)
        elif kind == "local_claim":
            error = claim_mod.handle_local(self.db, message["owner"], self.local_trusted)
            self.send(ws, "claim_result", request_id=message["request_id"], ok=not error, error=error)
        elif kind == "ping":
            self.send(ws, "pong")
        elif kind == "revoked":
            log.error("Ce client a été révoqué par le serveur.")
            self.stop.set()
        # config, job, action, cancel : phases 7-10
