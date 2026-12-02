"""Boucle principale du client (modes client et both, D3 / D9 / D17).

1. Jumelage au premier démarrage : `LINK=https://serveur/link/CODE` (ignoré si déjà jumelé).
   En mode both : le serveur du même conteneur dépose un lien local dans /data/local_link.
2. Connexion WebSocket au serveur, reconnexion infinie.
3. Tant qu'il n'a pas de propriétaire : affiche dans ses logs l'URL de réclamation.
"""
from __future__ import annotations

import threading
import time

from apps.client.core import connection as conn_mod
from apps.client.core.db import load_config, open_client_db
from apps.client.core.transport import ClientLink
from apps.client.jobs.worker import JobQueue
from apps.shared.env import Env, load_env
from apps.shared.log import get_logger, setup_logging

log = get_logger("client")
LOCAL_LINK_FILE = "local_link"


def _pair_from_link(env: Env, link: str) -> dict | None:
    try:
        server_url, code = conn_mod.parse_link(link)
        connection = conn_mod.pair(server_url, code)
    except conn_mod.PairError as exc:
        log.error("%s", exc)
        return None
    log.info("Jumelé au serveur « %s » (%s), client #%s.", connection["server_name"], server_url, connection["client_id"])
    return connection


def _wait_local_link(env: Env, stop: threading.Event) -> dict | None:
    """Mode both : attendre le lien local écrit par le serveur, puis se jumeler à 127.0.0.1."""
    path = env.data_dir / LOCAL_LINK_FILE
    while not stop.is_set():
        if path.exists():
            code = path.read_text(encoding="utf-8").strip()
            try:
                connection = conn_mod.pair(f"http://127.0.0.1:{env.port}", code, name="Client local")
            except conn_mod.PairError as exc:
                log.warning("Jumelage local pas encore possible (%s)", exc)
                stop.wait(5)
                continue
            path.unlink(missing_ok=True)
            log.info("Client local jumelé au serveur du même conteneur (client #%s).", connection["client_id"])
            return connection
        stop.wait(3)
    return None


def run_client(env: Env | None = None, stop: threading.Event | None = None) -> None:
    env = env or load_env()
    if env.mode == "client":
        setup_logging(env.logs_dir, env.log_level, "client.log")
    stop = stop or threading.Event()

    db = open_client_db(env.client_db_path)
    version, config = load_config(db)
    log.info("Client prêt (base v%s, config v%s, %d bibliothèque(s))", db.version, version, len(config["libraries"]))

    path = env.data_dir / "connection.json"
    connections = conn_mod.load(path)
    if not connections:
        if env.mode == "both":
            connection = _wait_local_link(env, stop)
        elif env.link:
            connection = _pair_from_link(env, env.link)
        else:
            log.warning("Aucun LINK : démarre le client avec LINK=<lien donné par le serveur>.")
            connection = None
        if connection is None:
            while not stop.wait(3600):
                pass
            return
        connections = [connection]
        conn_mod.save(path, connections)
    elif env.link:
        log.info("Déjà jumelé : LINK est ignoré.")

    local_trusted = env.mode == "both" and connections[0]["server_url"].startswith("http://127.0.0.1:")
    link = ClientLink(db, connections[0], stop, local_trusted=local_trusted, plex_dir=env.plex_dir)
    queue = JobQueue(db, env.plex_dir, env.temp_dir, emit=link.emit)
    queue.stop = stop
    link.jobs = queue
    queue.start()
    from apps.client.core.library import LibraryScanner, http_episodes, http_lookup
    LibraryScanner(db, env.plex_dir, http_lookup(connections[0]), on_change=link.refresh_state, stop=stop,
                   episodes=http_episodes(connections[0])).start()
    link.run()
    while not stop.wait(3600):     # révoqué / protocole incompatible : on reste en vie sans insister
        pass
