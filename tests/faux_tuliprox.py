"""Fausse API d'administration de Tuliprox pour les essais.

    python tests/faux_tuliprox.py PORT DOSSIER_SORTIE

POST /test/spectateurs {"n": 1} simule un visionnage ; POST /test/panne {"input":..,"stream_id":..} une panne réelle.
Chaque ordre reçu est écrit dans DOSSIER_SORTIE/ordre-N.json.
"""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PORT = int(sys.argv[1])
SORTIE = sys.argv[2]
os.makedirs(SORTIE, exist_ok=True)


def m(sid, titre):
    return {"member_vid": sid + 1000, "member_ref": {"input": "motherboard", "stream_id": str(sid)}, "title": titre,
            "input_name": "motherboard", "provider_id": sid, "has_archive": False}


GROUPES = [
    {"group_vid": 1, "key": "tf1", "origin": "Auto", "policy": "priority", "name": "001. TF1", "logo": None,
     "epg_channel_id": "TF1.fr", "playlist_group": "TNT",
     "members": [m(106, "VIP: TF1 ᴴᴰ 2160p"), m(101, "FR: TF1 HD 480p"), m(102, "FR: TF1 4K 1080p"),
                 m(104, "FR: TF1 HEVC 1440p")], "unresolved": []},
    {"group_vid": 2, "key": "gulli", "origin": "Auto", "policy": "priority", "name": "012. Gulli", "logo": None,
     "epg_channel_id": "Gulli.fr", "playlist_group": "TNT",
     "members": [m(205, "VIP: GULLI ᴴᴰ 2160p"), m(203, "FR: GULLI HEVC 1440p"), m(211, "FR: GULLI HD 480p")],
     "unresolved": []},
    {"group_vid": 3, "key": "m6", "origin": "Auto", "policy": "priority", "name": "006. M6", "logo": None,
     "epg_channel_id": "M6.fr", "playlist_group": "TNT",
     "members": [m(307, "VIP: M6 ᴴᴰ 2160p"), m(308, "FR: M6 4K 1080p"), m(311, "FR: M6 HD 480p"),
                 m(312, "FR: M6 HEVC 1440p")], "unresolved": []},
    {"group_vid": 4, "key": "arte", "origin": "Auto", "policy": "priority", "name": "007. Arte", "logo": None,
     "epg_channel_id": "Arte.fr", "playlist_group": "TNT",
     "members": [m(409, "VIP: ARTE ᴴᴰ 2160p"), m(401, "FR: ARTE HD 480p")], "unresolved": []},
]
ETAT = {
    "spectateurs": 0,
    "etag": "e1",
    "corrections": {"target": "france_tv",
                    "auto_overrides": [{"auto_key": "tf1", "policy": "priority",
                                        "order": [{"name_regex": " 1080p$"}, {"name_regex": " 2160p$"}]},
                                       {"auto_key": "ancienne-chaine", "policy": "auto"}],
                    "excluded": [{"input": "motherboard", "stream_id": "999"}]},
    "pannes": {},
    "n": 0,
}
VERROU = threading.Lock()


class G(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, d, code=200):
        b = json.dumps(d).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _corps(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def _auth(self):
        if self.headers.get("Authorization") != "Bearer jeton-ok":
            self._json({"error": "unauthorized"}, 401)
            return False
        return True

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if not self._auth():
            return
        if u.path == "/api/v1/status":
            self._json({"status": "ok", "active_users": ETAT["spectateurs"], "active_user_connections": ETAT["spectateurs"],
                        "active_user_streams": [], "active_provider_connections": {"motherboard": ETAT["spectateurs"]}})
        elif u.path == "/api/v1/failover/groups":
            self._json({"etag": ETAT["etag"], "applied_etag": ETAT["etag"], "groups": GROUPES, "diagnostics": {},
                        "display_stale": []})
        elif u.path == "/api/v1/failover/health":
            g = next((g for g in GROUPES if g["group_vid"] == int(q["group"][0])), None)
            if not g:
                return self._json({"error": "not found"}, 404)
            membres = []
            for i, mb in enumerate(g["members"]):
                cle = mb["member_ref"]["stream_id"]
                membres.append({"member_vid": mb["member_vid"], "member_ref": mb["member_ref"], "title": mb["title"],
                                "rank": i + 1, "failure_streak": ETAT["pannes"].get(cle, 0),
                                "circuit": "open" if ETAT["pannes"].get(cle) else "closed"})
            self._json({"members": membres, "capacity": {}})
        elif u.path == "/api/v1/failover/overrides":
            self._json({"etag": ETAT["etag"], "file": "/app/config/failover.yml", "overrides": ETAT["corrections"]})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/auth/token":
            c = self._corps()
            if c.get("username") == "admin" and c.get("password") == "secret":
                return self._json({"token": "jeton-ok", "username": "admin"})
            return self._json({"error": "bad credentials"}, 401)
        if u.path == "/test/spectateurs":
            ETAT["spectateurs"] = int(self._corps()["n"])
            return self._json({"ok": True})
        if u.path == "/test/panne":
            c = self._corps()
            ETAT["pannes"][c["stream_id"]] = ETAT["pannes"].get(c["stream_id"], 0) + 1
            return self._json({"ok": True})
        if not self._auth():
            return
        if u.path == "/api/v1/failover/apply":
            return self._json({"accepted": True}, 202)
        self._json({"error": "not found"}, 404)

    def do_PUT(self):
        u = urlparse(self.path)
        if not self._auth():
            return
        if u.path != "/api/v1/failover/overrides":
            return self._json({"error": "not found"}, 404)
        c = self._corps()
        with VERROU:
            if c.get("expected_etag") != ETAT["etag"]:
                return self._json({"current_etag": ETAT["etag"]}, 409)
            for e in c["overrides"].get("auto_overrides", []):
                for sel in e.get("order", []):
                    extra = set(sel) - {"input", "stream_id", "name", "title", "name_regex", "group", "epg_channel_id"}
                    if extra or ("stream_id" in sel and set(sel) != {"input", "stream_id"}):
                        return self._json([{"selector": sel, "problem": "invalid"}], 422)
            ETAT["n"] += 1
            ETAT["etag"] = f"e{ETAT['n'] + 1}"
            ETAT["corrections"] = c["overrides"]
            with open(os.path.join(SORTIE, f"ordre-{ETAT['n']}.json"), "w") as f:
                json.dump(c, f, ensure_ascii=False, indent=2)
        self._json({"etag": ETAT["etag"], "file": "/app/config/failover.yml", "hot_applied": True})


if __name__ == "__main__":
    s = ThreadingHTTPServer(("127.0.0.1", PORT), G)
    s.daemon_threads = True
    print(f"faux tuliprox sur {PORT}", flush=True)
    s.serve_forever()
