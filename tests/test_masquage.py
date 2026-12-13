import os
import tempfile
import unittest

import yaml

from scanner import masquage

API_PROXY = """server:
- name: default
  protocol: http
  host: "192.168.0.16"
  port: "8901"
  timezone: Europe/Paris
  message: Welcome
user:
- target: france_tv
  credentials:
  - username: clement
    password: "a<3"
    max_connections: 0
  - username: parents
    password: p2
    filter: Group ~ "TNT"
- target: reste_tv
  credentials:
  - username: autre
    password: p3
"""


class TestMasquage(unittest.TestCase):
    def setUp(self):
        self.dossier = tempfile.mkdtemp()
        os.environ["DONNEES"] = self.dossier
        masquage.DONNEES = self.dossier
        self.chemin = os.path.join(self.dossier, "api-proxy.yml")
        with open(self.chemin, "w") as f:
            f.write(API_PROXY)

    def lire(self):
        with open(self.chemin) as f:
            return yaml.safe_load(f)

    def test_masque_puis_remet(self):
        n, copie = masquage.appliquer(self.chemin, "france_tv", ["008. LCP", '049. "Kids"'])
        self.assertEqual(n, 2)
        self.assertTrue(os.path.exists(copie))
        doc = self.lire()
        cl, pa = doc["user"][0]["credentials"]
        self.assertIn('"008. LCP"', cl["filter"])
        self.assertIn('"049. \\"Kids\\""', cl["filter"])
        self.assertTrue(pa["filter"].startswith('(Group ~ "TNT") AND (NOT ('))
        self.assertNotIn("filter", doc["user"][1]["credentials"][0])       # autre cible : intacte
        self.assertEqual(sorted(masquage.lire_masquees(self.chemin, "france_tv")), ['008. LCP', '049. "Kids"'])
        self.assertEqual(cl["password"], "a<3")
        # Tuliprox réécrit le fichier à sa façon : on doit toujours s'y retrouver
        masquage.appliquer(self.chemin, "france_tv", ["008. LCP"])
        self.assertEqual(masquage.lire_masquees(self.chemin, "france_tv"), ["008. LCP"])
        n, _ = masquage.appliquer(self.chemin, "france_tv", [])
        doc = self.lire()
        cl, pa = doc["user"][0]["credentials"]
        self.assertNotIn("filter", cl)
        self.assertEqual(pa["filter"], 'Group ~ "TNT"')
        self.assertEqual(doc["server"], yaml.safe_load(API_PROXY)["server"])

    def test_filtre_touche_a_la_main(self):
        self.assertIsNone(masquage.partie_utilisateur(masquage.fragment(["A"])))
        self.assertEqual(masquage.partie_utilisateur(masquage.combiner('Group ~ "X"', ["A"])), 'Group ~ "X"')
        with self.assertRaises(ValueError):
            masquage.partie_utilisateur("Type = live OR " + masquage.fragment(["A"]))

    def test_cible_inconnue(self):
        with self.assertRaises(ValueError):
            masquage.appliquer(self.chemin, "inconnue", ["A"])


if __name__ == "__main__":
    unittest.main()
