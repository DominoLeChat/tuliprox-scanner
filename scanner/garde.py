"""Sécurité anti-bannissement : espace les connexions au fournisseur et met un compte en pause s'il est refusé.

Les panneaux Xtream bloquent surtout deux choses : trop de connexions simultanées (le scanner n'en ouvre jamais plus
que Tuliprox n'en laisse libres) et le « flood », c'est-à-dire trop de requêtes en peu de temps depuis la même
adresse IP. Ici :
- toutes les connexions à un même fournisseur (flux et appels d'API, tous ses comptes confondus) passent par un même
  limiteur ; chaque fournisseur a le sien (on peut en tester plusieurs à la fois) ;
- après plusieurs refus de suite pour un compte (HTTP 401/403/429/5xx, connexion impossible), ce compte est mis en
  pause, et la pause double à chaque récidive ;
- HTTP 429 (« trop de requêtes ») met le compte en pause tout de suite.
"""
import collections
import logging
import threading
import time

log = logging.getLogger("garde")

PAUSE_MAX_MIN = 240


def suspecte(http, erreur):
    """Une erreur qui peut venir d'une protection du fournisseur (et pas d'une chaîne simplement en panne)."""
    if http:
        return http in (401, 403, 429) or http >= 500
    return bool(erreur) and erreur.startswith("connexion impossible")


class Garde:
    def __init__(self, reglages):
        self.reglages = reglages
        self._verrou = threading.Lock()
        self._ouvertures = {}                         # fournisseur -> horodatage des dernières connexions
        self._comptes = {}                            # utilisateur -> {erreurs, pauses, jusqua, raison}
        self.sur_pause = None                         # rappel (compte, minutes, raison) pour les notifications

    def _etat(self, cle):
        return self._comptes.setdefault(cle, {"erreurs": 0, "pauses": 0, "jusqua": 0.0, "raison": ""})

    def attendre(self, cle, travail=None, fournisseur=""):
        """Bloque jusqu'à ce qu'une connexion pour le compte `cle` (du `fournisseur`, une entrée de Tuliprox) soit
        permise. False si le travail s'arrête."""
        while True:
            if travail is not None and travail.stop.is_set():
                return False
            maintenant = time.time()
            par_minute = max(1, self.reglages.garde_par_minute)
            with self._verrou:
                e = self._etat(cle)
                ouvertures = self._ouvertures.setdefault(fournisseur or "", collections.deque())
                while ouvertures and ouvertures[0] < maintenant - 60:
                    ouvertures.popleft()
                attente, raison = 0.0, None
                if e["jusqua"] > maintenant:
                    attente = e["jusqua"] - maintenant
                    raison = (f"pause de sécurité pour {cle} jusqu'à "
                              f"{time.strftime('%H:%M', time.localtime(e['jusqua']))} ({e['raison']})")
                elif len(ouvertures) >= par_minute:
                    attente = ouvertures[0] + 60 - maintenant
                elif ouvertures and maintenant - ouvertures[-1] < 60 / par_minute:
                    attente = ouvertures[-1] + 60 / par_minute - maintenant
                if attente <= 0:
                    ouvertures.append(maintenant)
                    if travail is not None and travail.attente and travail.attente.startswith("pause de sécurité"):
                        travail.attente = None
                    return True
            if travail is not None and raison:
                travail.attente = raison
                if hasattr(travail, "attente_debut"):     # pause de sécurité : ne compte pas dans le temps restant
                    travail.attente_debut()
                    try:
                        time.sleep(min(attente, 2.0))
                    finally:
                        travail.attente_fin()
                    continue
            time.sleep(min(attente, 2.0))

    def signaler(self, cle, http=0, erreur=""):
        """Résultat d'une connexion : remet le compteur à zéro, ou le fait monter jusqu'à la pause."""
        with self._verrou:
            e = self._etat(cle)
            if not suspecte(http, erreur):
                if e["erreurs"] or e["pauses"]:
                    log.info("%s : le fournisseur répond de nouveau normalement", cle)
                e["erreurs"], e["pauses"] = 0, 0
                return
            e["erreurs"] += 1
            seuil = max(1, self.reglages.garde_erreurs)
            if http == 429 or e["erreurs"] >= seuil:
                minutes = min(PAUSE_MAX_MIN, self.reglages.garde_pause_min * (2 ** e["pauses"]))
                e["pauses"] += 1
                e["erreurs"] = 0
                e["jusqua"] = time.time() + minutes * 60
                e["raison"] = ("le fournisseur demande de ralentir (HTTP 429)" if http == 429
                               else f"{seuil} refus de suite, dernier : {erreur or 'HTTP %s' % http}")
                log.warning("Pause de sécurité de %d min pour %s : %s", minutes, cle, e["raison"])
                rappel = (self.sur_pause, minutes, e["raison"])
            else:
                return
        if rappel[0] is not None:
            try:
                rappel[0](cle, rappel[1], rappel[2])
            except Exception:
                log.exception("Notification de pause impossible")

    def lever(self):
        with self._verrou:
            leves = [c for c, e in self._comptes.items() if e["jusqua"] > time.time()]
            for e in self._comptes.values():
                e.update(erreurs=0, pauses=0, jusqua=0.0, raison="")
        if leves:
            log.info("Pause de sécurité levée à la main : %s", ", ".join(leves))
        return leves

    def public(self):
        maintenant = time.time()
        with self._verrou:
            par_fournisseur = {f: len([t for t in o if t >= maintenant - 60]) for f, o in self._ouvertures.items()}
            return {"par_minute": max(par_fournisseur.values(), default=0),
                    "par_fournisseur": {f: n for f, n in par_fournisseur.items() if n},
                    "pauses": [{"compte": c, "jusqua": e["jusqua"], "raison": e["raison"]}
                               for c, e in self._comptes.items() if e["jusqua"] > maintenant]}
