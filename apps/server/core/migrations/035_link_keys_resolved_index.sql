-- Débit des crawlers de liens en direct (page Crawlers rafraîchie toutes les 5 s) : les liens
-- résolus récemment se lisent par l'index au lieu de parcourir tous les liens.
CREATE INDEX IF NOT EXISTS idx_link_keys_resolved ON link_keys(resolved_at);
