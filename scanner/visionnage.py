"""Historique des visionnages : combien d'utilisateurs et de connexions fournisseur en même temps, et quand la limite
est dépassée.

Le relevé vient de l'état de Tuliprox, lu toutes les 2 à 10 s par le moteur. Un passage plus court peut donc échapper.
"""
import datetime as dt
import logging
import threading
import time

from .notifications import esc

log = logging.getLogger("visionnage")

ECART_MAX_S = 60            # sans relevé depuis plus longtemps, on ne suppose pas que rien n'a changé
ECRITURE_S = 60             # la fin d'une période en cours n'est écrite en base que toutes les 60 s
CONFIRMATION_S = 15         # un zapping ferme une connexion juste après avoir ouvert l'autre : pas une alerte


class Visionnage:
    def __init__(self, reglages, base, notif):
        self.reglages, self.base, self.notif = reglages, base, notif
        self._verrou = threading.Lock()
        self._periode = None            # {"id", "debut", "fin", "spectateurs", "connexions", "ecrite"}
        self._depasse_depuis = None
        self._signale = False
        if base.lire("visionnage_depuis") is None:
            base.ecrire("visionnage_depuis", time.time())

    def relever(self, spectateurs, connexions, maintenant=None):
        """Appelé à chaque lecture réussie de l'état de Tuliprox."""
        ts = time.time() if maintenant is None else maintenant
        with self._verrou:
            p = self._periode
            continu = p is not None and 0 <= ts - p["fin"] <= ECART_MAX_S
            if p is not None and (not continu or (p["spectateurs"], p["connexions"]) != (spectateurs, connexions)):
                self.base.fin_visionnage(p["id"], ts if continu else p["fin"])
                self._periode = p = None
            if p is not None:
                p["fin"] = ts
                if ts - p["ecrite"] >= ECRITURE_S:
                    self.base.fin_visionnage(p["id"], ts)
                    p["ecrite"] = ts
            elif spectateurs or connexions:
                self._periode = {"id": self.base.ajouter_visionnage(ts, spectateurs, connexions), "debut": ts, "fin": ts,
                                 "spectateurs": spectateurs, "connexions": connexions, "ecrite": ts}
            if not continu:
                self._depasse_depuis, self._signale = None, False
            self._verifier_limite(spectateurs, connexions, ts)

    def _verifier_limite(self, spectateurs, connexions, ts):
        limite = self.reglages.visionnage_max
        if spectateurs <= limite and connexions <= limite:
            self._depasse_depuis, self._signale = None, False
            return
        if self._depasse_depuis is None:
            self._depasse_depuis = ts
        if self._signale or ts - self._depasse_depuis < CONFIRMATION_S:
            return
        self._signale = True
        log.warning("Limite dépassée : %d utilisateur(s), %d connexion(s) fournisseur (limite %d)",
                    spectateurs, connexions, limite)
        self.notif.envoyer("visionnage", f"👥 <b>Limite de {esc(limite)} dépassée</b> : {spectateurs} utilisateur(s) et "
                                         f"{connexions} connexion(s) fournisseur en même temps")

    def public(self, jours=7, maintenant=None):
        ts = time.time() if maintenant is None else maintenant
        limite, debut = self.reglages.visionnage_max, ts - jours * 86400
        with self._verrou:
            en_cours = dict(self._periode) if self._periode else None
        periodes = []
        for id_, d, f, s, c in self.base.visionnages(debut):
            if en_cours and id_ == en_cours["id"]:
                f = en_cours["fin"]
            periodes.append((max(d, debut), f, s, c))
        depassements = []
        for d, f, s, c in periodes:
            if s <= limite and c <= limite:
                continue
            dernier = depassements[-1] if depassements else None
            if dernier and d - dernier["fin"] < 1:
                dernier.update(fin=f, spectateurs=max(s, dernier["spectateurs"]),
                               connexions=max(c, dernier["connexions"]))
            else:
                depassements.append({"debut": d, "fin": f, "spectateurs": s, "connexions": c})
        for d in depassements:
            d["duree"] = round(d["fin"] - d["debut"])
        par_jour = {}
        for d, _f, s, c in periodes:
            j = par_jour.setdefault(dt.datetime.fromtimestamp(d).strftime("%Y-%m-%d"), [0, 0])
            j[0], j[1] = max(j[0], s), max(j[1], c)
        return {
            "jours": jours, "limite": limite, "depuis": self.base.lire("visionnage_depuis"),
            "max_spectateurs": max((p[2] for p in periodes), default=0),
            "max_connexions": max((p[3] for p in periodes), default=0),
            "temps_visionnage_s": round(sum(f - d for d, f, s, _c in periodes if s)),
            "nb_depassements": sum(1 for d in depassements if d["duree"] >= CONFIRMATION_S),
            "nb_brefs": sum(1 for d in depassements if d["duree"] < CONFIRMATION_S),
            "depassements": depassements[::-1][:20],
            "par_jour": [{"jour": j, "spectateurs": v[0], "connexions": v[1]} for j, v in sorted(par_jour.items())],
            "pannes": len(self.base.incidents_depuis(debut)),
        }
