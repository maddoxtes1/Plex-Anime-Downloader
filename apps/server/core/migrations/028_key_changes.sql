-- Changement de mot de passe : certificats « ancienne clé -> nouvelle clé » signés par l'ancienne.
-- Gardés pour les clients hors ligne : livrés à leur prochaine connexion (ils ne servent qu'une fois).
CREATE TABLE IF NOT EXISTS key_changes (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    cert       TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_key_changes_user ON key_changes(user_id, id);
