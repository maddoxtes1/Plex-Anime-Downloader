-- Avertissement montré une fois à chaque nouveau compte (« Je comprends »). Les comptes qui
-- existent déjà sont considérés comme l'ayant lu.
ALTER TABLE users ADD COLUMN notice_accepted_at INTEGER;
UPDATE users SET notice_accepted_at = CAST(strftime('%s', 'now') AS INTEGER);
