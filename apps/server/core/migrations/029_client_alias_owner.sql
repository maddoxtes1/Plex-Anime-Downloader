-- Mon compte : un nom à moi pour un client, le retirer de ma liste ; propriétaire connu du serveur
-- (celui qui l'a réclamé) pour qu'il puisse le supprimer.
ALTER TABLE client_members_public ADD COLUMN alias TEXT;
ALTER TABLE client_members_public ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0;
ALTER TABLE clients ADD COLUMN owner_id INTEGER REFERENCES users(id) ON DELETE SET NULL;
-- Clients déjà réclamés avec un seul membre : c'est lui le propriétaire.
UPDATE clients SET owner_id = (SELECT MIN(m.user_id) FROM client_members_public m WHERE m.client_id = clients.id)
 WHERE claimed = 1 AND (SELECT COUNT(*) FROM client_members_public m WHERE m.client_id = clients.id) = 1;
