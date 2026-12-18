import time
import unittest

from scanner import comparaison
from scanner.fournisseur import Compte
from scanner.garde import Garde

J = 86400
T0 = time.mktime((2026, 12, 1, 3, 0, 0, 0, 0, -1))      # 1er décembre, 3 h du matin (une nuit d'analyse)


def mesure(hauteur=1080, ips=50, vkbps=6000, demarrage=1.5, http=0, erreur=""):
    return {"hauteur": hauteur, "ips": ips, "vkbps": vkbps, "akbps": 128, "vcodec": "h264", "acodec": "aac",
            "demarrage_s": None if erreur else demarrage, "vitesse_moy": 1.0, "gels": 0, "http": http, "erreur": erreur}


GROUPES = [
    {"cle": "tf1", "nom": "TF1", "membres": [{"entree": "a", "stream_id": "1"}, {"entree": "b", "stream_id": "11"},
                                            {"entree": "iptvorg", "stream_id": "x1"}]},
    {"cle": "m6", "nom": "M6", "membres": [{"entree": "a", "stream_id": "2"}, {"entree": "b", "stream_id": "12"}]},
    {"cle": "arte", "nom": "Arte", "membres": [{"entree": "a", "stream_id": "3"}]},
]
COMPTES = {"a": [Compte("a", "a", "http://a", "u", "p", 0)], "b": [Compte("b", "b", "http://b", "v", "q", 0)]}


def tests_types():
    t = []
    for nuit in range(4):
        ts = T0 + nuit * J
        # a : tout marche en 1080p50, sauf Arte en panne une nuit sur deux
        t += [(ts, "a", "1", "a", 1.0, "parfaite", mesure()), (ts + 60, "a", "2", "a", 1.0, "parfaite", mesure()),
              (ts + 120, "a", "3", "a", 0.0 if nuit % 2 else 1.0, "x",
               mesure(erreur="refusée (HTTP 503)", http=503) if nuit % 2 else mesure())]
        # b : 720p, M6 toujours en panne, démarrage lent
        t += [(ts, "b", "11", "b", 1.0, "parfaite", mesure(hauteur=720, ips=25, vkbps=2500, demarrage=6)),
              (ts + 60, "b", "12", "b", 0.0, "aucune image", mesure(erreur="aucune image"))]
        t += [(ts, "iptvorg", "x1", "iptvorg", 1.0, "parfaite", mesure(hauteur=576, ips=25, vkbps=1500))]
    return t


class TestComparaison(unittest.TestCase):
    def comparer(self, **k):
        classement = {"tf1": [{"entree": "a"}], "m6": [{"entree": "a"}], "arte": [{"entree": "a"}]}
        fiches = {"a": {"nom": "Fournisseur A", "prix": 12.0}, "b": {"prix": 8.0, "debut": "2026-12-01"}}
        return comparaison.comparer(GROUPES, tests_types(), [(T0, "b", "11")], classement, COMPTES, {"iptvorg"},
                                    {"a": {"ok": True, "expiration": T0 + 30 * J, "max_connexions": "2"}}, fiches,
                                    T0 - J, T0 + 5 * J, **k)

    def test_indicateurs(self):
        r = self.comparer()
        f = {x["entree"]: x for x in r["fournisseurs"]}
        a, b = f["a"], f["b"]
        self.assertEqual(a["nom"], "Fournisseur A")
        self.assertEqual((a["chaines"], b["chaines"], f["iptvorg"]["chaines"]), (3, 2, 1))
        self.assertEqual(a["exclusives"], 1)                 # Arte
        self.assertEqual(a["jours"], 4)
        self.assertAlmostEqual(a["pct_down"], 2 / 12, places=3)        # Arte 2 nuits sur 4, sur 3 chaînes testées 4 fois
        self.assertAlmostEqual(a["chaines_down_moy"], 0.5)
        self.assertAlmostEqual(b["pct_down"], 0.5)           # M6 toutes les nuits
        self.assertEqual(b["chaines_down_moy"], 1.0)
        self.assertGreater(a["qualite"], b["qualite"])
        self.assertEqual(a["pct_hd"], 1.0)
        self.assertEqual(b["pct_hd"], 0.0)
        self.assertEqual(a["demarrage_s"], 1.5)
        self.assertEqual(b["demarrage_s"], 6)
        self.assertEqual(a["pct_refus"], round(2 / 12, 4))
        self.assertEqual(b["pct_refus"], 0)                  # « aucune image » n'est pas un refus
        self.assertEqual(b["incidents"], 1)
        self.assertEqual(a["premiere_source"], 3)
        self.assertEqual(a["max_connexions"], 2)
        self.assertEqual(a["souvent_down"][0], {"chaine": "Arte", "jours_down": 2, "jours": 4})
        self.assertEqual(a["cout_par_chaine"], round(12 / 2.5, 3))
        self.assertEqual(b["debut"], "2026-12-01")
        self.assertGreater(a["score"], b["score"])
        self.assertEqual([x["entree"] for x in r["fournisseurs"]], ["a", "b", "iptvorg"])   # liste gratuite à la fin
        self.assertEqual(r["meilleurs"]["score"], ["a"])
        self.assertEqual(r["meilleurs"]["pct_down"], ["a"])

    def test_chaines_communes(self):
        r = self.comparer(communes=True)
        self.assertEqual(r["chaines"], 2)                    # TF1 et M6, pas Arte
        a = next(x for x in r["fournisseurs"] if x["entree"] == "a")
        self.assertEqual(a["chaines"], 2)
        self.assertEqual(a["pct_down"], 0)
        self.assertEqual(a["exclusives"], 0)

    def test_sans_listes(self):
        r = self.comparer(avec_listes=False)
        self.assertNotIn("iptvorg", [x["entree"] for x in r["fournisseurs"]])

    def test_fournisseur_sans_tests(self):
        r = comparaison.comparer(GROUPES, [], [], {}, COMPTES, set(), {}, {}, T0, T0 + J)
        a = r["fournisseurs"][0]
        self.assertIsNone(a["score"])
        self.assertEqual(a["serie"], [])
        self.assertEqual(r["meilleurs"], {})

    def test_note_demarrage(self):
        self.assertEqual(comparaison.note_demarrage(1), 100)
        self.assertEqual(comparaison.note_demarrage(6), 50)
        self.assertEqual(comparaison.note_demarrage(15), 0)
        self.assertIsNone(comparaison.note_demarrage(None))


class R:
    garde_par_minute = 2
    garde_erreurs = 3
    garde_pause_min = 15


class TestLimiteurParFournisseur(unittest.TestCase):
    def test_chaque_fournisseur_a_sa_limite(self):
        g = Garde(R())
        debut = time.time()
        self.assertTrue(g.attendre("u1", fournisseur="a"))
        self.assertTrue(g.attendre("u2", fournisseur="b"))     # un autre fournisseur n'attend pas le premier
        self.assertLess(time.time() - debut, 1)
        self.assertEqual(g.public()["par_fournisseur"], {"a": 1, "b": 1})


if __name__ == "__main__":
    unittest.main()
