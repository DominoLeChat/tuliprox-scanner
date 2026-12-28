"""Interface web (page unique) et petite API JSON."""
import base64
import collections
import gzip
import hmac
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import classement, serveurs
from . import essais as essais_mod
from .reglages import connexion_publique, definitions_pour_ui

STATIQUE = os.path.join(os.path.dirname(__file__), "static")


class Journal(logging.Handler):
    """Garde les dernières lignes du journal pour l'interface."""
    def __init__(self, taille=400):
        super().__init__()
        self.lignes = collections.deque(maxlen=taille)

    def emit(self, record):
        try:
            self.lignes.append({"ts": record.created, "niveau": record.levelname, "texte": record.getMessage()})
        except Exception:
            pass


def creer_serveur(moteur, connexion, reglages, journal, version):
    class Gestionnaire(BaseHTTPRequestHandler):
        server_version = "tuliprox-scanner"

        def log_message(self, *_args):
            pass

        def _autorise(self):
            if not connexion.mot_de_passe_ui:
                return True
            entete = self.headers.get("Authorization", "")
            if entete.startswith("Basic "):
                try:
                    _u, _, mdp = base64.b64decode(entete[6:]).decode().partition(":")
                except ValueError:
                    mdp = ""
                if hmac.compare_digest(mdp.encode(), connexion.mot_de_passe_ui.encode()):
                    return True
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="tuliprox-scanner"')
            self.end_headers()
            return False

        def _envoyer(self, corps, type_, statut=200):
            self.send_response(statut)
            if len(corps) > 2000 and "gzip" in self.headers.get("Accept-Encoding", ""):
                corps = gzip.compress(corps, compresslevel=5)
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Type", type_)
            self.send_header("Vary", "Accept-Encoding")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(corps)))
            self.end_headers()
            self.wfile.write(corps)

        def _json(self, donnees, statut=200):
            self._envoyer(json.dumps(donnees, ensure_ascii=False).encode(), "application/json; charset=utf-8", statut)

        def do_GET(self):
            url = urlparse(self.path)
            if url.path == "/sante":
                return self._json({"ok": True})
            if not self._autorise():
                return
            if url.path in ("/", "/index.html"):
                with open(os.path.join(STATIQUE, "index.html"), "rb") as f:
                    corps = f.read()
                self._envoyer(corps, "text/html; charset=utf-8")
            elif url.path == "/api/etat":
                self._json(dict(etat(moteur, connexion), version=version.public()))
            elif url.path == "/api/chaines":
                self._json(chaines(moteur))
            elif url.path == "/api/reglages":
                self._json({"valeurs": reglages.tout(), "definitions": definitions_pour_ui()})
            elif url.path == "/api/serveurs":
                self._json({"bilan": moteur.base.lire("serveurs"), "docker": serveurs.docker_disponible(),
                            "conteneur": serveurs.TULIPROX_CONTENEUR,
                            "source_modifiable": os.access(connexion.source_yml, os.W_OK),
                            "comptes": [{k: c[k] for k in ("utilisateur", "urls", "actuelle", "nom")}
                                        for c in moteur._comptes_a_comparer()]})
            elif url.path == "/api/comparaison":
                q = parse_qs(url.query)
                res = dict(moteur.comparaison(q.get("periode", ["30"])[0], q.get("communes", ["0"])[0] == "1",
                                              q.get("listes", ["1"])[0] != "0"))
                res.update(essais=moteur.essais_publics(), topo=moteur.base.lire("dernier_topo"),
                           essais_nuit=reglages.essais_nuit, essais_fin=reglages.essais_fin,
                           iptvorg_france=essais_mod.IPTVORG_FRANCE)
                self._json(res)
            elif url.path == "/api/fournisseur/flux":
                self._json(moteur.flux_fournisseur(parse_qs(url.query).get("entree", [""])[0]))
            elif url.path == "/api/visionnage":
                self._json(moteur.visionnage.public())
            elif url.path == "/api/journal":
                self._json(list(journal.lignes))
            elif url.path == "/api/historique":
                q = parse_qs(url.query)
                self._json(moteur.base.historique(q.get("entree", [""])[0], q.get("id", [""])[0]))
            else:
                self._json({"erreur": "introuvable"}, 404)

        def do_POST(self):
            if not self._autorise():
                return
            longueur = int(self.headers.get("Content-Length") or 0)
            # Une page d'un autre site ne peut envoyer du JSON qu'après un accord que ce serveur ne donne jamais
            # (requête OPTIONS) : exiger ce type bloque les commandes envoyées à l'insu de l'utilisateur.
            if self.headers.get_content_type() != "application/json":
                self.close_connection = True
                return self._json({"erreur": "Content-Type: application/json obligatoire"}, 415)
            try:
                corps = json.loads(self.rfile.read(longueur) or b"{}") if longueur else {}
            except ValueError:
                return self._json({"erreur": "JSON invalide"}, 400)
            url = urlparse(self.path)
            if url.path == "/api/reglages":
                erreurs = reglages.modifier(corps)
                if not erreurs:
                    moteur.invalider()
                    logging.getLogger("web").info("Réglages enregistrés")
                self._json({"ok": not erreurs, "erreurs": erreurs}, 200 if not erreurs else 400)
            elif url.path == "/api/essai":
                id_, erreurs = moteur.enregistrer_essai(corps)
                self._json({"ok": not erreurs, "erreurs": erreurs, "id": id_}, 200 if not erreurs else 400)
            elif url.path == "/api/essai/supprimer":
                ok = moteur.supprimer_essai(str(corps.get("id") or ""))
                self._json({"ok": ok}, 200 if ok else 404)
            elif url.path == "/api/essai/preparer":
                id_ = str(corps.get("id") or "")
                if id_ not in moteur.essais():
                    return self._json({"ok": False}, 404)
                threading.Thread(target=moteur.preparer_essai, args=(id_,), daemon=True).start()
                self._json({"ok": True})
            elif url.path == "/api/fournisseur":
                erreurs = moteur.modifier_fiche(str(corps.get("entree") or ""), corps)
                self._json({"ok": not erreurs, "erreurs": erreurs}, 200 if not erreurs else 400)
            elif url.path == "/api/action":
                genre = corps.get("action")
                if genre == "verifier_maj":
                    version.maintenant()
                    return self._json({"message": "vérification lancée"})
                if genre not in ("complet", "controle", "chaine", "stop", "appliquer", "actualiser", "recommencer",
                                 "reinitialiser", "serveurs", "lever_pause", "tester_notif", "essais"):
                    return self._json({"erreur": "action inconnue"}, 400)
                self._json({"message": moteur.demander(genre, corps.get("cle"), bool(corps.get("force")))})
            else:
                self._json({"erreur": "introuvable"}, 404)

    serveur = ThreadingHTTPServer(("0.0.0.0", connexion.port), Gestionnaire)
    serveur.daemon_threads = True
    return serveur


def etat(moteur, connexion):
    t = moteur.travail
    jour = time.time() - 86400
    cl = moteur.classement() if moteur.groupes else {}
    chaines_sures = sum(1 for s in cl.values() if s and s[0]["fiable"])
    return {
        "tuliprox": {"ok": moteur.tuliprox_erreur is None, "erreur": moteur.tuliprox_erreur or moteur.groupes_erreur,
                     "spectateurs": moteur.spectateurs, "connexions": moteur.connexions_tuliprox, "cible": connexion.cible},
        "occupe": moteur.occupe,
        "travail": t.public() if t else None,
        "file": [{"genre": g, "cle": c} for g, c in list(moteur.demandes)],
        "echeances": moteur.prochaines_echeances(),
        "derniere_application": moteur.derniere_application,
        "resume_nuit": moteur.base.lire("resume_nuit"),
        "dernier_complet": moteur.base.lire("dernier_complet"),
        "analyse_interrompue": None if t and t.genre == "complet" else moteur.analyse_interrompue(),
        "serveurs": _resume_serveurs(moteur),
        "garde": moteur.garde.public(),
        "masquage": moteur.masquage_public(),
        "urgences": [{"cle": k, **v} for k, v in list(moteur.urgences.items())],
        "tests_immediats": [{"cle": k, "nom": moteur._nom(k), "force": f} for k, f in list(moteur.tests_immediats.items())],
        "comptes_info": {k: {c: v.get(c) for c in ("ok", "expiration", "statut", "erreur", "ts", "max_connexions")}
                         for k, v in (moteur.base.lire("comptes_info", {}) or {}).items()},
        "notifications": moteur.notif.configuree(),
        "dernier_controle": moteur.base.lire("dernier_controle"),
        "nb_chaines": len(moteur.groupes),
        "nb_sources": sum(len(g["membres"]) for g in moteur.groupes),
        "chaines_sures": chaines_sures,
        "tests_24h": moteur.base.resume(jour),
        "comptes": [c.public() for liste in moteur.comptes.values() for c in liste],
        "connexion": connexion_publique(connexion),
    }


def _resume_serveurs(moteur):
    b = moteur.base.lire("serveurs") or {}
    return {"derniere": b.get("ts"), "comptes": [{"nom": c.get("nom") or c.get("utilisateur"), "decision": c.get("decision"),
                                                  "actuelle": c.get("actuelle"), "meilleure": c.get("meilleure")}
                                                 for c in b.get("comptes", [])],
            "application": b.get("application"), "nb_urls": len(serveurs.lire_urls(moteur.reglages.serveurs))}


def chaines(moteur):
    cl = moteur.classement()
    soir = moteur.base.notes_soir(time.time() - 14 * 86400)
    sortie = []
    for g in moteur.groupes:
        sources = [dict(s, soir=soir.get((s["entree"], str(s["stream_id"])))) for s in cl.get(g["cle"], [])]
        sortie.append({"cle": g["cle"], "nom": g["nom"], "theme": g["theme"], "logo": g["logo"],
                       "fiabilite": round(classement.fiabilite_chaine(sources), 3), "sources": sources})
    return sortie
