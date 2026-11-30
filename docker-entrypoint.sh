#!/bin/sh
# Démarre en root seulement pour adapter l'utilisateur « app » à PUID / PGID (comme les images
# linuxserver : les fichiers rangés dans Plex appartiennent au bon utilisateur), puis lâche root.
set -e
DATA_DIR="${DATA:-/data}"
PLEX_DIR="${PLEX:-/plex}"

if [ "$(id -u)" = "0" ]; then
    PUID="${PUID:-1000}"
    PGID="${PGID:-1000}"
    [ "$(id -g app)" = "$PGID" ] || groupmod -o -g "$PGID" app
    [ "$(id -u app)" = "$PUID" ] || usermod -o -u "$PUID" app
    mkdir -p "$DATA_DIR"
    # Tout ce qui est à l'app (base, logs, en cours). Peut échouer sur certains partages (NFS, SMB).
    chown -R app:app "$DATA_DIR" 2>/dev/null || echo "ATTENTION : impossible de changer le propriétaire de $DATA_DIR." >&2
    [ -d "$PLEX_DIR" ] && chown app:app "$PLEX_DIR" 2>/dev/null || true   # le dossier seulement
    if ! setpriv --reuid="$PUID" --regid="$PGID" --clear-groups test -w "$PLEX_DIR"; then
        echo "ATTENTION : $PLEX_DIR n'est pas modifiable par PUID=$PUID / PGID=$PGID." >&2
    fi
    exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups "$@"
fi
exec "$@"
