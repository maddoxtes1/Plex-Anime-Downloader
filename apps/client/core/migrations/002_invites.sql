-- Phase 10 (D50) : invitations sur ce client. Le secret de l'invitation reste dans le lien
-- (après « # ») ; le client ne garde que la clé publique qui en dérive.
CREATE TABLE invites (
    id          INTEGER PRIMARY KEY,
    invite_pk   BLOB NOT NULL UNIQUE CHECK (length(invite_pk) = 32),
    permissions TEXT NOT NULL DEFAULT '{}',
    label       TEXT NOT NULL DEFAULT '',
    created_by  INTEGER,
    created_at  INTEGER NOT NULL,
    expires_at  INTEGER NOT NULL,
    used_by     INTEGER,
    used_at     INTEGER
);
