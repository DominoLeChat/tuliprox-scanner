"""Tests unitaires de l'analyse des mesures et du classement.  python -m unittest discover tests"""
import time
import unittest

from scanner import classement
from scanner.mesure import Mesure, analyser, noter


def courbe(vitesse, duree=60, rafale=8.0, pas=0.5, pause=None):
    """Points (instant, vidéo reçue) : `rafale` s d'avance à t=1, puis `vitesse` x le temps réel."""
    pts, t, m = [], 1.0, rafale
    while t <= duree:
        if pause and pause[0] <= t < pause[0] + pause[1]:
            pass
        else:
            m += vitesse * pas if t > 1.0 else 0
        pts.append((t, m))
        t += pas
    return pts


class TestAnalyse(unittest.TestCase):
    def test_temps_reel(self):
        r = analyser(courbe(1.0), 60)
        self.assertAlmostEqual(r["vitesse_min"], 1.0, delta=0.05)
        self.assertEqual(r["gels"], 0)

    def test_lente(self):
        r = analyser(courbe(0.75), 60)
        self.assertLess(r["vitesse_min"], 0.8)
        self.assertGreaterEqual(r["gels"], 1)

    def test_pause(self):
        r = analyser(courbe(1.0, pause=(30, 15)), 60)
        self.assertGreaterEqual(r["gels"], 1)
        self.assertGreater(r["gel_total_s"], 5)
        self.assertLess(r["vitesse_min"], 0.5)

    def test_segments(self):
        """Fournisseur qui livre des segments de 4,2 s d'un coup : ni lent, ni gel."""
        pts, t, m, prochain = [], 1.0, 8.0, 1.0
        while t <= 60:
            if t >= prochain + 4.2:
                prochain += 4.2
                m += 4.2
            pts.append((t, m))
            t += 0.5
        r = analyser(pts, 60)
        self.assertGreaterEqual(r["vitesse_min"], 0.9)
        self.assertEqual(r["gels"], 0)

    def test_rafale_detectee(self):
        pts = [(1.0, 0.0)] + [(1.0 + 0.5 * i, 5.0 * i) for i in range(1, 7)] + \
              [(4.0 + 0.5 * i, 30.0 + 0.5 * i) for i in range(1, 100)]
        r = analyser(pts, 50)
        self.assertLessEqual(r["fin_rafale_s"], 5.0)

    def test_notes(self):
        self.assertEqual(noter(Mesure(erreur="refusée"), 0.9)[0], 0.0)
        self.assertEqual(noter(Mesure(demarrage_s=1, coupure="plus de données", duree_s=20), 0.9)[0], 0.0)
        self.assertEqual(noter(Mesure(demarrage_s=1, vitesse_min=0.36), 0.9)[0], 0.0)
        self.assertGreater(noter(Mesure(demarrage_s=1, vitesse_min=0.89), 0.9)[0], 0.55)
        self.assertLess(noter(Mesure(demarrage_s=1, vitesse_min=0.82), 0.9)[0], 0.5)
        self.assertEqual(noter(Mesure(demarrage_s=1, vitesse_min=1.0), 0.9)[0], 1.0)
        self.assertIsNone(noter(Mesure(interrompue=True), 0.9)[0])


class Reg:
    seuil_fiabilite = 90
    memoire_jours = 3.0
    audio_min_kbps = 40
    meme_codec_en_secours = True


class TestClassement(unittest.TestCase):
    def test_ordre(self):
        maintenant = time.time()
        membres = [{"entree": "p", "stream_id": str(i), "titre": f"s{i}"} for i in range(1, 6)]
        hevc = {"vcodec": "hevc", "hauteur": 1080, "ips": 50, "vkbps": 8000, "acodec": "aac", "akbps": 64}
        h264 = {"vcodec": "h264", "hauteur": 720, "ips": 25, "vkbps": 3000, "acodec": "aac", "akbps": 64}
        son16 = dict(hevc, akbps=16)
        h264_1080 = dict(h264, hauteur=1080, ips=50, vkbps=6000)
        obs = {("p", "1"): [(maintenant - 3600, 1.0, 1.0)] * 3,      # h264 720 fiable
               ("p", "2"): [(maintenant - 3600, 1.0, 1.0)] * 3,      # hevc 1080 fiable
               ("p", "3"): [(maintenant - 3600, 1.0, 1.0)] * 3,      # son dégradé
               ("p", "4"): [(maintenant - 3600, 0.0, 1.0)] * 2,      # en panne
               ("p", "5"): [(maintenant - 3600, 1.0, 1.0)] * 3}      # h264 1080 fiable
        infos = {("p", "1"): h264, ("p", "2"): hevc, ("p", "3"): son16, ("p", "4"): hevc, ("p", "5"): h264_1080}
        ordre = classement.classer_groupe(membres, obs, infos, {}, {}, Reg(), maintenant)
        ids = [s["stream_id"] for s in ordre]
        # fiables par qualité (pas d'autre HEVC fiable), puis son dégradé mais qui marche, puis en panne
        self.assertEqual(ids, ["2", "5", "1", "3", "4"])

    def test_meme_codec(self):
        maintenant = time.time()
        membres = [{"entree": "p", "stream_id": str(i), "titre": f"s{i}"} for i in range(1, 4)]
        a = {"vcodec": "hevc", "hauteur": 1080, "ips": 50, "vkbps": 15000, "acodec": "aac", "akbps": 64}
        b = {"vcodec": "h264", "hauteur": 1080, "ips": 50, "vkbps": 6000, "acodec": "aac", "akbps": 64}
        c = {"vcodec": "hevc", "hauteur": 720, "ips": 25, "vkbps": 2000, "acodec": "aac", "akbps": 64}
        obs = {(m["entree"], m["stream_id"]): [(maintenant, 1.0, 1.0)] * 3 for m in membres}
        infos = {("p", "1"): a, ("p", "2"): b, ("p", "3"): c}
        ordre = classement.classer_groupe(membres, obs, infos, {}, {}, Reg(), maintenant)
        self.assertEqual([s["stream_id"] for s in ordre], ["1", "3", "2"])

    def test_fiabilite_a_priori(self):
        self.assertAlmostEqual(classement.fiabilite([], 3)[0], 0.5)
        t = time.time()
        self.assertGreater(classement.fiabilite([(t, 1.0, 1.0)], 3)[0], 0.9)
        self.assertLess(classement.fiabilite([(t, 0.0, 1.0)], 3)[0], 0.1)


class TestSegmentsEnRetard(unittest.TestCase):
    """Direct livré par segments de 2 s, dont certains arrivent 1,2 s en retard : la source n'est pas lente."""

    def points(self, media_par_segment, retard=1.2, n=40, coupure_apres=None):
        pts, m = [], 0.0
        for k in range(n if coupure_apres is None else coupure_apres):
            m += media_par_segment
            pts.append((k * 2 + (retard if k % 7 == 3 else 0) + (k % 3) * 0.1, m))
        return pts

    def test_retard_tolere(self):
        r = analyser(self.points(2.0), 80, rafale_max_s=3)
        self.assertGreater(r["vitesse_min"], 0.95)

    def test_vraiment_lente(self):
        r = analyser(self.points(1.6, retard=0), 80, rafale_max_s=3)
        self.assertLess(r["vitesse_min"], 0.85)

    def test_plus_rien_a_la_fin(self):
        r = analyser(self.points(2.0, coupure_apres=25), 80, rafale_max_s=3)
        self.assertLess(r["vitesse_min"], 0.5)


class TestPaquetsIrreguliers(unittest.TestCase):
    """Vidéo reçue par paquets de 2 s arrivant avec jusqu'à 0,9 s de retard, mesure courte : la vitesse moyenne
    suit la pente et non deux instants pris au hasard."""

    def test_flux_parfait(self):
        import random
        for graine in range(200):
            r = random.Random(graine)
            pts, m = [(0.05, 0.0), (2.0, 6.0)], 6.0
            for k in range(1, 12):
                m += 2
                pts.append((2.0 + 2 * k + r.uniform(-0.1, 0.9), m))
            fin = r.uniform(22.5, 25.5)
            res = analyser([p for p in pts if p[0] <= fin], fin, rafale_max_s=10)
            self.assertGreater(res["vitesse_min"], 0.9, (graine, res))


if __name__ == "__main__":
    unittest.main()
