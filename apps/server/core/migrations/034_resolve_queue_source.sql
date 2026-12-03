-- File de résolution : la source de chaque lien, indexée. Sans elle, choisir le prochain lien
-- d'une source triait toute la file (5 s sur 250 000 liens Anikoto, dans une transaction d'écriture
-- qui bloquait la base). Remplie par un déclencheur : chaque insertion la reçoit d'office.
ALTER TABLE resolve_queue ADD COLUMN source_id INTEGER;
UPDATE resolve_queue SET source_id = (
    SELECT sp.source_id FROM link_keys lk JOIN site_langs sl ON sl.id = lk.site_lang_id
    JOIN site_seasons ss ON ss.id = sl.site_season_id JOIN site_pages sp ON sp.id = ss.site_page_id
    WHERE lk.id = resolve_queue.link_key_id);
CREATE TRIGGER resolve_queue_source AFTER INSERT ON resolve_queue WHEN NEW.source_id IS NULL
BEGIN
    UPDATE resolve_queue SET source_id = (
        SELECT sp.source_id FROM link_keys lk JOIN site_langs sl ON sl.id = lk.site_lang_id
        JOIN site_seasons ss ON ss.id = sl.site_season_id JOIN site_pages sp ON sp.id = ss.site_page_id
        WHERE lk.id = NEW.link_key_id)
    WHERE link_key_id = NEW.link_key_id;
END;
CREATE INDEX idx_resolve_queue_source ON resolve_queue(source_id, first_time DESC, queued_at, link_key_id);
