"""Point d'entrée unique : MODE=client | server | both (D17)."""
from __future__ import annotations

import os
import sys

from apps.shared.env import EnvError, load_env


def healthcheck(env) -> int:
    """HEALTHCHECK de Docker : le site répond (server / both) ; un client seul est sain s'il tourne."""
    if not env.runs_server:
        return 0
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{env.port}/healthz", timeout=4) as response:
            return 0 if response.status == 200 else 1
    except OSError:
        return 1


def main() -> int:
    try:
        env = load_env()
    except EnvError as exc:
        print(f"Configuration invalide : {exc}", file=sys.stderr)
        return 2

    if "--healthcheck" in sys.argv:
        return healthcheck(env)

    if env.mode == "client":
        from apps.client.app import run_client
        run_client(env)
        return 0

    # server / both : gunicorn, un seul worker (le hub des clients vit en mémoire).
    args = [
        "gunicorn",
        "--workers", "1",
        "--threads", str(env.threads),
        "--bind", f"0.0.0.0:{env.port}",
        "--access-logfile", "-",
        "--graceful-timeout", "20",
        "apps.server.app:create_app()",
    ]
    if "--dev" in sys.argv:
        from apps.server.app import create_app
        create_app(env).run(host="0.0.0.0", port=env.port, threaded=True)
        return 0
    os.execvp(args[0], args)
    return 1  # jamais atteint


if __name__ == "__main__":
    raise SystemExit(main())
