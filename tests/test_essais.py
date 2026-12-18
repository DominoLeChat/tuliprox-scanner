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


if __name__ == "__main__":
    unittest.main()
