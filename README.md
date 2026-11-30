# Plex Anime Downloader v2

Télécharge des animes (VOSTFR / VF) depuis **Anime-Sama** et **FrAnime**, et les range directement dans tes bibliothèques Plex.

- Un **site** pour chercher dans le catalogue, voir le planning de la semaine et ajouter un anime, une saison ou un OAV.
- Les **nouveaux épisodes** d'un anime suivi partent tout seuls.
- Le **rangement** suit le format que tu choisis, avec un aperçu. Une bibliothèque peut recevoir les séries, les OAV, les films ou un mélange des trois.
- Chaque saison est **indexée sur AniList** : titres propres, images, année. Les doublons entre sources sont fusionnés.
- **Plusieurs utilisateurs** : tu invites des amis sur ton client avec des permissions, ou ils branchent leur propre client sur ton serveur.

## Fonctionnement

L'app a deux morceaux, dans **une seule image Docker** :

| Morceau | Rôle |
|---|---|
| **Serveur** | Le site, les comptes, le catalogue (crawlers des sources), les liens des épisodes, l'indexation AniList. |
| **Client** | Télécharge les épisodes et les range dans Plex. Il garde ses réglages, sa liste et ses membres. Il obéit seulement aux actions signées dans le navigateur de leur propriétaire. |

`MODE=both` fait tourner les deux dans le même conteneur. C'est le cas normal à la maison.

Les mots de passe ne quittent **jamais le navigateur** : le serveur garde seulement des clés publiques. Garde le **code de récupération** donné à la création du compte.

Les sites passent par Cloudflare. Il faut donc au moins **une sortie Flaresolverr**, et de préférence plusieurs, chacune derrière son VPN (Gluetun), donc chacune avec sa propre IP. Si une sortie est bannie, elle se met en pause et les crawlers passent sur une autre.

## Installation en 5 minutes

Il faut Docker et Docker Compose.

```sh
git clone -b main-V2 https://github.com/maddoxtes1/Plex-Anime-Downloader.git
cd Plex-Anime-Downloader
cp docker-compose.example.yml docker-compose.yml
cp .env.example .env
```

1. **Remplis `.env`** :
   - `PLEX_PATH` : le dossier qui contient tes bibliothèques ;
   - `PUID` / `PGID` : le résultat de la commande `id` ;
   - le fournisseur VPN et ses clés WireGuard. Pour les variables de ton fournisseur, voir le [wiki de Gluetun](https://github.com/qdm12/gluetun-wiki).
2. **Démarre** :
   ```sh
   docker compose up -d --build
   docker compose logs app
   ```
   Les logs affichent un **code de setup**.
3. Ouvre `http://<ta-machine>:8080/setup` et crée le compte admin avec ce code.
4. Dans **Réglages** du client, crée au moins une **bibliothèque** : un nom, un sous-dossier de `PLEX_PATH`, les langues et les catégories.
5. Cherche un anime, clique **Ajouter**. Le téléchargement démarre dès que les liens sont prêts.

Le compose d'exemple démarre **3 sorties**, une paire `gluetun-N` + `flaresolverr-N` chacune. Au premier démarrage, elles sont ajoutées toutes seules (`FLARESOLVERR_URLS`, `PROXY_URLS`) et réparties sur les crawlers. Tout se règle ensuite dans **Admin → Sorties réseau** et **Admin → Crawlers**.

Tu n'as pas de VPN ? Garde un seul `flaresolverr` sans `network_mode` et mets `FLARESOLVERR_URLS: http://flaresolverr:8191`. Tout part alors de l'IP de ta machine, et le risque de ban est plus grand.

> Compte environ **400 Mo de RAM par Flaresolverr**, car chacun lance un Chrome.

## Autres installations

**Serveur seul** (sur un VPS, pour des amis qui ont leur propre client) : `MODE: server`, le volume `/data` seulement, et les mêmes sorties.

**Client seul** (branché sur le serveur d'un ami) :

```yaml
services:
  client:
    image: plex-anime-downloader:v2      # ou build: .
    environment:
      MODE: client
      LINK: https://anime.ami.com/link/ABCD-1234   # lien de jumelage donné par le site
      PUID: 1000
      PGID: 1000
    volumes:
      - ./data:/data
      - /chemin/vers/plex:/plex
    restart: unless-stopped
```

`LINK` sert seulement au premier démarrage. Ensuite, les logs du client affichent un **lien de réclamation** : ouvre-le une fois connecté au site, et le client devient le tien. Le client ouvre seulement des connexions sortantes, donc il marche aussi derrière Gluetun (`network_mode: "service:gluetun"`).

**Site public** : mets le site derrière HTTPS (Cloudflare Tunnel, Caddy…), avec `PUBLIC_URL=https://…` et `TRUST_PROXY=1`.

## Variables d'environnement

| Variable | Modes | Défaut | Rôle |
|---|---|---|---|
| `MODE` | tous | `client` | `client`, `server` ou `both` |
| `PUBLIC_URL` | server, both | – | Adresse du site, utilisée dans les liens d'invitation et de jumelage |
| `PORT` | server, both | `8080` | Port du site |
| `LINK` | client | – | Lien de jumelage, lu au premier démarrage seulement |
| `ADMIN_SETUP_CODE` | server, both | aléatoire | Code de setup fixé à l'avance |
| `FLARESOLVERR_URLS` | server, both | – | Sorties Flaresolverr ajoutées au démarrage, séparées par des virgules |
| `PROXY_URLS` | server, both | – | Proxys HTTP (Gluetun `HTTPPROXY=on`, port 8888) pour les liens des épisodes |
| `TRUST_PROXY` | server, both | `0` | `1` derrière un tunnel ou un reverse proxy, pour lire la vraie IP des visiteurs |
| `PUID` / `PGID` | tous | `1000` | Propriétaire des fichiers créés |
| `TZ` | tous | `Europe/Paris` | Fuseau horaire : jour du planning, horaire de téléchargement |
| `LOG_LEVEL` | tous | `INFO` | `DEBUG`, `INFO`, `WARNING` ou `ERROR` |
| `THREADS` | server, both | `64` | Threads du site |

| Volume | Contenu |
|---|---|
| `/data` | Bases SQLite, clés, logs, téléchargements en cours. **À sauvegarder.** |
| `/plex` | Le dossier qui contient les bibliothèques : un sous-dossier par bibliothèque. Modes client et both. |

## Rangement des fichiers

Chaque bibliothèque a son format de dossier et de fichier, avec un aperçu dans les Réglages. Les variables disponibles :

| Variable | Exemple |
|---|---|
| `{series}` | `Shakugan no Shana` |
| `{season}` | `1` (et `{season:02}` donne `01`) |
| `{episode}` | `5` (et `{episode:02}` donne `05`) |
| `{lang}` | `vostfr` |
| `{episode_title}` | titre de l'épisode (AniList) |
| `{year}` | `2005` |
| `{source}` | `anime-sama` |
| `{part}` | `OAV 1`, `Film 2` |
| `{title}` | titre AniList propre de l'OAV ou du film |

Les formats par défaut :

| Contenu | Chemin |
|---|---|
| Série | `{series}/Season {season}/{series}_s{season}_{episode:02}.mp4` |
| OAV dans la série | `{series}/{part}/{series} - {part} - {episode:02}.mp4` |
| OAV comme une série à part | `{title}/Season 01/{title} - S01E{episode:02}.mp4` |
| Film | `{title} ({year})/{title} ({year}).mp4` |

## Mise à jour

```sh
git pull
docker compose up -d --build
```

La base se met à jour toute seule au démarrage (migrations numérotées). Fais une copie de `/data` avant une grosse mise à jour.

## Développement

Les tests tournent dans Docker :

```sh
docker build --target test -t pad-test .
docker run --rm pad-test
```

Le téléchargement des vidéos utilise [mp4mdl](https://pypi.org/project/MP4MDL/).
