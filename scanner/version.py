"""Version de l'application et recherche de mise à jour (dernière image construite sur GitHub)."""
import json
import logging
import os
import threading
import time
import urllib.request

VERSION = "1.13.0"
COMMIT = os.environ.get("APP_COMMIT", "")[:7] or "dev"
DATE = os.environ.get("APP_DATE", "")
DEPOT = os.environ.get("APP_DEPOT", "DominoLeChat/tuliprox-scanner")
INTERVALLE_S = 6 * 3600

log = logging.getLogger("version")


class Version:
    def __init__(self):
        self.derniere = None          # {"commit", "date", "message"}
        self.verifie = None
        self.erreur = None
        self._evenement = threading.Event()

    def public(self):
        if COMMIT == "dev":
            etat = "inconnu"
        elif self.derniere is None:
            etat = "inconnu"
        else:
            etat = "a_jour" if self.derniere["commit"] == COMMIT else "maj"
        return {"version": VERSION, "commit": COMMIT, "date": DATE, "etat": etat, "derniere": self.derniere,
                "verifie": self.verifie, "erreur": self.erreur, "depot": DEPOT}

    def verifier(self):
        url = (f"https://api.github.com/repos/{DEPOT}/actions/workflows/image.yml/runs"
               "?branch=main&status=success&per_page=1")
        req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                                   "User-Agent": "tuliprox-scanner"})
        try:
            with urllib.request.urlopen(req, timeout=20) as rep:
                runs = json.load(rep).get("workflow_runs") or []
        except Exception as e:                  # pas d'internet, limite de l'API… on réessaiera
            self.erreur = f"vérification impossible : {e}"
            self.verifie = time.time()
            return
        self.erreur = None
        self.verifie = time.time()
        if runs:
            r = runs[0]
            message = ((r.get("head_commit") or {}).get("message") or "").splitlines()
            nouvelle = {"commit": r["head_sha"][:7], "date": r.get("updated_at") or r.get("created_at"),
                        "message": message[0] if message else ""}
            if nouvelle["commit"] != COMMIT and (self.derniere or {}).get("commit") != nouvelle["commit"] \
                    and COMMIT != "dev":
                log.info("Mise à jour disponible : %s (%s)", nouvelle["message"], nouvelle["commit"])
            self.derniere = nouvelle

    def boucle(self):
        while True:
            self.verifier()
            self._evenement.wait(INTERVALLE_S)
            self._evenement.clear()

    def maintenant(self):
        self._evenement.set()
