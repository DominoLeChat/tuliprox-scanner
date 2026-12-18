import os
import tempfile
import unittest
from types import SimpleNamespace

from scanner import essais
from scanner.base import Base
from scanner.moteur import Moteur
from scanner.reglages import Reglages

GROUPES = [
    {"cle": "tf1", "nom": "001. TF1", "epg": "TF1.fr",
     "membres": [{"entree": "mb", "stream_id": "1", "titre": "FR: TF1 HD 480p", "nom": "TF1"}]},
    {"cle": "bfm", "nom": "BFM TV", "epg": "", "membres": [{"entree": "mb", "stream_id": "2", "titre": "BFM TV", "nom": ""}]},
    {"cle": "c8", "nom": "C8", "epg": "", "membres": [{"entree": "mb", "stream_id": "3", "titre": "C8", "nom": ""}]},
]
CATALOGUE = [
    {"id": "10", "nom": "UK: TF1", "epg": "", "categorie": "UK"},
    {"id": "11", "nom": "TF1 HD", "epg": "", "categorie": "FR | TNT"},
    {"id": "12", "nom": "|FR| TF1 4K", "epg": "", "categorie": "FR | TNT"},
    {"id": "13", "nom": "La Une", "epg": "TF1.fr", "categorie": "Divers"},
    {"id": "20", "nom": "FR: BFMTV FHD", "epg": "", "categorie": "FR"},
]


class TestNoms(unittest.TestCase):
    def test_cle_nom(self):
        for nom in ("001. TF1", "FR: TF1 ᴴᴰ", "|FR| TF1 FHD", "TF1 (1080p)", "FR - TF1 HD"):
            self.assertEqual(essais.cle_nom(nom), "tf1", nom)
        self.assertEqual(essais.cle_nom("BFM TV"), essais.cle_nom("BFMTV"))
        self.assertEqual(essais.cle_nom("France 2 (720p) [Geo-blocked]"), "france2")
        self.assertNotEqual(essais.cle_nom("France 3"), essais.cle_nom("France 3 +1"))
        self.assertEqual(essais.cle_nom("VIP: Canal+ 4K"), "canalplus")

    def test_correspondances(self):
        res = essais.correspondances(GROUPES, CATALOGUE, par_chaine=3)
        # le guide d'abord, puis le nom : catégorie française, puis la meilleure qualité annoncée
        self.assertEqual([f["id"] for f in res["tf1"]], ["13", "12", "11"])
        self.assertEqual([f["id"] for f in res["bfm"]], ["20"])
        self.assertNotIn("c8", res)
        self.assertEqual(len(essais.correspondances(GROUPES, CATALOGUE, par_chaine=1)["tf1"]), 1)

    def test_identifiants_du_message(self):
        texte = ("Merci ! Lien M3U : http://line.exemple.tv:8080/get.php?username=abc&password=xyz&type=m3u_plus\n"
                 "Serveur de secours : backup.exemple.net:25461")
        self.assertEqual(essais.lire_identifiants(texte),
                         (["http://line.exemple.tv:8080", "http://backup.exemple.net:25461"], "abc", "xyz"))
        self.assertEqual(essais.lire_identifiants("Utilisateur : toto\nMot de passe : p@ss\nhttp://srv.tv")[1:],
                         ("toto", "p@ss"))

    def test_jamais_le_mot_de_passe(self):
        p = essais.public({"id": "x", "nom": "X", "mot_de_passe": "secret", "utilisateur": "u"})
        self.assertNotIn("secret", str(p))
        self.assertTrue(p["mot_de_passe_saisi"])

    def test_topo(self):
        res = {"fournisseurs": [
            {"entree": "mb", "nom": "Actuel", "essai": False, "liste": False, "tests": 50, "score": 90.0, "jours": 10,
             "chaines_down_moy": 2.0, "qualite": 80.0, "chaines": 100},
            {"entree": "essai:nova", "nom": "Nova", "essai": True, "liste": False, "tests": 30, "score": 94.5,
             "jours": 3, "chaines_down_moy": 0.5, "qualite": 85.0, "chaines": 90}]}
        t = essais.topo(res, {"nova"})
        self.assertEqual(t["meilleur"], "essai:nova")
        self.assertIn("Nova", t["titre"])
        self.assertTrue(any("mieux que Actuel (+4,5 points)" in l and "à confirmer" in l for l in t["lignes"]))


class TestEnregistrement(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.moteur = Moteur(SimpleNamespace(cible="france_tv"), Reglages(os.path.join(d, "r.json")),
                             Base(os.path.join(d, "s.db")), None, {}, {})
        self.moteur.preparer_essai = lambda id_: None          # pas de réseau ici
        import threading
        self._thread = threading.Thread
        threading.Thread = lambda target, args, **k: SimpleNamespace(start=lambda: target(*args))
        self.addCleanup(setattr, threading, "Thread", self._thread)

    def test_xtream_depuis_le_message(self):
        id_, err = self.moteur.enregistrer_essai({"nom": "Nova", "type": "xtream", "prix": "12,5",
                                                  "serveurs": "http://a.tv/get.php?username=u&password=p"})
        self.assertEqual(err, [])
        e = self.moteur.essais()[id_]
        self.assertEqual((e["serveurs"], e["utilisateur"], e["mot_de_passe"], e["prix"]), (["http://a.tv"], "u", "p", 12.5))
        self.assertTrue(e["debut"])
        # modifier sans redonner le mot de passe le garde
        _id, err = self.moteur.enregistrer_essai({"id": id_, "nom": "Nova", "type": "xtream", "serveurs": "http://b.tv",
                                                  "utilisateur": "u"})
        self.assertEqual(err, [])
        self.assertEqual(self.moteur.essais()[id_]["mot_de_passe"], "p")
        self.assertEqual(self.moteur.essais()[id_]["serveurs"], ["http://b.tv"])

    def test_erreurs(self):
        _id, err = self.moteur.enregistrer_essai({"nom": "", "type": "xtream", "serveurs": ""})
        self.assertEqual(len(err), 3)
        _id, err = self.moteur.enregistrer_essai({"nom": "Libre", "type": "m3u", "url_m3u": "pas une url"})
        self.assertEqual(len(err), 1)

    def test_m3u_et_suppression(self):
        id_, err = self.moteur.enregistrer_essai({"nom": "iptv-org (tout)", "type": "m3u",
                                                  "url_m3u": essais.IPTVORG_FRANCE})
        self.assertEqual((id_, err), ("iptv-org-tout", []))
        self.assertTrue(self.moteur.supprimer_essai(id_))
        self.assertEqual(self.moteur.essais(), {})


SOURCE = """inputs:
  - name: motherboard   # fournisseur
    type: xtream
    url: http://p.example
    username: u
    password: p
sources:
  - inputs:
      - motherboard
    targets:
      - name: france_tv
"""


class TestDansTuliprox(unittest.TestCase):
    def setUp(self):
        import shutil
        from unittest import mock
        self.dossier = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dossier)
        p = mock.patch("scanner.reglages.DONNEES", self.dossier)
        p.start()
        self.addCleanup(p.stop)
        self.chemin = os.path.join(self.dossier, "source.yml")
        with open(self.chemin, "w", encoding="utf-8") as f:
            f.write(SOURCE)

    def lire(self):
        with open(self.chemin, encoding="utf-8") as f:
            return f.read()

    def test_ajout_puis_retrait(self):
        import yaml
        essai = {"id": "nova", "nom": "Nova", "type": "xtream", "utilisateur": "jean", "mot_de_passe": 'p"#: x'}
        essais.ajouter_a_tuliprox(self.chemin, essai, "http://nova.tv:8080", "france_tv")
        doc = yaml.safe_load(self.lire())
        self.assertEqual(doc["inputs"][-1], {"name": "essai_nova", "type": "xtream", "url": "http://nova.tv:8080",
                                             "username": "jean", "password": 'p"#: x'})
        self.assertEqual(doc["sources"][0]["inputs"], ["motherboard", "essai_nova"])
        noms, marquees = essais.entrees_du_source(self.chemin)
        self.assertIn("essai_nova", noms)
        self.assertEqual(marquees, {"essai_nova"})
        essais.retirer_de_tuliprox(self.chemin, "essai_nova")
        self.assertEqual(self.lire(), SOURCE)

    def test_ne_retire_que_ses_entrees(self):
        self.assertFalse(essais.retirer_de_tuliprox(self.chemin, "motherboard"))
        self.assertEqual(self.lire(), SOURCE)


class TestFluxParFournisseur(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.base = Base(os.path.join(d, "s.db"))
        groupes = [dict(g, theme="", logo="") for g in GROUPES]
        groupes[0] = dict(groupes[0], membres=groupes[0]["membres"] + [
            {"entree": "essai_nova", "stream_id": "11", "titre": "TF1 HD", "nom": "TF1"}])
        self.moteur = Moteur(SimpleNamespace(cible="france_tv"), Reglages(os.path.join(d, "r.json")), self.base, None,
                             {"mb": [object()], "essai_nova": [object()]}, {})
        self.moteur.groupes = groupes
        self.base.ecrire("essais", {"nova": {"id": "nova", "nom": "Nova", "type": "xtream"},
                                    "libre": {"id": "libre", "nom": "Libre", "type": "m3u", "tuliprox": False}})
        self.base.ecrire("essais_correspondances", {
            "nova": {"membres": {"tf1": [{"entree": "essai_nova", "stream_id": "11", "titre": "TF1 HD"}],
                                 "bfm": [{"entree": "essai_nova", "stream_id": "20", "titre": "FR: BFMTV FHD"}]}},
            "libre": {"membres": {"c8": [{"entree": "essai_libre", "stream_id": "c8", "titre": "C8"}]}}})

    def test_flux_et_place(self):
        # le flux de Nova est meilleur que celui de mb : 1er de TF1, donc lu par Stremio
        self.base.ajouter_test("mb", "1", "mb", "complet", 0.2, 1, "gels", {"vcodec": "h264", "hauteur": 480})
        self.base.ajouter_test("essai_nova", "11", "nova", "complet", 1.0, 1, "ok", {"vcodec": "h264", "hauteur": 1080})
        lignes = {l["cle"]: l for l in self.moteur.flux_fournisseur("essai_nova")}
        self.assertEqual([s["stream_id"] for s in lignes["tf1"]["sources"]], ["11"])
        self.assertEqual((lignes["tf1"]["rang_global"], lignes["tf1"]["total"]), (1, 2))
        # son BFM retrouvé n'est pas (encore) dans les groupes de Tuliprox : montré et testé, sans place
        self.assertEqual([s["stream_id"] for s in lignes["bfm"]["sources"]], ["20"])
        self.assertIsNone(lignes["bfm"]["rang_global"])
        self.assertTrue(self.moteur._dans_tuliprox("essai_nova"))
        self.assertFalse(self.moteur._dans_tuliprox("essai_libre"))
        mb = {l["cle"]: l for l in self.moteur.flux_fournisseur("mb")}
        self.assertEqual(mb["tf1"]["rang_global"], 2)
        # un essai hors Tuliprox : ses flux retrouvés, sans place
        libre = {l["cle"]: l for l in self.moteur.flux_fournisseur("essai_libre")}
        self.assertEqual(libre["c8"]["sources"][0]["stream_id"], "c8")
        self.assertIsNone(libre["c8"]["rang_global"])

    def test_selecteurs_pour_tuliprox(self):
        # Nova est dans Tuliprox : son BFM retrouvé rejoint le groupe ; l'essai décoché (libre) n'y va pas
        g = {"cle": "bfm", "membres": GROUPES[1]["membres"]}
        self.assertEqual(self.moteur._flux_essais_a_ajouter(g), [{"input": "essai_nova", "name": "FR: BFMTV FHD"}])
        self.assertEqual(self.moteur._flux_essais_a_ajouter(self.moteur.groupes[0]), [])   # déjà membre
        self.assertEqual(self.moteur._flux_essais_a_ajouter({"cle": "c8", "membres": []}), [])


if __name__ == "__main__":
    unittest.main()
