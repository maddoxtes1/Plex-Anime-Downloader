-- Plus de pause des sorties / proxys après un échec (Cloudflare, ban) : on réessaie toujours,
-- et on compte seulement les échecs (affichés dans l'admin).
ALTER TABLE egresses ADD COLUMN fail_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE egresses ADD COLUMN last_fail_at INTEGER;
ALTER TABLE proxies ADD COLUMN fail_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE proxies ADD COLUMN last_fail_at INTEGER;
UPDATE egresses SET status = 'ok', paused_until = NULL WHERE status = 'paused';
UPDATE proxies SET status = 'ok', paused_until = NULL WHERE status = 'paused';
