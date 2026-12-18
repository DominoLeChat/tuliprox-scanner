"""Faux fournisseur IPTV pour les essais : sert des fichiers TS au rythme voulu, avec des pannes simulées.

    python tests/faux_fournisseur.py DOSSIER_MEDIAS PORT

Le comportement dépend du dernier chiffre du numéro de flux (/live/<u>/<p>/<id>.ts) :
  1 H.264 720p, temps réel        2 HEVC 1080p 50 i/s, temps réel     3 H.264 720p, son 16 kb/s
  4 H.264 720p, 0,75x             5 H.264 720p, coupe après 15 s      6 404
  7 H.264 720p, gel de 12 s à 20 s 8 HEVC 1080p, 0,8x                  9 H.264 720p, rien pendant 20 s
"""
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MEDIAS = sys.argv[1]
PORT = int(sys.argv[2])
FACTEUR = float(sys.argv[3]) if len(sys.argv) > 3 else 1.0   # < 1 : serveur plus lent pour toutes les sources
RAFALE_S = 6          # secondes de vidéo envoyées d'un coup au démarrage, comme les vrais fournisseurs
DUREE_FICHIER_S = 90.0

COMPORTEMENTS = {
    1: ("h264_720.ts", 1.0, None), 2: ("hevc_1080.ts", 1.0, None), 3: ("h264_720_son16.ts", 1.0, None),
    4: ("h264_720.ts", 0.75, None), 5: ("h264_720.ts", 1.0, "coupe"), 7: ("h264_720.ts", 1.0, "gel"),
    8: ("hevc_1080.ts", 0.8, None), 9: ("h264_720.ts", 1.0, "muet"),
}
CATEGORIES = [{"category_id": "1", "category_name": "FR | TNT"}, {"category_id": "2", "category_name": "UK | General"}]
CATALOGUE = [  # get_live_streams : le dernier chiffre du numéro donne le comportement (voir plus haut)
    {"stream_id": 1001, "name": "FR: TF1 HD", "epg_channel_id": "", "category_id": "1"},
    {"stream_id": 1012, "name": "FR: TF1 FHD", "epg_channel_id": "TF1.fr", "category_id": "1"},
    {"stream_id": 2001, "name": "|FR| GULLI", "epg_channel_id": "", "category_id": "1"},
    {"stream_id": 3004, "name": "M6 HD", "epg_channel_id": "", "category_id": "1"},
    {"stream_id": 4005, "name": "ARTE", "epg_channel_id": "Arte.fr", "category_id": "1"},
    {"stream_id": 5001, "name": "UK: BBC One HD", "epg_channel_id": "BBCOne.uk", "category_id": "2"},
]
CONNEXIONS = {}
VERROU = threading.Lock()


class G(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/player_api.php") and "action=get_live_" in self.path:
            import json
            corps = json.dumps(CATEGORIES if "categories" in self.path else CATALOGUE).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(corps)))
            self.end_headers()
            self.wfile.write(corps)
            return
        if self.path.startswith("/player_api.php"):
            corps = b'{"user_info": {"auth": 1, "status": "Active", "exp_date": "1830000000", "max_connections": "1", "active_cons": "0"}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(corps)))
            self.end_headers()
            self.wfile.write(corps)
            return
        parties = self.path.strip("/").split("/")
        if len(parties) != 4 or parties[0] != "live":
            self.send_error(404)
            return
        compte = parties[1]
        sid = int(parties[3].split(".")[0])
        comp = COMPORTEMENTS.get(sid % 10)
        if comp is None:
            self.send_error(404)
            return
        with VERROU:
            CONNEXIONS[compte] = CONNEXIONS.get(compte, 0) + 1
            if CONNEXIONS[compte] > 1:
                print(f"!! {compte} : {CONNEXIONS[compte]} connexions simultanées", flush=True)
        try:
            fichier, vitesse, panne = comp
            self._servir(sid, fichier, vitesse * FACTEUR, panne)
        finally:
            with VERROU:
                CONNEXIONS[compte] -= 1

    def _servir(self, sid, fichier, vitesse, panne):
        chemin = os.path.join(MEDIAS, fichier)
        taille = os.path.getsize(chemin)
        octets_par_s = taille / DUREE_FICHIER_S
        self.send_response(200)
        self.send_header("Content-Type", "video/mp2t")
        self.end_headers()
        if panne == "muet":
            time.sleep(20)
            return
        debut = time.monotonic()
        envoye = 0
        gel_fait = False
        with open(chemin, "rb") as f:
            while True:
                ecoule = time.monotonic() - debut
                if panne == "coupe" and ecoule > 15:
                    return
                if panne == "gel" and not gel_fait and ecoule > 20:
                    gel_fait = True
                    time.sleep(12)
                    debut += 12
                    ecoule = time.monotonic() - debut
                permis = int((RAFALE_S + ecoule * vitesse) * octets_par_s)
                if envoye >= permis:
                    time.sleep(0.05)
                    continue
                bloc = f.read(min(65536, permis - envoye))
                if not bloc:
                    return
                try:
                    self.wfile.write(bloc)
                except (BrokenPipeError, ConnectionResetError):
                    return
                envoye += len(bloc)


if __name__ == "__main__":
    s = ThreadingHTTPServer(("127.0.0.1", PORT), G)
    s.daemon_threads = True
    print(f"faux fournisseur sur {PORT}", flush=True)
    s.serve_forever()
