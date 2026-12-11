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


if __name__ == "__main__":
    unittest.main()
