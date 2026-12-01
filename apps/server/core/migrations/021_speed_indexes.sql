-- Vitesse du catalogue : « cette œuvre est-elle sur un site ? » cherche aussi dans episode_map par œuvre.
CREATE INDEX IF NOT EXISTS idx_episode_map_media ON episode_map(media_id);
