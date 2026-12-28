"""Historique des visionnages : maximum, dépassements, alerte."""
import logging
import os
import tempfile
import types
import unittest

from scanner.base import Base
from scanner.visionnage import Visionnage

T0 = 1_800_000_000


class TestVisionnage(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        dossier = tempfile.TemporaryDirectory()
        self.addCleanup(dossier.cleanup)
        self.base = Base(os.path.join(dossier.name, "b.db"))
        self.addCleanup(self.base._cx.close)
        self.alertes = []
        self.v = self.nouveau()

    def nouveau(self):
        notif = types.SimpleNamespace(envoyer=lambda evenement, texte: self.alertes.append((evenement, texte)))
        return Visionnage(types.SimpleNamespace(visionnage_max=2), self.base, notif)

    def releves(self, *valeurs, debut=0, pas=10):
        for i, (s, c) in enumerate(valeurs):
            self.v.relever(s, c, T0 + debut + i * pas)
        return self.v.public(maintenant=T0 + debut + len(valeurs) * pas)

    def test_personne_n_ecrit_rien(self):
        p = self.releves((0, 0), (0, 0))
        self.assertEqual((p["max_spectateurs"], p["par_jour"], self.base.visionnages(0)), (0, [], []))

    def test_deux_utilisateurs_respectent_la_limite(self):
        p = self.releves((1, 1), (2, 2), (2, 2), (1, 1), (0, 0))
        self.assertEqual((p["max_spectateurs"], p["nb_depassements"], p["nb_brefs"]), (2, 0, 0))
        self.assertEqual(p["temps_visionnage_s"], 40)
        self.assertEqual(self.alertes, [])

    def test_depassement_confirme_une_seule_alerte(self):
        p = self.releves((2, 2), (3, 2), (3, 2), (4, 2), (4, 2), (2, 2))
        self.assertEqual((p["max_spectateurs"], p["nb_depassements"]), (4, 1))
        self.assertEqual(p["depassements"][0]["duree"], 40)
        self.assertEqual([a[0] for a in self.alertes], ["visionnage"])

    def test_zapping_bref_sans_alerte(self):
        p = self.releves((2, 2), (2, 3), (2, 2))
        self.assertEqual((p["max_connexions"], p["nb_depassements"], p["nb_brefs"]), (3, 0, 1))
        self.assertEqual(self.alertes, [])

    def test_trou_dans_les_releves_pas_compte(self):
        self.releves((3, 2))
        p = self.releves((3, 2), debut=3600)
        self.assertEqual(p["temps_visionnage_s"], 0)
        self.assertEqual(self.alertes, [])

    def test_periode_en_cours_visible_et_gardee_au_redemarrage(self):
        self.assertEqual(self.releves(*[(1, 1)] * 5)["temps_visionnage_s"], 40)
        self.releves(*[(1, 1)] * 5, debut=50)
        self.v = self.nouveau()
        self.assertGreaterEqual(self.v.public(maintenant=T0 + 100)["temps_visionnage_s"], 60)


if __name__ == "__main__":
    unittest.main()
