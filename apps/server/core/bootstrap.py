"""Sorties réseau déclarées dans l'environnement (phase 12, déploiement en 5 minutes).

`FLARESOLVERR_URLS` et `PROXY_URLS` (séparées par des virgules) : chaque URL absente de la base
est ajoutée au démarrage (`flaresolverr-1`, `proxy-1`…). Quand au moins une est ajoutée, les
crawlers encore sans sortie s'en voient attribuer une, à tour de rôle : catalogues -> Flaresolverr,
liens -> proxys. Une URL déjà connue n'est jamais retouchée : ce qui est changé dans l'admin reste.
"""
from __future__ import annotations

from apps.server.core import egress as eg
from apps.server.core import proxies
from apps.shared.db import Database
from apps.shared.log import get_logger

log = get_logger("bootstrap")


def _free_name(db: Database, table: str, prefix: str) -> str:
    n = 1
    while db.one(f"SELECT 1 FROM {table} WHERE name = ?", (f"{prefix}-{n}",)):
        n += 1
    return f"{prefix}-{n}"


def _add_all(db: Database, urls, table: str, column: str, prefix: str, normalize, add) -> list[int]:
    added = []
    for raw in urls:
        try:
            url = normalize(raw)
        except eg.EgressError:
            log.error("%s : URL invalide ignorée (%s)", prefix.upper(), raw)
            continue
        if db.one(f"SELECT 1 FROM {table} WHERE {column} = ?", (url,)):
            continue
        added.append(add(db, _free_name(db, table, prefix), url))
        log.info("Ajouté depuis l'environnement : %s %s", prefix, url)
    return added


def _spread(db: Database, kind: str, column: str, ids: list[int]) -> None:
    rows = db.all(f"SELECT id FROM crawlers WHERE kind = ? AND {column} IS NULL ORDER BY id", (kind,))
    for i, row in enumerate(rows):
        db.execute(f"UPDATE crawlers SET {column} = ? WHERE id = ?", (ids[i % len(ids)], row["id"]))


def seed_network(db: Database, env) -> None:
    new_egresses = _add_all(db, env.flaresolverr_urls, "egresses", "flaresolverr_url", "flaresolverr",
                            eg.normalize_url, eg.add_egress)
    new_proxies = _add_all(db, env.proxy_urls, "proxies", "url", "proxy",
                           proxies.normalize_proxy, proxies.add_proxy)
    if not (new_egresses or new_proxies):
        return
    from apps.server.scheduler.catalog_crawler import CatalogCrawlerManager
    CatalogCrawlerManager(db).ensure_rows()
    if new_egresses:
        _spread(db, "catalog", "egress_id", [r["id"] for r in db.all("SELECT id FROM egresses ORDER BY id")])
    if new_proxies:
        _spread(db, "links", "proxy_id", [r["id"] for r in db.all("SELECT id FROM proxies ORDER BY id")])
