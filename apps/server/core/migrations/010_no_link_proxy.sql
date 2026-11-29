-- D44 : plus de proxy HTTP par sortie. Gluetun est devant Flaresolverr seulement ; les crawlers
-- de liens appellent lien.php en direct (IP du serveur).
ALTER TABLE egresses DROP COLUMN proxy_url;
ALTER TABLE egresses DROP COLUMN proxy_ip;
UPDATE crawlers SET egress_id = NULL WHERE kind = 'links';
-- Un seul crawler de liens par source (une seule IP : plusieurs ne servent à rien).
DELETE FROM crawlers WHERE kind = 'links' AND id NOT IN (SELECT MIN(id) FROM crawlers WHERE kind = 'links' GROUP BY source_id);
