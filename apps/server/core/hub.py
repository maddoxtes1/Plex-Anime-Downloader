"""Clients connectés (WebSocket) : qui est en ligne, envoyer un message, attendre une réponse.

Vit en mémoire : un seul worker gunicorn (system_client_server.md §8.4).
"""
from __future__ import annotations

import collections
import queue
import secrets
import threading
import time

from apps.shared import protocol
from apps.shared.log import get_logger

log = get_logger("hub")


class Connection:
    def __init__(self, client_id: int):
        self.client_id = client_id
        self.outbox: queue.Queue[str | None] = queue.Queue(maxsize=1000)
        self.closed = threading.Event()

    def send(self, kind: str, **fields) -> None:
        self.outbox.put_nowait(protocol.encode(kind, "to_client", **fields))

    def close(self) -> None:
        self.closed.set()
        try:
            self.outbox.put_nowait(None)
        except queue.Full:
            pass


class Hub:
    def __init__(self):
        self._connections: dict[int, Connection] = {}
        self._waiting: dict[str, tuple[threading.Event, dict]] = {}
        self._lock = threading.Lock()
        # Derniers états de téléchargement envoyés par chaque client (affichage en direct).
        self._jobs: dict[int, dict[int, dict]] = collections.defaultdict(dict)

    def register(self, client_id: int) -> Connection:
        connection = Connection(client_id)
        with self._lock:
            old = self._connections.get(client_id)
            self._connections[client_id] = connection
        if old is not None:
            old.close()   # même token connecté deux fois : la plus récente gagne
        return connection

    def unregister(self, connection: Connection) -> None:
        with self._lock:
            if self._connections.get(connection.client_id) is connection:
                del self._connections[connection.client_id]
        connection.close()

    def is_online(self, client_id: int) -> bool:
        with self._lock:
            return client_id in self._connections

    def online_ids(self) -> set[int]:
        with self._lock:
            return set(self._connections)

    def send(self, client_id: int, kind: str, **fields) -> bool:
        with self._lock:
            connection = self._connections.get(client_id)
        if connection is None:
            return False
        connection.send(kind, **fields)
        return True

    def disconnect(self, client_id: int) -> None:
        with self._lock:
            connection = self._connections.pop(client_id, None)
        if connection is not None:
            connection.close()

    # --- File de téléchargement des clients (affichage) ----------------------------
    def job_status(self, client_id: int, message: dict) -> None:
        with self._lock:
            jobs = self._jobs[client_id]
            jobs[message["job_id"]] = {**message, "at": int(time.time())}
            if len(jobs) > 200:
                for key in sorted(jobs, key=lambda k: jobs[k]["at"])[:len(jobs) - 200]:
                    del jobs[key]

    def jobs(self, client_id: int) -> list[dict]:
        with self._lock:
            return sorted(self._jobs.get(client_id, {}).values(), key=lambda j: j["at"], reverse=True)

    # --- Requête / réponse (ex. réclamation) ---------------------------------
    def request(self, client_id: int, kind: str, timeout: float = 15, **fields) -> dict | None:
        """Envoie un message avec un `request_id` et attend la réponse du client (ou None)."""
        request_id = secrets.token_urlsafe(12)
        event, box = threading.Event(), {}
        with self._lock:
            self._waiting[request_id] = (event, box)
        try:
            if not self.send(client_id, kind, request_id=request_id, **fields):
                return None
            if not event.wait(timeout):
                return None
            return box.get("message")
        finally:
            with self._lock:
                self._waiting.pop(request_id, None)

    def answer(self, message: dict) -> None:
        with self._lock:
            waiting = self._waiting.get(message.get("request_id", ""))
        if waiting is not None:
            event, box = waiting
            box["message"] = message
            event.set()
