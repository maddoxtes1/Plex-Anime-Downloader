-- Admin (Sources) : liens résolus dans la dernière heure / 5 minutes, dernier lecteur résolu.
CREATE INDEX IF NOT EXISTS idx_link_keys_resolved ON link_keys(resolved_at);
