"""Vitesse du site :

- fichiers statiques (CSS, JS, images) gardés un an par le navigateur, avec la date du fichier dans
  l'adresse (`?v=…`) : une nouvelle version change l'adresse, donc elle est prise tout de suite ;
- pages HTML et JSON compressées (gzip) quand le navigateur l'accepte.
"""
from __future__ import annotations

import gzip
import os

from flask import Flask, request

STATIC_MAX_AGE = 365 * 24 * 3600
COMPRESS_MIN = 1024
COMPRESS_TYPES = ("text/html", "application/json", "text/css", "application/javascript", "text/javascript")


def init_speed(app: Flask) -> None:
    app.config["SEND_FILE_MAX_AGE_DEFAULT"] = STATIC_MAX_AGE
    versions: dict[str, str] = {}

    @app.url_defaults
    def _static_version(endpoint, values):
        if endpoint != "static" or "filename" not in values or "v" in values:
            return
        name = values["filename"]
        if name not in versions or app.debug:
            try:
                versions[name] = str(int(os.path.getmtime(os.path.join(app.static_folder, name))))
            except OSError:
                versions[name] = "0"
        values["v"] = versions[name]

    @app.after_request
    def _compress(response):
        if (response.direct_passthrough or response.status_code < 200 or response.status_code >= 300
                or "gzip" not in request.headers.get("Accept-Encoding", "")
                or response.headers.get("Content-Encoding")
                or not (response.mimetype or "").startswith(COMPRESS_TYPES)):
            return response
        data = response.get_data()
        if len(data) < COMPRESS_MIN:
            return response
        response.set_data(gzip.compress(data, compresslevel=5))
        response.headers["Content-Encoding"] = "gzip"
        response.headers["Content-Length"] = str(len(response.get_data()))
        vary = response.headers.get("Vary")
        response.headers["Vary"] = f"{vary}, Accept-Encoding" if vary else "Accept-Encoding"
        return response
