"""Client de l'API d'administration de Tuliprox (celle de l'interface web)."""
import json
import logging
import threading
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("tuliprox")

# Les variables HTTP(S)_PROXY de l'environnement ne doivent pas détourner les appels vers Tuliprox.
_OUVREUR = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class ErreurTuliprox(Exception):
    def __init__(self, message, statut=None, corps=None):
        super().__init__(message)
        self.statut = statut
        self.corps = corps


class Tuliprox:
    def __init__(self, base_url, utilisateur, mot_de_passe, cible):
        self.base = base_url.rstrip("/")
        self.utilisateur = utilisateur
        self.mot_de_passe = mot_de_passe
        self.cible = cible
        self._jeton = None
        self._verrou = threading.Lock()

    # -- bas niveau -------------------------------------------------------------------------------------------
    def _connexion(self):
        corps = json.dumps({"username": self.utilisateur, "password": self.mot_de_passe}).encode()
        req = urllib.request.Request(self.base + "/auth/token", data=corps, method="POST",
                                     headers={"Content-Type": "application/json", "Accept": "application/json"})
        try:
            with _OUVREUR.open(req, timeout=15) as rep:
                self._jeton = json.load(rep).get("token")
        except urllib.error.HTTPError as e:
            raise ErreurTuliprox(f"connexion à Tuliprox refusée (HTTP {e.code}) : vérifiez TULIPROX_UTILISATEUR "
                                 f"et TULIPROX_MOT_DE_PASSE", e.code) from None
        except (urllib.error.URLError, OSError) as e:
            raise ErreurTuliprox(f"Tuliprox injoignable à {self.base} : {getattr(e, 'reason', e)}") from None
        if not self._jeton:
            raise ErreurTuliprox("Tuliprox n'a pas renvoyé de jeton de connexion")

    def _appel(self, methode, chemin, params=None, corps=None, delai=30):
        url = self.base + "/api/v1" + chemin
        if params:
            url += "?" + urllib.parse.urlencode(params)
        donnees = json.dumps(corps).encode() if corps is not None else None
        for essai in range(2):
            with self._verrou:
                if self._jeton is None:
                    self._connexion()
                jeton = self._jeton
            entetes = {"Accept": "application/json", "Authorization": f"Bearer {jeton}"}
            if donnees is not None:
                entetes["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=donnees, method=methode, headers=entetes)
            try:
                with _OUVREUR.open(req, timeout=delai) as rep:
                    brut = rep.read()
                    return json.loads(brut) if brut else None
            except urllib.error.HTTPError as e:
                texte = e.read().decode("utf-8", "replace")
                if e.code == 401 and essai == 0:
                    with self._verrou:
                        self._jeton = None
                    continue
                try:
                    detail = json.loads(texte)
                except ValueError:
                    detail = texte
                raise ErreurTuliprox(f"{methode} {chemin} : HTTP {e.code} {texte[:300]}", e.code, detail) from None
            except (urllib.error.URLError, OSError) as e:
                raise ErreurTuliprox(f"Tuliprox injoignable : {getattr(e, 'reason', e)}") from None
        raise ErreurTuliprox(f"{methode} {chemin} : accès refusé")

    # -- état -------------------------------------------------------------------------------------------------
    def etat(self):
        """(nombre de spectateurs, connexions fournisseur ouvertes par Tuliprox)."""
        s = self._appel("GET", "/status", delai=10)
        fournisseur = sum((s.get("active_provider_connections") or {}).values())
        return int(s.get("active_user_connections") or 0), int(fournisseur)

    # -- groupes de secours -----------------------------------------------------------------------------------
    def groupes(self):
        return self._appel("GET", "/failover/groups", {"target": self.cible}, delai=60)

    def sante(self, group_vid):
        return self._appel("GET", "/failover/health", {"target": self.cible, "group": group_vid})

    def corrections(self):
        return self._appel("GET", "/failover/overrides", {"target": self.cible})

    def enregistrer_corrections(self, etag, corrections):
        return self._appel("PUT", "/failover/overrides", {"target": self.cible},
                           {"expected_etag": etag, "overrides": corrections}, delai=60)

    def mise_a_jour_cible(self):
        return self._appel("POST", "/failover/apply", {"target": self.cible})
