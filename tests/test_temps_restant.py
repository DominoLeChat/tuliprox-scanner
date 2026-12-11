import unittest
from unittest import mock

from scanner.moteur import Travail


class TestTempsRestant(unittest.TestCase):
    def test_attente_ne_gonfle_pas_le_temps_restant(self):
        t0 = 1000.0
        with mock.patch("scanner.moteur.time.time", return_value=t0):
            t = Travail("complet", "x", 100, estime_s=30)
        with mock.patch("scanner.moteur.time.time") as horloge:
            horloge.return_value = t0 + 300           # 10 sources en 300 s actives
            t.fait = 10
            avant = t.reste_s()
            self.assertAlmostEqual(avant, 90 * 30, delta=1)
            t.attente_debut()                         # quelqu'un regarde pendant 2 h
            horloge.return_value = t0 + 300 + 7200
            self.assertTrue(t.en_pause())
            self.assertAlmostEqual(t.reste_s(), avant, delta=1)
            t.attente_fin()
            horloge.return_value = t0 + 300 + 7200 + 30
            t.fait = 11
            self.assertAlmostEqual(t.reste_s(), 89 * 330 / 11, delta=1)

    def test_un_ouvrier_sur_deux_en_attente(self):
        t0 = 1000.0
        with mock.patch("scanner.moteur.time.time", return_value=t0):
            t = Travail("complet", "x", 10)
            t.ouvriers = 2
            t.attente_debut()
        with mock.patch("scanner.moteur.time.time", return_value=t0 + 100):
            self.assertFalse(t.en_pause())            # l'autre compte continue : l'horloge tourne
            self.assertAlmostEqual(t.actif_s(), 100, delta=0.1)
            t.ouvrier_fini()                          # l'autre a fini : il ne reste qu'un ouvrier, en attente
            self.assertTrue(t.en_pause())

    def test_estimation_avant_mesure(self):
        t = Travail("complet", "x", 10, estime_s=40)
        self.assertEqual(t.reste_s(), 400)
        t.fait = 10
        self.assertEqual(t.reste_s(), 0)


if __name__ == "__main__":
    unittest.main()
