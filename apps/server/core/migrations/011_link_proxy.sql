-- D45 : proxy HTTP (Gluetun HTTPPROXY=on, port 8888) optionnel sur une sortie, pour les
-- crawlers de liens : lien.php refuse Flaresolverr mais accepte une requête normale via proxy.
ALTER TABLE egresses ADD COLUMN proxy_url TEXT;
ALTER TABLE egresses ADD COLUMN proxy_ip TEXT;
