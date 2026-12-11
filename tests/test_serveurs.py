import unittest

from scanner import serveurs


class TestServeurs(unittest.TestCase):
    def test_lire_liste_texte_revendeur(self):
        texte = ("Account: Xtream Code (XC) API = http://a.example || Username = util1 || Password = mdp1 || "
                 "Alternative URL 1 = http://b.example/ || Alternative URL 2 = http://a.example\n"
                 "util2 mdp2 https://c.example:8080\n"
                 "Account: util3 Password: mdp3 Remark: host: https://d.example")
        comptes = serveurs.lire_liste(texte)
        self.assertEqual([c["utilisateur"] for c in comptes], ["util1", "util2", "util3"])
        self.assertEqual(comptes[2]["mot_de_passe"], "mdp3")
        self.assertEqual(comptes[0]["mot_de_passe"], "mdp1")
        self.assertEqual(comptes[0]["urls"], ["http://a.example", "http://b.example"])
        self.assertEqual(comptes[1]["urls"], ["https://c.example:8080"])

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
