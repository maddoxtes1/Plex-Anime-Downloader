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

from apps.client.core import actions as actions_mod
from apps.client.core import claim as claim_mod
from apps.client.core import members as members_mod
from apps.client.core import snapshot as snapshot_mod
from apps.client.core.db import load_config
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
                 ws_factory: Callable | None = None, plex_dir=None):
        self.db = db
        self.plex_dir = plex_dir
        self.connection = connection
        self.stop = stop
        self.local_trusted = local_trusted
        self.ws_factory = ws_factory or self._default_ws
        self.secret: claim_mod.ClaimSecret | None = None
        self.connected = threading.Event()
        self.jobs = None                    # JobQueue, branchée par apps.client.app
        self._ws = None
        self._send_lock = threading.Lock()

    def emit(self, kind: str, **fields) -> bool:
        """Envoi depuis n'importe quel thread (téléchargements). Ignoré si hors ligne."""
        ws = self._ws
        if ws is None or not self.connected.is_set():
            return False
        try:
            self.send(ws, kind, **fields)
            if kind == "job_status" and fields.get("status") in ("done", "failed"):
                self.send_snapshot(ws)          # la page du site voit tout de suite l'épisode téléchargé
            return True
        except Exception:
            return False

    def _default_ws(self, url: str, token: str):
        import simple_websocket
        return simple_websocket.Client.connect(url, headers={"Authorization": f"Bearer {token}"})

    def send(self, ws, kind: str, **fields) -> None:
        raw = protocol.encode(kind, "to_server", **fields)
        with self._send_lock:              # la connexion ne supporte pas deux écritures en même temps
            ws.send(raw)

    def send_snapshot(self, ws) -> None:
        """Copie chiffrée pour les membres (le serveur la garde sans pouvoir la lire)."""
        packed = snapshot_mod.sealed(self.db, self.plex_dir)
        if packed is not None:
            try:
                self.send(ws, "snapshot", version=packed[0], sealed=packed[1])
            except protocol.ProtocolError as exc:      # trop gros : le site garde l'ancienne copie
                log.warning("Copie chiffrée non envoyée (%s)", exc)

    def refresh_state(self) -> None:
        """Depuis un autre fil (scan des bibliothèques) : nouvelle copie chiffrée si connecté."""
        ws = self._ws
        if ws is not None and self.connected.is_set():
            try:
                self.send_snapshot(ws)
            except Exception:
                pass

    def send_members(self, ws) -> None:
        """Copie de la liste des membres pour le serveur (qui voit le client dans « Mes clients »)."""
        listing = members_mod.public_list(self.db)
        self.send(ws, "member_list", version=int(time.time()), list={"members": listing}, sig="")

    def after_change(self, ws) -> None:
        self.send(ws, "subscriptions", items=actions_mod.subscriptions(self.db))
        self.send_members(ws)
        self.send_snapshot(ws)

    def ensure_library_folders(self) -> None:
        """Crée dans PLEX le dossier de chaque bibliothèque de la config (pour que Plex le voie)."""
        if self.plex_dir is None:
            return
        _, config = load_config(self.db)
        for library in config["libraries"]:
            try:
                (self.plex_dir / library["folder"]).mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                log.warning("Impossible de créer la bibliothèque %s : %s", library["folder"], exc)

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
            self._ws = ws
            try:
                self._session(ws)
            except Exception as exc:
                log.warning("Connexion perdue (%s), reconnexion…", type(exc).__name__)
            finally:
                self.connected.clear()
                self._ws = None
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
            # Séries suivies -> le serveur envoie les épisodes prêts.
            self.ensure_library_folders()
            self.after_change(ws)
        elif kind == "action":
            _, config = load_config(self.db)
            try:
                info = actions_mod.handle(self.db, message["envelope"], self.connection["client_id"], config)
            except actions_mod.ActionError as exc:
                self.send(ws, "action_result", request_id=message["request_id"], ok=False, error=exc.key)
            else:
                self.ensure_library_folders()        # avant la réponse : le dossier existe quand on dit « OK »
                self.send(ws, "action_result", request_id=message["request_id"], ok=True, error="", info=info)
                self.after_change(ws)
        elif kind == "invite_accept":
            error = members_mod.accept_invite(self.db, self.connection["client_id"], message["member"],
                                              message["invite_pk"], message["sig"])
            self.send(ws, "invite_result", request_id=message["request_id"], ok=not error, error=error)
            if not error:
                self.after_change(ws)
        elif kind == "job":
            if self.jobs is not None:
                self.jobs.offer(message["episode"], message["links"])
        elif kind == "claim_offer":
            error = claim_mod.handle_offer(self.db, self.secret, self.connection["client_id"], message["owner"],
                                           message["proof"])
            if not error:
                self.secret = None
            self.send(ws, "claim_result", request_id=message["request_id"], ok=not error, error=error)
            if not error:
                self.after_change(ws)
        elif kind == "local_claim":
            error = claim_mod.handle_local(self.db, message["owner"], self.local_trusted)
            self.send(ws, "claim_result", request_id=message["request_id"], ok=not error, error=error)
            if not error:
                self.after_change(ws)
        elif kind == "member_rekey":
            # Un membre a changé de mot de passe : ses nouvelles clés (copie chiffrée renvoyée pour elles).
            if members_mod.apply_rekeys(self.db, message["certs"]):
                self.after_change(ws)
        elif kind == "ping":
            self.send(ws, "pong")
        elif kind == "revoked":
            log.error("Ce client a été révoqué par le serveur.")
            self.stop.set()
        # config, job, action, cancel : phases 7-10
