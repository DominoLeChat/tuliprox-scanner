"""Sources HLS (listes M3U publiques) : playlist, direct simulé, mesure de bout en bout, entrée M3U de Tuliprox."""
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from scanner.fournisseur import ListeM3U, lire_listes, lire_m3u
from scanner.hls import analyser_playlist, est_hls
from scanner.mesure import mesurer, noter

DUREE_SEGMENT = 2
NB_SEGMENTS = 30
FENETRE = 5


class TestPlaylist(unittest.TestCase):
    def test_principale(self):
        pl = analyser_playlist("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360\nbas/index.m3u8\n"
                               "#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080\nhaut/index.m3u8\n",
                               "https://cdn.example/live/master.m3u8")
        meilleure = max(pl["variantes"], key=lambda v: v[0])
        self.assertEqual(meilleure[1], "https://cdn.example/live/haut/index.m3u8")

    def test_segments(self):
        pl = analyser_playlist("#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXT-X-MEDIA-SEQUENCE:120\n#EXTINF:6.0,\na.ts\n"
                               "#EXTINF:6.0,\nb.ts\n#EXT-X-MAP:URI=\"init.mp4\"\n", "http://h/x/p.m3u8")
        self.assertEqual([s[0] for s in pl["segments"]], [120, 121])
        self.assertEqual(pl["segments"][1][1], "http://h/x/b.ts")
        self.assertEqual(pl["cible_s"], 6.0)
        self.assertEqual(pl["init"], "http://h/x/init.mp4")

    def test_detection(self):
        self.assertTrue(est_hls("https://x/live/index.m3u8?token=1"))
        self.assertTrue(est_hls("https://x/live", "application/vnd.apple.mpegurl"))
        self.assertFalse(est_hls("http://x/live/u/p/12.ts", "video/mp2t"))


class TestEntreeM3U(unittest.TestCase):
    def test_lecture_et_recherche(self):
        dossier = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, dossier)
        with open(os.path.join(dossier, "iptvorg.m3u"), "w", encoding="utf-8") as f:
            f.write('#EXTM3U\n#EXTINF:-1 tvg-id="xfr.Arte.fr" tvg-name="Arte (iptv-org)" group-title="iptv-org",'
                    'Arte (iptv-org)\nhttps://cdn.example/arte.m3u8\n'
                    '#EXTINF:-1 tvg-id="xfr.France24.fr",France 24 (iptv-org)\n#EXTVLCOPT:http-user-agent=x\n'
                    'https://cdn.example/f24.m3u8\n')
        with open(os.path.join(dossier, "source.yml"), "w", encoding="utf-8") as f:
            f.write("inputs:\n- name: motherboard\n  type: xtream\n  url: http://p.example\n  username: u\n"
                    "  password: p\n- name: iptvorg\n  type: m3u\n  url: iptvorg.m3u\n")
        listes = lire_listes(os.path.join(dossier, "source.yml"))
        self.assertEqual(list(listes), ["iptvorg"])
        liste = listes["iptvorg"]
        self.assertTrue(liste.m3u)
        self.assertEqual(liste.url_membre({"titre": "Arte (iptv-org)"}), "https://cdn.example/arte.m3u8")
        self.assertEqual(liste.url_membre({"titre": "?", "nom": "france 24 (iptv-org)"}), "https://cdn.example/f24.m3u8")
        self.assertIsNone(liste.url_membre({"titre": "TF1"}))
        with open(os.path.join(dossier, "iptvorg.m3u"), encoding="utf-8") as f:
            self.assertEqual(len(lire_m3u(f.read())), 2)


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg absent")
class TestDirectHLS(unittest.TestCase):
    """Un faux direct HLS (segments de 2 s, fenêtre de 5) mesuré comme une source du fournisseur."""
    TYPE = "mpegts"

    @classmethod
    def setUpClass(cls):
        cls.dossier = tempfile.mkdtemp()
        ext = "ts" if cls.TYPE == "mpegts" else "m4s"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc=size=640x360:rate=25",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", str(DUREE_SEGMENT * NB_SEGMENTS),
                        "-c:v", "libx264", "-preset", "ultrafast", "-g", "50", "-c:a", "aac", "-b:a", "96k",
                        "-f", "hls", "-hls_time", str(DUREE_SEGMENT), "-hls_list_size", "0",
                        "-hls_segment_type", cls.TYPE,
                        "-hls_segment_filename", os.path.join(cls.dossier, f"s%d.{ext}"),
                        os.path.join(cls.dossier, "vod.m3u8")], check=True)
        debut = time.monotonic() - FENETRE * DUREE_SEGMENT
        dossier = cls.dossier

        class G(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def envoyer(self, corps, type_):
                self.send_response(200)
                self.send_header("Content-Type", type_)
                self.send_header("Content-Length", str(len(corps)))
                self.end_headers()
                self.wfile.write(corps)

            def do_GET(self):
                if self.path == "/master.m3u8":
                    self.envoyer(b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100000\nlive.m3u8\n",
                                 "application/vnd.apple.mpegurl")
                elif self.path == "/live.m3u8":
                    dispo = min(NB_SEGMENTS, int((time.monotonic() - debut) / DUREE_SEGMENT))
                    premier = max(0, dispo - FENETRE)
                    lignes = ["#EXTM3U", f"#EXT-X-TARGETDURATION:{DUREE_SEGMENT}", f"#EXT-X-MEDIA-SEQUENCE:{premier}"]
                    if ext == "m4s":
                        lignes.append('#EXT-X-MAP:URI="init.mp4"')
                    for i in range(premier, dispo):
                        lignes += [f"#EXTINF:{DUREE_SEGMENT}.0,", f"s{i}.{ext}"]
                    self.envoyer(("\n".join(lignes) + "\n").encode(), "application/vnd.apple.mpegurl")
                elif self.path.endswith((".ts", ".m4s", "/init.mp4")):
                    with open(os.path.join(dossier, self.path.lstrip("/")), "rb") as f:
                        self.envoyer(f.read(), "video/mp2t")
                else:
                    self.send_error(404)

        cls.serveur = ThreadingHTTPServer(("127.0.0.1", 0), G)
        threading.Thread(target=cls.serveur.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.serveur.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.serveur.shutdown()
        shutil.rmtree(cls.dossier)

    def test_direct_parfait(self):
        # 20 s comme le contrôle rapide : assez de segments pour que la vitesse ne dépende pas d'un seul
        m = mesurer(self.base + "/master.m3u8", observation_s=20, rafale_max_s=10, sans_donnees_s=8)
        self.assertEqual(m.erreur, "")
        self.assertFalse(m.coupure, m)
        self.assertEqual((m.largeur, m.hauteur), (640, 360))
        self.assertEqual(m.acodec, "aac")
        self.assertGreater(m.vitesse_min, 0.9)
        self.assertEqual(noter(m, 0.9)[0], 1.0, m)
        self.assertLess(m.demarrage_s, 3)

    def test_playlist_absente(self):
        m = mesurer(self.base + "/absente.m3u8", observation_s=5)
        self.assertEqual(m.http, 404)
        self.assertEqual(noter(m, 0.9)[0], 0.0)


if __name__ == "__main__":
    unittest.main()


class TestDirectHLSfMP4(TestDirectHLS):
    """Même direct en segments fMP4 (CMAF), comme M6/W9."""
    TYPE = "fmp4"


class TestMoteurM3U(unittest.TestCase):
    """Une source d'entrée M3U est testée à son adresse, sans passer par le limiteur du fournisseur."""

    def test_source_absente_de_la_liste(self):
        from types import SimpleNamespace

        from scanner.base import Base
        from scanner.moteur import Moteur, Travail
        from scanner.reglages import Reglages

        dossier = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, dossier)
        with open(os.path.join(dossier, "vide.m3u"), "w", encoding="utf-8") as f:
            f.write("#EXTM3U\n")
        reglages = Reglages(os.path.join(dossier, "reglages.json"))
        base = Base(os.path.join(dossier, "scanner.db"))
        liste = ListeM3U("iptvorg", os.path.join(dossier, "vide.m3u"))
        moteur = Moteur(SimpleNamespace(cible="france_tv"), reglages, base, None, {}, {"iptvorg": liste})
        moteur.occupe = False
        self.assertEqual(moteur._comptes_pour("iptvorg", "controle"), [liste])
        moteur.garde.attendre = lambda *a, **k: self.fail("le limiteur du fournisseur ne doit pas servir")
        membre = {"entree": "iptvorg", "stream_id": "7", "provider_id": 7, "titre": "Arte (iptv-org)", "nom": ""}
        note = moteur._tester(Travail("chaine", "Test", 1), liste, membre, "complet")
        self.assertEqual(note, 0.0)
        self.assertIn(("iptvorg", "7"), {(e, s) for e, s in base._ex("SELECT entree, stream_id FROM tests")})
