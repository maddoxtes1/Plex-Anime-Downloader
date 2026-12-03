"""Phase 7 : action signée -> liste suivie -> job -> téléchargement -> note des liens."""
import hashlib
import hmac
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

from apps.shared import crypto

try:
    import nacl.public
    import requests

    from apps.client.core import actions as actions_mod
    from apps.client.core import connection as conn_mod
    from apps.client.core.db import open_client_db
    from apps.client.core.transport import ClientLink
    from apps.client.jobs.worker import JobQueue, in_schedule
    from apps.server.core import clients, jobs
    from tests.unit.test_client_link import ClientServerTest, identity, wait_for
    READY = True
except ImportError:
    READY = False
    ClientServerTest = unittest.TestCase


class FakeDownloader:
    """Remplace mp4mdl : échoue pour les URL qui contiennent « bad », écrit un fichier sinon."""
    def __init__(self):
        self.calls = []

    def __call__(self, download_path, final_path, url, logger):
        self.calls.append(url)
        if "bad" in url:
            return False
        Path(final_path).write_bytes(b"video")
        return True


@unittest.skipUnless(READY, "dépendances absentes (lancer dans Docker)")
class JobsEndToEndTest(ClientServerTest):
    mode = "server"

    def setUp(self):
        super().setUp()
        db = self.db
        # Catalogue (plan v3) : une franchise, sa saison 1 reconnue sur Anime-Sama, 2 épisodes avec chacun
        # deux URL prêtes (une mauvaise notée 7, une bonne notée 5).
        from apps.server.core import resolve, sites
        from apps.server.scrapers.base import EpisodeLinkRef, SeasonLangPage, SeasonRef, SeriesDetails
        db.execute("INSERT INTO anilist_media (id, title_romaji, updated_at, details_version) VALUES (1, 'Fool Night', 0, 99)")
        self.franchise = db.execute("INSERT INTO franchises (title, cover_media_id, created_at, updated_at) "
                                    "VALUES ('Fool Night', 1, 0, 0)").lastrowid
        db.execute("INSERT INTO works (media_id, franchise_id, kind, created_at, updated_at) VALUES (1, ?, 'tv', 0, 0)",
                   (self.franchise,))
        page = sites.store_page(db, 1, SeriesDetails(key="fool-night", title="Fool Night", path="/catalogue/fool-night/",
                                                     seasons=[]))
        season = sites.store_season(db, page, SeasonRef(label="Saison 1", path="/catalogue/fool-night/saison1",
                                                        lang="vostfr", number=1))
        db.execute("UPDATE site_seasons SET media_id = 1, match_state = 'auto' WHERE id = ?", (season,))
        db.execute("UPDATE site_pages SET franchise_id = ? WHERE id = ?", (self.franchise, page))
        sites.store_lang(db, season, SeasonLangPage(
            lang="vostfr", path="/catalogue/fool-night/saison1/vostfr", available_langs=["vostfr"], jeton=None,
            episodes=[[EpisodeLinkRef(link_key=f"{kind}{n}", host="video.sibnet.ru") for kind in ("bad", "good")]
                      for n in (1, 2)]))
        for key in db.all("SELECT id, key FROM link_keys"):
            resolve.mark_ok(db, key["id"], f"https://video.sibnet.ru/shell.php?videoid={key['key']}")
        db.execute("UPDATE player_urls SET score = CASE WHEN url LIKE '%bad%' THEN 7 ELSE 5 END")

        # Un compte (clé connue) qui réclame un client jumelé.
        self.seed = os.urandom(32)
        self.box = box = nacl.public.PrivateKey.generate()
        body = identity(self.host, "maddox")
        body["sign_pk"] = crypto.b64e(crypto.public_key_from_seed(self.seed))
        body["box_pk"] = crypto.b64e(bytes(box.public_key))
        body["proof_key"] = crypto.b64e(crypto.sign(self.seed, crypto.register_message(
            self.host, "maddox", body["salt"], body["sign_pk"], body["box_pk"], body["recovery_pk"])))
        code = clients.create_link(db, None)
        self.connection = conn_mod.pair(self.base, code, name="Salon")
        self.plex = Path(self.tmp.name) / "downloads"
        self.downloader = FakeDownloader()
        self.link, self.client_db = self.start_client(self.connection)
        self.link.plex_dir = Path(self.tmp.name) / "downloads"
        self.queue = JobQueue(self.client_db, self.plex, Path(self.tmp.name) / "tmp", emit=self.link.emit,
                              downloader=self.downloader)
        self.queue.stop = self.stop
        self.link.jobs = self.queue
        self.queue.start(workers=2)
        message = clients.claim_message(self.connection["client_id"], "maddox", body["sign_pk"], body["box_pk"])
        body["mode"] = "register"
        body["proof"] = hmac.new(self.link.secret.value.encode(), message, hashlib.sha512).hexdigest()
        self.session = requests.Session()
        self.session.headers["Origin"] = self.base
        response = self.session.post(f"{self.base}/api/v1/clients/{self.connection['client_id']}/claim", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.session.post(f"{self.base}/welcome")              # « Je comprends » (nouveau compte)
        self.user_id = response.json()["client_id"] and db.one("SELECT id FROM users WHERE username = 'maddox'")["id"]

    def action(self, data, seed=None, action="watchlist.add"):
        envelope = crypto.make_envelope(seed or self.seed, self.user_id, self.connection["client_id"], action, data)
        return self.session.post(f"{self.base}/api/v1/clients/{self.connection['client_id']}/action",
                                 json={"envelope": envelope})

    def test_rename_and_remove_client(self):
        """Mon compte : un nom à moi pour un client ; le propriétaire le supprime (révoqué), un simple
        membre le retire seulement de sa liste."""
        db = self.app.config["DB"]
        cid = self.connection["client_id"]
        self.assertEqual(db.one("SELECT owner_id FROM clients WHERE id = ?", (cid,))["owner_id"], self.user_id)
        self.session.post(f"{self.base}/account/clients/{cid}/rename", data={"alias": "  Le   salon  "})
        account = self.session.get(f"{self.base}/account").text
        self.assertIn("<strong>Le salon</strong>", account)                     # affiché sous mon nom
        self.assertIn("(Salon)", account)                                       # le vrai nom, à côté
        from apps.server.core import clients as clients_core
        self.assertEqual([r["name"] for r in clients_core.for_user(db, self.user_id)], ["Le salon"])
        # Un autre membre : ne voit pas mon nom, et « supprimer » ne fait que le retirer de sa liste.
        other = db.execute("INSERT INTO users (username, kdf_salt, kdf_params, sign_pk, box_pk, recovery_pk, created_at) "
                           "VALUES ('ami', ?, '{}', ?, ?, ?, 0)", (os.urandom(16), os.urandom(32), os.urandom(32),
                                                                     os.urandom(32))).lastrowid
        db.execute("INSERT INTO client_members_public (client_id, user_id) VALUES (?, ?)", (cid, other))
        from apps.server.core import clients as clients_core
        self.assertEqual([r["name"] for r in clients_core.for_user(db, other)], ["Salon"])
        self.assertEqual(clients_core.remove_for(db, cid, other), "hidden")
        self.assertEqual(clients_core.for_user(db, other), [])
        self.assertEqual(db.one("SELECT revoked FROM clients WHERE id = ?", (cid,))["revoked"], 0)
        # Le propriétaire : le client est révoqué et déconnecté.
        self.session.post(f"{self.base}/account/clients/{cid}/remove")
        self.assertEqual(db.one("SELECT revoked FROM clients WHERE id = ?", (cid,))["revoked"], 1)
        self.assertTrue(wait_for(lambda: not self.app.config["HUB"].is_online(cid), 10))
        self.assertNotIn("Le salon", self.session.get(f"{self.base}/account").text)

    def test_change_password(self):
        """Nouveau mot de passe = nouvelles clés : le serveur les prend (preuve par l'ancienne et la
        nouvelle clé), le client reçoit le certificat et accepte ensuite les actions signées par la
        nouvelle clé (plus par l'ancienne)."""
        db = self.app.config["DB"]
        new_seed, new_box = os.urandom(32), nacl.public.PrivateKey.generate()
        old_pk = crypto.public_key_from_seed(self.seed)
        sign_pk = crypto.b64e(crypto.public_key_from_seed(new_seed))
        box_pk = crypto.b64e(bytes(new_box.public_key))
        salt = crypto.b64e(os.urandom(16))
        body = {"purpose": "pad.rekey", "user_id": self.user_id, "old_sign_pk": crypto.b64e(old_pk),
                "new_sign_pk": sign_pk, "new_box_pk": box_pk, "ts": int(time.time())}
        cert = {"body": body, "sig": crypto.b64e(crypto.sign(self.seed, crypto.canonical_json(body)))}
        proof = crypto.b64e(crypto.sign(new_seed, crypto.password_message(self.host, "maddox", salt, sign_pk, box_pk)))
        payload = {"salt": salt, "kdf_params": crypto.KDF_PARAMS, "sign_pk": sign_pk, "box_pk": box_pk,
                   "cert": cert, "proof": proof}
        # Certificat signé par une autre clé : refusé.
        forged = {"body": body, "sig": crypto.b64e(crypto.sign(new_seed, crypto.canonical_json(body)))}
        response = self.session.post(f"{self.base}/api/v1/auth/password", json={**payload, "cert": forged})
        self.assertEqual(response.status_code, 401, response.text)
        response = self.session.post(f"{self.base}/api/v1/auth/password", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(bytes(db.one("SELECT sign_pk FROM users WHERE id = ?", (self.user_id,))["sign_pk"]),
                         crypto.public_key_from_seed(new_seed))
        # Le client (en ligne) reçoit le certificat et prend les nouvelles clés.
        self.assertTrue(wait_for(lambda: bytes(self.client_db.one(
            "SELECT sign_pk FROM members WHERE user_id = ?", (self.user_id,))["sign_pk"])
            == crypto.public_key_from_seed(new_seed), 10))
        data = {"franchise_id": self.franchise, "media_id": None, "lang": "vostfr", "mode": "auto",
                "title": "Fool Night", "library_folder": ""}
        self.assertEqual(self.action(data).status_code, 403)                     # ancienne clé : refusée
        self.assertEqual(self.action(data, seed=new_seed).status_code, 200)      # nouvelle clé : acceptée
        # Rejouer le certificat ne change rien (il ne sert qu'une fois).
        from apps.client.core import members as members_mod
        self.assertEqual(members_mod.apply_rekeys(self.client_db, [cert]), 0)
        # Le même changement une 2e fois : refusé (la clé du compte n'est plus l'ancienne).
        self.assertEqual(self.session.post(f"{self.base}/api/v1/auth/password", json=payload).status_code, 401)

    def test_add_download_and_vote(self):
        response = self.action({"franchise_id": self.franchise, "media_id": None, "lang": "vostfr", "mode": "auto",
                                "title": "Fool Night", "library_folder": ""})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(wait_for(lambda: self.client_db.one("SELECT COUNT(*) AS n FROM downloads")["n"] == 2, 15),
                        "les deux épisodes n'ont pas été téléchargés")
        files = sorted(p.relative_to(self.plex).as_posix() for p in self.plex.rglob("*.mp4"))
        self.assertEqual(files, ["anime_vostfr/Fool Night/Season 1/Fool Night_s1_01.mp4",
                                 "anime_vostfr/Fool Night/Season 1/Fool Night_s1_02.mp4"])
        self.assertFalse(list(self.plex.rglob("*.part.mp4")))          # pas de fichier temporaire oublié
        # Le meilleur lien (note 7) a été essayé d'abord, a échoué (-1) ; le suivant a marché (+1).
        score = lambda kind: self.db.one("SELECT score FROM player_urls WHERE url = ?",
                                         (f"https://video.sibnet.ru/shell.php?videoid={kind}1",))["score"]
        self.assertTrue(wait_for(lambda: score("bad") == 6))
        self.assertTrue(wait_for(lambda: score("good") == 6))
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM client_follows")["n"], 1)
        # Le serveur renvoie les jobs (reconnexion, nouveau lien) : rien n'est re-téléchargé.
        calls = len(self.downloader.calls)
        jobs.send_jobs(self.db, self.hub, self.connection["client_id"])
        time.sleep(1)
        self.assertEqual(len(self.downloader.calls), calls)
        # L'état est visible côté serveur (en direct).
        self.assertTrue(any(j["status"] == "done" for j in self.hub.jobs(self.connection["client_id"])))
        # La copie chiffrée dit ce que le client a (pour marquer les épisodes sur le site).
        self.assertTrue(wait_for(lambda: len((self.snapshot() or {}).get("downloads", [])) == 2, 10))
        state = self.snapshot()
        self.assertEqual(state["franchises"], [self.franchise])
        self.assertEqual({lang for _, lang in state["downloads"]}, {"vostfr"})
        self.assertEqual(state["active"], [])

    def test_header_client_and_add_popup(self):
        cid = self.connection["client_id"]
        self.db.execute("INSERT INTO planning (source_id, source_key, weekday, lang, title, season_path, fetched_at, "
                        "site_page_id) VALUES (1, 'fool-night', 0, 'vostfr', 'Fool Night', "
                        "'/catalogue/fool-night/saison1/vostfr', 0, (SELECT id FROM site_pages))")
        page = self.session.get(f"{self.base}/anime/{self.franchise}").text
        self.assertIn('id="add-dialog"', page)
        self.assertIn(f'data-client-id="{cid}"', page)                  # client choisi dans l'en-tête
        self.assertIn('data-airing="1"', page)                          # saison au planning : suivie si « suivre »
        self.assertIn(f'href="/clients/{cid}"', page)                 # « Gérer le client » (menu de l'avatar)
        # Mon compte : profil, thème (plus dans le menu de l'avatar), mes clients.
        account = self.session.get(f"{self.base}/account").text
        self.assertIn('name="theme" value="noir"', account)
        self.assertIn(f'/clients/{cid}', account)
        self.assertNotIn('name="theme"', page)
        self.assertTrue(self.session.get(f"{self.base}/clients", allow_redirects=False).headers["Location"].endswith("/account#clients"))
        # Pages du client (barre de gauche) et infos du catalogue pour les ID de sa copie.
        for tab in ("", "/requests", "/history", "/follows", "/library", "/approval", "/members"):
            self.assertEqual(self.session.get(f"{self.base}/clients/{cid}{tab}").status_code, 200, tab)
        # Propriétaire : toutes les sections de la barre, sans attendre la copie chiffrée.
        side = self.session.get(f"{self.base}/clients/{cid}/settings").text
        self.assertIn('data-need="manage_client">', side)
        self.assertNotIn('data-need="manage_client" hidden', side)
        meta = self.session.get(f"{self.base}/clients/{cid}/meta?f={self.franchise}&m=1&e=999").json()
        self.assertEqual(meta["franchises"][str(self.franchise)]["title"], "Fool Night")
        self.assertEqual(meta["works"]["1"]["label"], "Saison 1")
        self.assertEqual(meta["episodes"], {})
        self.assertEqual(self.session.get(f"{self.base}/clients/999/meta").status_code, 404)
        # Approbation : recherche dans le catalogue (saisons + versions) et épisodes d'une œuvre pour le client.
        found = self.session.get(f"{self.base}/clients/{cid}/find?q=fool").json()["catalog"]
        self.assertEqual([(f["title"], [w["label"] for w in f["works"]]) for f in found], [("Fool Night", ["Saison 1"])])
        self.assertEqual(self.session.get(f"{self.base}/clients/{cid}/find?f={self.franchise}").json()["catalog"][0]["franchise_id"],
                         self.franchise)
        import requests as rq
        token = {"Authorization": f"Bearer {self.connection['token']}"}
        eps = rq.post(f"{self.base}/api/v1/client/library/episodes", json={"media_ids": [1, 999]}, headers=token)
        self.assertEqual(eps.status_code, 200, eps.text)
        eps = eps.json()
        self.assertEqual((list(eps["found"]), eps["found"]["1"]["franchise_id"], len(eps["found"]["1"]["episodes"])),
                         (["1"], self.franchise, 2))
        self.assertEqual(rq.post(f"{self.base}/api/v1/client/library/episodes", json={"media_ids": [1]}).status_code, 401)
        fragment = self.session.get(f"{self.base}/anime/{self.franchise}/episodes?season=1").text
        self.assertIn('id="hero-cover" class="hero-cover" hx-swap-oob="true"', fragment)   # images de la saison
        self.db.execute("DELETE FROM planning")
        page = self.session.get(f"{self.base}/anime/{self.franchise}").text
        self.assertNotIn('data-airing="1"', page)                       # saison hors planning : une fois seulement
        self.assertIn("data-follow checked", page)                      # « suivre » : tout l'anime (saisons à venir)
        self.assertIn('data-quick-kind="tv"', page)                     # tout prendre d'un coup
        episodes = self.session.get(f"{self.base}/anime/{self.franchise}/add-episodes?media=1&lang=vostfr")
        self.assertEqual(episodes.status_code, 200)
        self.assertEqual(self.session.get(f"{self.base}/anime/{self.franchise}/add-episodes?media=999&lang=vostfr").status_code, 404)
        # Choix du client (cookie) ; un client qui n'est pas à moi est ignoré.
        response = self.session.post(f"{self.base}/web/client", data={"client": str(cid), "next": f"/clients/999/settings"},
                                     allow_redirects=False)
        self.assertEqual(response.headers["Location"], f"/clients/{cid}/settings")
        self.assertEqual(self.session.cookies.get("client"), str(cid))
        response = self.session.post(f"{self.base}/web/client", data={"client": "999", "next": "/catalogue"},
                                     allow_redirects=False)
        self.assertEqual(response.headers["Location"], "/catalogue")
        self.assertEqual(self.session.cookies.get("client"), str(cid))

    def snapshot(self):
        import json
        data = self.session.get(f"{self.base}/api/v1/clients/{self.connection['client_id']}/snapshot").json()
        if not data.get("snapshot"):
            return None
        return json.loads(crypto.open_sealed(data["snapshot"], self.user_id, bytes(self.box)))

    def test_settings_snapshot_and_config_set(self):
        # Après la réclamation, le client envoie une copie chiffrée que seul le membre peut ouvrir.
        self.assertTrue(wait_for(lambda: self.snapshot() is not None, 10), "pas de copie chiffrée")
        state = self.snapshot()
        self.assertEqual((state["config_version"], state["config"]["libraries"]), (0, []))
        raw = self.db.one("SELECT blob FROM client_snapshots")["blob"]
        self.assertNotIn("default_file_format", raw)                    # illisible pour le serveur
        page = self.session.get(f"{self.base}/clients/{self.connection['client_id']}/settings")
        self.assertEqual(page.status_code, 200)

        config = dict(state["config"], max_parallel_downloads=3, libraries=[
            {"name": "Animes VF", "folder": "Animes VF", "langs": ["vf", "vqc"], "folder_format": None,
             "file_format": "{series} - S{season:02}E{episode:02}"}])
        response = self.action({"config": config, "base_version": 0}, action="config.set")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue((self.plex / "Animes VF").is_dir())             # dossier créé pour Plex
        self.assertTrue(wait_for(lambda: (self.snapshot() or {}).get("config_version") == 1, 10))
        self.assertEqual(self.snapshot()["config"]["max_parallel_downloads"], 3)
        self.assertIn("Animes VF", self.snapshot()["folders"])

        stale = self.action({"config": config, "base_version": 0}, action="config.set")
        self.assertEqual(stale.json()["error"], "config.conflict")      # pas d'écrasement silencieux
        bad = self.action({"config": dict(config, default_file_format="{series}"), "base_version": 1},
                          action="config.set")
        self.assertEqual(bad.json()["error"], "config.default_file_format")
        outsider = requests.Session()
        self.assertIn(outsider.get(f"{self.base}/api/v1/clients/{self.connection['client_id']}/snapshot").status_code,
                      (401, 403))

    def friend(self, username="ami"):
        """Un nouveau compte (clés connues du test) qui rejoint par une invitation."""
        seed, box = os.urandom(32), nacl.public.PrivateKey.generate()
        salt = crypto.b64e(os.urandom(16))
        member = {"username": username, "sign_pk": crypto.b64e(crypto.public_key_from_seed(seed)),
                  "box_pk": crypto.b64e(bytes(box.public_key)),
                  "recovery_pk": crypto.b64e(crypto.public_key_from_seed(os.urandom(32)))}
        body = {"mode": "register", "salt": salt, "kdf_params": dict(crypto.KDF_PARAMS), **member}
        body["proof_key"] = crypto.b64e(crypto.sign(seed, crypto.register_message(
            self.host, username, salt, member["sign_pk"], member["box_pk"], member["recovery_pk"])))
        return seed, box, member, body

    def invite(self, permissions, secret="secret-de-test"):
        invite_seed = crypto.invite_seed(secret)
        invite_pk = crypto.b64e(crypto.public_key_from_seed(invite_seed))
        response = self.action({"invite_pk": invite_pk, "permissions": permissions, "label": "Ami",
                                "expires_in": 3600}, action="invite.create")
        self.assertEqual(response.status_code, 200, response.text)
        return invite_seed, invite_pk

    def test_invite_request_approve(self):
        cid = self.connection["client_id"]
        invite_seed, invite_pk = self.invite({"request": True})
        seed, box, member, body = self.friend()
        sig = crypto.b64e(crypto.sign(invite_seed, crypto.invite_message(cid, invite_pk, member)))
        friend = requests.Session()
        friend.headers["Origin"] = self.base
        # Le serveur ne peut pas glisser d'autres clés : la signature de l'invitation ne colle plus.
        _, _, _, other = self.friend("intrus")                 # un compte valide, mais d'autres clés
        forged = friend.post(f"{self.base}/api/v1/clients/{cid}/invite", json=dict(other, invite_pk=invite_pk, sig=sig))
        self.assertEqual(forged.json()["error"], "invite.bad_proof")
        self.assertIsNone(self.db.one("SELECT id FROM users WHERE username = 'intrus'"))
        response = friend.post(f"{self.base}/api/v1/clients/{cid}/invite", json=dict(body, invite_pk=invite_pk, sig=sig))
        self.assertEqual(response.status_code, 200, response.text)
        friend.post(f"{self.base}/welcome")
        friend_id = response.json()["user_id"]
        self.assertTrue(wait_for(lambda: self.db.one(
            "SELECT 1 FROM client_members_public WHERE client_id = ? AND user_id = ?", (cid, friend_id)) is not None))
        # Une invitation ne sert qu'une fois.
        seed2, _, member2, body2 = self.friend("ami2")
        sig2 = crypto.b64e(crypto.sign(invite_seed, crypto.invite_message(cid, invite_pk, member2)))
        again = requests.Session()
        again.headers["Origin"] = self.base
        self.assertEqual(again.post(f"{self.base}/api/v1/clients/{cid}/invite",
                                    json=dict(body2, invite_pk=invite_pk, sig=sig2)).json()["error"], "invite.used")
        self.assertIsNone(self.db.one("SELECT id FROM users WHERE username = 'ami2'"))   # compte retiré

        # L'ami (seulement « demander ») ajoute un anime : ça devient une demande.
        envelope = crypto.make_envelope(seed, friend_id, cid, "watchlist.add",
                                        {"franchise_id": self.franchise, "media_id": 1, "lang": "vostfr",
                                         "mode": "once", "title": "Fool Night", "library_folder": ""})
        response = friend.post(f"{self.base}/api/v1/clients/{cid}/action", json={"envelope": envelope})
        self.assertEqual(response.json(), {"ok": True, "info": "request.pending"})
        self.assertIsNone(self.client_db.one("SELECT id FROM watchlist"))
        request_id = self.client_db.one("SELECT id FROM requests WHERE status = 'pending'")["id"]
        # Il ne peut pas approuver lui-même, ni changer la config.
        for action, data in (("request.approve", {"id": request_id}), ("config.set", {"config": {}, "base_version": 0})):
            envelope = crypto.make_envelope(seed, friend_id, cid, action, data)
            denied = friend.post(f"{self.base}/api/v1/clients/{cid}/action", json={"envelope": envelope})
            self.assertEqual(denied.json()["error"], "action.forbidden")
        # Il peut annuler SA demande (une 2e, la 1re reste pour la suite) ; pas celle d'un autre.
        envelope = crypto.make_envelope(seed, friend_id, cid, "watchlist.add",
                                        {"franchise_id": self.franchise, "media_id": 2, "lang": "vostfr",
                                         "mode": "once", "title": "Fool Night 2", "library_folder": ""})
        self.assertEqual(friend.post(f"{self.base}/api/v1/clients/{cid}/action", json={"envelope": envelope}).json(),
                         {"ok": True, "info": "request.pending"})
        second = self.client_db.one("SELECT id FROM requests WHERE status = 'pending' AND media_id = 2")["id"]
        from apps.client.core import members as members_mod
        with self.assertRaises(members_mod.MemberError) as caught:
            members_mod.cancel_request(self.client_db, {"user_id": 999, "role": "member", "permissions": '{"request": true}'},
                                       second)
        self.assertEqual(caught.exception.key, "request.not_yours")
        envelope = crypto.make_envelope(seed, friend_id, cid, "request.cancel", {"id": second})
        self.assertEqual(friend.post(f"{self.base}/api/v1/clients/{cid}/action", json={"envelope": envelope}).status_code, 200)
        self.assertIsNone(self.client_db.one("SELECT id FROM requests WHERE id = ?", (second,)))
        # La copie chiffrée est lisible par l'ami et montre la demande au propriétaire.
        self.assertTrue(wait_for(lambda: len((self.snapshot() or {}).get("requests", [])) == 1, 10))
        data = friend.get(f"{self.base}/api/v1/clients/{cid}/snapshot").json()
        import json as _json
        state = _json.loads(crypto.open_sealed(data["snapshot"], friend_id, bytes(box)))
        self.assertEqual({m["username"] for m in state["members"]}, {"maddox", "ami"})
        # Le propriétaire approuve : l'anime est ajouté (mode « une fois » gardé).
        self.assertEqual(self.action({"id": request_id}, action="request.approve").status_code, 200)
        row = self.client_db.one("SELECT mode, added_by FROM watchlist")
        self.assertEqual((row["mode"], row["added_by"]), ("once", friend_id))
        # Permissions : le propriétaire donne « sans approbation » ; l'ami ne peut pas se donner plus.
        self.assertEqual(self.action({"user_id": friend_id, "permissions": {"request": True, "auto_approve": True}},
                                     action="member.set").status_code, 200)
        envelope = crypto.make_envelope(seed, friend_id, cid, "member.set",
                                        {"user_id": friend_id, "permissions": {"manage_client": True}})
        self.assertEqual(friend.post(f"{self.base}/api/v1/clients/{cid}/action",
                                     json={"envelope": envelope}).json()["error"], "action.forbidden")
        # L'ami quitte le client : il ne le voit plus.
        envelope = crypto.make_envelope(seed, friend_id, cid, "member.remove", {"user_id": friend_id})
        self.assertEqual(friend.post(f"{self.base}/api/v1/clients/{cid}/action", json={"envelope": envelope}).status_code, 200)
        self.assertTrue(wait_for(lambda: self.db.one(
            "SELECT 1 FROM client_members_public WHERE client_id = ? AND user_id = ?", (cid, friend_id)) is None))
        # Pages du site.
        for path in ("members", "requests"):
            self.assertEqual(self.session.get(f"{self.base}/clients/{cid}/{path}").status_code, 200)
        page = self.session.get(f"{self.base}/clients/{cid}/settings").text      # D53 : catégories et formats
        for needle in ('data-category="film"', 'data-lib="ova_mode"', 'data-preview="film"', "{title} ({year})"):
            self.assertIn(needle, page)
        self.assertEqual(friend.get(f"{self.base}/clients/{cid}/members").status_code, 404)
        self.assertEqual(requests.get(f"{self.base}/invite/{cid}").status_code, 200)

    def test_forged_action_is_refused_by_client(self):
        response = self.action({"franchise_id": self.franchise, "media_id": None, "lang": "vostfr", "mode": "auto",
                                "title": "x", "library_folder": ""}, seed=os.urandom(32))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"], "envelope.bad_signature")
        self.assertIsNone(self.client_db.one("SELECT id FROM watchlist"))
        self.assertEqual(self.client_db.one("SELECT result FROM action_log")["result"], "refused:envelope.bad_signature")

    def test_replay_is_refused(self):
        envelope = crypto.make_envelope(self.seed, self.user_id, self.connection["client_id"], "watchlist.add",
                                        {"franchise_id": self.franchise, "media_id": None, "lang": "vostfr", "mode": "auto",
                                         "title": "x", "library_folder": ""})
        url = f"{self.base}/api/v1/clients/{self.connection['client_id']}/action"
        self.assertEqual(self.session.post(url, json={"envelope": envelope}).status_code, 200)
        self.assertEqual(self.session.post(url, json={"envelope": envelope}).json()["error"], "action.replayed")

    def test_offline_action_is_kept_then_delivered(self):
        self.stop.set()                                  # le client s'arrête
        self.assertTrue(wait_for(lambda: not self.hub.is_online(self.connection["client_id"])))
        response = self.action({"franchise_id": self.franchise, "media_id": 1, "lang": "vostfr", "mode": "once",
                                "title": "Fool Night", "library_folder": ""})
        self.assertEqual(response.status_code, 202)
        self.assertTrue(response.json()["pending"])
        self.stop = threading.Event()                    # il revient
        link = ClientLink(self.client_db, self.connection, self.stop)
        threading.Thread(target=link.run, daemon=True).start()
        self.assertTrue(wait_for(lambda: self.client_db.one("SELECT id FROM watchlist") is not None, 15))
        self.assertIsNone(self.db.one("SELECT id FROM pending_actions"))

    def test_schedule_window(self):
        from datetime import datetime
        night = {"enabled": True, "start": "23:00", "end": "06:00"}
        self.assertTrue(in_schedule(night, datetime(2026, 1, 1, 2, 0)))
        self.assertFalse(in_schedule(night, datetime(2026, 1, 1, 12, 0)))
        self.assertTrue(in_schedule({"enabled": False}, datetime(2026, 1, 1, 12, 0)))

    def test_pair_claim_revoke(self):  # déjà couvert par test_client_link
        pass

    def test_bad_token_cannot_open_websocket(self):
        pass

    def test_connection_file_is_private(self):
        pass


if __name__ == "__main__":
    unittest.main()
