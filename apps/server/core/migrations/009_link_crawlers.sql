-- Phase 5 : crawlers de liens (D39).
-- lien.php d'Anime-Sama refuse Flaresolverr (erreur « origine ») : les crawlers de liens font des
-- requêtes HTTP normales, soit par le proxy HTTP du Gluetun de la sortie (même IP VPN que son
-- Flaresolverr), soit en direct (IP du serveur) si la sortie n'a pas de proxy / pas de sortie.
ALTER TABLE egresses ADD COLUMN proxy_url TEXT;          -- ex. http://gluetun-1:8888 (facultatif)
ALTER TABLE egresses ADD COLUMN proxy_ip TEXT;           -- IP publique vue par le proxy au dernier test

-- Pourquoi un lien n'a pas pu être résolu (affiché dans l'admin).
ALTER TABLE episode_links ADD COLUMN last_error TEXT;
