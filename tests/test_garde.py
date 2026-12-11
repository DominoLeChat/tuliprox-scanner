import threading
import time
import unittest

from scanner.garde import Garde, suspecte


class R:
    garde_par_minute = 600
    garde_erreurs = 3
    garde_pause_min = 15


class TestGarde(unittest.TestCase):
    def test_suspecte(self):
        self.assertTrue(suspecte(403, "x"))
        self.assertTrue(suspecte(502, "x"))
        self.assertFalse(suspecte(404, "refusée (HTTP 404)"))
        self.assertTrue(suspecte(0, "connexion impossible : timed out"))
        self.assertFalse(suspecte(0, "aucune image reçue"))

    def test_pause_apres_refus_et_remise_a_zero(self):
        g = Garde(R())
        g.signaler("a", 500)
        g.signaler("a", 404)            # le serveur répond normalement (chaîne absente) : compteur remis à zéro
        g.signaler("a", 500)
        g.signaler("a", 503)
        self.assertEqual(g.public()["pauses"], [])
        g.signaler("a", 0, "connexion impossible : timed out")
        p = g.public()["pauses"]
        self.assertEqual(len(p), 1)
        self.assertAlmostEqual(p[0]["jusqua"] - time.time(), 15 * 60, delta=5)
        g.signaler("a", 429)            # récidive : pause doublée
        self.assertAlmostEqual(g.public()["pauses"][0]["jusqua"] - time.time(), 30 * 60, delta=5)
        self.assertEqual(g.lever(), ["a"])
        self.assertTrue(g.attendre("a"))

    def test_limiteur(self):
        r = R(); r.garde_par_minute = 120          # une connexion toutes les 0,5 s
        g = Garde(r)
        t0 = time.time()
        for _ in range(3):
            g.attendre("a")
        self.assertGreaterEqual(time.time() - t0, 0.9)

    def test_arret_pendant_pause(self):
        g = Garde(R())
        g.signaler("a", 429)
        class T:
            stop = threading.Event(); attente = None
        t = T(); t.stop.set()
        self.assertFalse(g.attendre("a", t))


if __name__ == "__main__":
    unittest.main()
