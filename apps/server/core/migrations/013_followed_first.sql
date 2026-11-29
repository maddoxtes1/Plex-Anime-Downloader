-- Phase 9 (D49) : date d'arrivée de chaque lien (mode « une fois » : seulement ce qui existait
-- quand le client a ajouté l'anime) et mode des séries suivies par chaque client.
ALTER TABLE episode_links ADD COLUMN created_at INTEGER NOT NULL DEFAULT 0;
ALTER TABLE client_subscriptions ADD COLUMN mode TEXT NOT NULL DEFAULT 'auto';
ALTER TABLE client_subscriptions ADD COLUMN since INTEGER NOT NULL DEFAULT 0;
