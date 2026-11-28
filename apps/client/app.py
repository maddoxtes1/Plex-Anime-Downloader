"""Boucle principale du client (modes client et both).

Phase 1 : ouvre la base et attend. Jumelage, WebSocket et jobs arrivent en phases 6-7.
"""
from __future__ import annotations

import threading

from apps.client.core.db import load_config, open_client_db
from apps.shared.env import Env, load_env
from apps.shared.log import get_logger, setup_logging

log = get_logger("client")


def run_client(env: Env | None = None, stop: threading.Event | None = None) -> None:
    env = env or load_env()
    if env.mode == "client":
        setup_logging(env.logs_dir, env.log_level, "client.log")
    stop = stop or threading.Event()

    db = open_client_db(env.client_db_path)
    version, config = load_config(db)
    log.info("Client prêt (base v%s, config v%s, %d bibliothèque(s))",
             db.version, version, len(config["libraries"]))

    connection_file = env.data_dir / "connection.json"
    if not connection_file.exists():
        if env.mode == "both":
            log.info("Mode both : jumelage automatique au serveur local (phase 7).")
        elif env.link:
            log.info("LINK fourni : le jumelage sera fait en phase 6.")
        else:
            log.warning("Aucun LINK : démarre le client avec LINK=<lien donné par le serveur>.")

    while not stop.wait(60):
        pass
