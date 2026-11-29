-- D46 : les proxys HTTP (Gluetun HTTPPROXY=on) sont séparés des sorties Flaresolverr.
CREATE TABLE proxies (
    id           INTEGER PRIMARY KEY,
    name         TEXT NOT NULL UNIQUE,
    url          TEXT NOT NULL UNIQUE,              -- http://hôte:port
    status       TEXT NOT NULL DEFAULT 'unknown',   -- unknown | ok | offline | paused
    paused_until INTEGER,
    fail_streak  INTEGER NOT NULL DEFAULT 0,
    last_ip      TEXT,
    last_check   INTEGER
);
ALTER TABLE crawlers ADD COLUMN proxy_id INTEGER REFERENCES proxies(id) ON DELETE SET NULL;  -- liens : NULL = direct

-- Reprise des proxys mis sur des sorties (migration 011).
INSERT INTO proxies (name, url, last_ip)
    SELECT name || '-proxy', proxy_url, proxy_ip FROM egresses WHERE proxy_url IS NOT NULL;
UPDATE crawlers SET proxy_id = (SELECT p.id FROM proxies p JOIN egresses e ON p.url = e.proxy_url WHERE e.id = crawlers.egress_id)
    WHERE kind = 'links' AND egress_id IS NOT NULL;
UPDATE crawlers SET egress_id = NULL WHERE kind = 'links';
ALTER TABLE egresses DROP COLUMN proxy_url;
ALTER TABLE egresses DROP COLUMN proxy_ip;
