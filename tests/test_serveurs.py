import unittest

from scanner import serveurs


class TestServeurs(unittest.TestCase):
    def test_lire_urls_texte_revendeur(self):
        texte = ("Account: Xtream Code (XC) API = http://a.example || Username = util1 || Password = mdp1 || "
                 "Alternative URL 1 = http://B.example/ || Alternative URL 2 = http://a.example\n"
                 "c.example:8080\n"
                 "Remark: host: https://d.example/live — these URLs work.")
        self.assertEqual(serveurs.lire_urls(texte),
                         ["http://a.example", "http://b.example", "http://c.example:8080", "https://d.example"])

    def test_remplacer_url_bloc_et_flux(self):
        texte = ("inputs:\n  - name: e\n    url: http://ancienne\n    username: util1\n    password: x\n"
                 "    aliases:\n      - {name: b, url: http://alias, username: util2, password: y}\n")
        t1, ancienne = serveurs.remplacer_url(texte, "util1", "http://nouvelle")
        self.assertEqual(ancienne, "http://ancienne")
        self.assertIn("    url: http://nouvelle\n", t1)
        self.assertIn("url: http://alias", t1)
        t2, _ = serveurs.remplacer_url(t1, "util2", "http://autre")
        self.assertIn("{name: b, url: http://autre, username: util2", t2)
        self.assertIn("    url: http://nouvelle\n", t2)


    def test_provider_cree_puis_remplace(self):
        import os, tempfile, yaml
        from scanner import fournisseur
        texte = ("# config\ninputs:\n  - name: e\n    type: xtream\n    url: http://ancienne\n    username: util1\n"
                 "    password: x\n    aliases:\n      - {name: b, url: http://alias, username: util2, password: y}\n"
                 "      - name: c\n        username: util3\n        password: z\nsources:\n  - inputs: [e]\n")
        with tempfile.TemporaryDirectory() as d:
            os.environ["DONNEES"] = d
            serveurs.DONNEES = d
            chemin = os.path.join(d, "source.yml")
            open(chemin, "w").write(texte)
            serveurs.modifier_source_yml(chemin, {"util1": ("e", ["http://a", "http://b"])})
            doc = yaml.safe_load(open(chemin))
            self.assertEqual(doc["provider"], [{"name": "scanner_e", "urls": ["http://a", "http://b"],
                                                "provider_url_selection_policy": "restart_from_first"}])
            self.assertEqual(doc["inputs"][0]["url"], "provider://scanner_e")
            self.assertEqual(doc["inputs"][0]["aliases"][1]["url"], "http://ancienne")   # l'alias garde son serveur
            self.assertEqual(doc["sources"], [{"inputs": ["e"]}])
            # 2e passage : la liste est remplacée, un 2e provider s'ajoute
            serveurs.modifier_source_yml(chemin, {"util1": ("e", ["http://b", "http://a", "http://c"]),
                                                  "util2": ("b", ["http://x", "http://y"])})
            doc = yaml.safe_load(open(chemin))
            self.assertEqual([p["name"] for p in doc["provider"]], ["scanner_e", "scanner_b"])
            self.assertEqual(doc["provider"][0]["urls"], ["http://b", "http://a", "http://c"])
            self.assertEqual(doc["inputs"][0]["aliases"][0]["url"], "provider://scanner_b")
            comptes = fournisseur.lire_comptes(chemin)["e"]
            self.assertEqual(comptes[0].url, "http://b")
            self.assertEqual(comptes[0].serveurs, ("http://b", "http://a", "http://c"))
            self.assertEqual(comptes[1].url, "http://x")
            self.assertEqual(len(os.listdir(os.path.join(d, "sauvegardes"))) >= 1, True)


if __name__ == "__main__":
    unittest.main()
