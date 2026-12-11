"""Le moteur : planification, tests en arrière-plan, classement et envoi de l'ordre à Tuliprox."""
import collections
import copy
import datetime as dt
import hashlib
import json
import logging
import os
import random
import threading
import time

from . import classement, serveurs
from .garde import Garde
from .fournisseur import Compte, lire_comptes
from .mesure import METHODE, Mesure, mesurer, note_lente, noter
from .reglages import DONNEES
from .tuliprox import ErreurTuliprox

log = logging.getLogger("moteur")

POIDS_COMPLET = 1.0
POIDS_CONTROLE_OK = 0.3       # un contrôle réussi prouve seulement que la source démarre
POIDS_CONTROLE_ECHEC = 1.0
PAUSE_ENTRE_TESTS_S = 2.0     # le fournisseur libère la connexion
NOTE_APRES_2E_ESSAI = 0.9     # Tuliprox réessaie aussi : le spectateur attend juste quelques secondes de plus
ENVOI_PENDANT_ANALYSE_S = 120  # pendant une analyse, l'ordre est envoyé à Tuliprox au plus toutes les 2 min
REFRAICHIR_GROUPES_S = 1800
DELAI_MIN_ENTRE_NUITS_H = 12
REPRISE_MAX_J = 3             # une analyse interrompue depuis plus longtemps repart de zéro  # la nuit suivante ne reteste pas ce qui l'a été depuis moins de 12 h


class Travail:
    def __init__(self, genre, libelle, total):
        self.genre, self.libelle, self.total = genre, libelle, total
        self.fait = 0
        self.debut = time.time()
        self.en_cours = {}
        self.attente = None
        self.stop = threading.Event()

    def public(self):
        return {"genre": self.genre, "libelle": self.libelle, "total": self.total, "fait": self.fait,
                "debut": self.debut, "en_cours": list(self.en_cours.values()), "attente": self.attente}


class _Coupure:
    """Drapeau passé à la mesure : vrai si on arrête le travail ou si quelqu'un se met à regarder."""
    def __init__(self, moteur, travail):
        self.moteur, self.travail = moteur, travail

    def is_set(self):
        return self.travail.stop.is_set() or self.moteur.occupe


class Moteur:
    def __init__(self, connexion, reglages, base, tuliprox, comptes):
        self.cx, self.reglages, self.base, self.tp, self.comptes = connexion, reglages, base, tuliprox, comptes
        self.groupes = []
        self.groupes_ts = 0
        self.groupes_erreur = None
        self.occupe = True             # prudence tant que l'état de Tuliprox n'est pas connu
        self.spectateurs = None
        self.connexions_tuliprox = None
        self.tuliprox_erreur = None
        self.derniere_activite = 0.0
        self.travail = None
        self.demandes = collections.deque()
        self._verrou = threading.RLock()
        self._a_appliquer = False
        self._activite_depuis_sync = True
        self._sante_precedente = None
        self._derniere_sync = 0.0
        self._demarre = time.time()
        self.derniere_application = base.lire("derniere_application")
        self._cache_classement = None
        self.garde = Garde(reglages)
        self._renoter_lentes()
        self._oublier_vitesses_v1()

    def _oublier_vitesses_v1(self):
        """Les premières versions sous-estimaient la vitesse des flux livrés par segments : ces verdicts sont oubliés."""
        if self.base.lire("mesure_v2"):
            return
        n = len(self.base._ex("SELECT id FROM tests WHERE verdict LIKE 'trop lente%' OR verdict LIKE '%gel(s)%'"))
        self.base._ex("DELETE FROM tests WHERE verdict LIKE 'trop lente%' OR verdict LIKE '%gel(s)%'")
        self.base.ecrire("mesure_v2", True)
        if n:
            log.info("%d test(s) « trop lente » ou « gel » de l'ancienne mesure oublié(s) : ils seront refaits", n)

    def _renoter_lentes(self):
        """Les tests « trop lente » d'avant la note graduée valaient tous 0,3 : on les renote d'après leur vitesse."""
        if self.base.lire("renotation_lentes"):
            return
        n = 0
        for id_, mesure in self.base._ex("SELECT id, mesure FROM tests WHERE verdict LIKE 'trop lente%'"):
            v = json.loads(mesure or "{}").get("vitesse_min")
            if v is not None:
                self.base._ex("UPDATE tests SET note=? WHERE id=?", (note_lente(v, self.reglages.vitesse_min), id_))
                n += 1
        self.base.ecrire("renotation_lentes", True)
        if n:
            log.info("%d test(s) de sources lentes renoté(s) selon leur vitesse", n)

    # == surveillance ============================================================================================
    def surveiller(self):
        while True:
            try:
                spect, conn = self.tp.etat()
                self.spectateurs, self.connexions_tuliprox, self.tuliprox_erreur = spect, conn, None
                occupe = spect > 0 or conn > 0
            except ErreurTuliprox as e:
                if self.tuliprox_erreur != str(e):
                    log.warning("%s", e)
                self.tuliprox_erreur = str(e)
                occupe = True
            if occupe:
                self.derniere_activite = time.time()
                self._activite_depuis_sync = True
                if not self.occupe and self.travail:
                    log.info("Quelqu'un regarde la TV : tests en pause")
            self.occupe = occupe
            time.sleep(2 if self.travail else 10)

    def libre_depuis(self):
        return 0 if self.occupe else time.time() - self.derniere_activite

    # == groupes =================================================================================================
    def charger_groupes(self):
        try:
            rep = self.tp.groupes()
        except ErreurTuliprox as e:
            self.groupes_erreur = str(e)
            log.warning("Liste des chaînes indisponible : %s", e)
            return False
        groupes = []
        for g in (rep or {}).get("groups", []):
            membres = []
            for m in g.get("members", []):
                ref = m.get("member_ref") or {}
                membres.append({"entree": ref.get("input") or m.get("input_name"), "stream_id": str(ref.get("stream_id")),
                                "provider_id": m.get("provider_id") or ref.get("stream_id"), "titre": m.get("title", "")})
            if membres:
                groupes.append({"cle": g["key"], "origine": g.get("origin"), "vid": g.get("group_vid"),
                                "nom": g.get("name") or g["key"], "theme": g.get("playlist_group") or "",
                                "logo": g.get("logo") or "", "membres": membres})
        groupes.sort(key=lambda g: g["nom"].lower())
        with self._verrou:
            self.groupes, self.groupes_ts, self.groupes_erreur = groupes, time.time(), None
            self._cache_classement = None
        log.info("%d chaînes, %d sources chargées depuis Tuliprox (cible %s)", len(groupes),
                 sum(len(g["membres"]) for g in groupes), self.cx.cible)
        return True

    # == classement ==============================================================================================
    def classement(self):
        with self._verrou:
            if self._cache_classement is not None:
                return self._cache_classement
            groupes = list(self.groupes)
        obs = self.base.observations(avec_incidents=self.reglages.incidents_reels)
        infos, derniers = self.base.dernieres_infos()
        incidents = self.base.nb_incidents(time.time() - 7 * 86400)
        res = {}
        for g in groupes:
            res[g["cle"]] = classement.classer_groupe(g["membres"], obs, infos, derniers, incidents, self.reglages)
        with self._verrou:
            self._cache_classement = res
        return res

    def invalider(self):
        with self._verrou:
            self._cache_classement = None
            self._a_appliquer = True

    # == mesure d'une source =====================================================================================
    def _tester(self, travail, compte, membre, genre):
        r = self.reglages
        controle = genre == "controle"
        url = compte.url_flux(membre["provider_id"])
        coupure = _Coupure(self, travail)

        def mesure():
            if not self.garde.attendre(compte.utilisateur, travail):
                return Mesure(interrompue=True)
            m = mesurer(url, observation_s=r.controle_s if controle else r.observation_s,
                        rafale_max_s=3 if controle else 30, demarrage_max_s=r.demarrage_max_s,
                        sans_donnees_s=r.sans_donnees_s, arreter=coupure)
            if not m.interrompue:
                self.garde.signaler(compte.utilisateur, m.http, m.erreur)
            return m

        m = mesure()
        note, verdict = noter(m, r.vitesse_min)
        if note is None:
            return None
        if m.erreur:
            # comme Tuliprox (same_source_retries) : un 2e essai avant de déclarer la source en panne
            premiere_erreur = m.erreur
            time.sleep(3)
            m = mesure()
            note, verdict = noter(m, r.vitesse_min)
            if note is None:
                return None
            if m.erreur:
                verdict = f"{premiere_erreur} (2 essais)"
            else:
                note = min(note, NOTE_APRES_2E_ESSAI)
                verdict = f"{verdict}, au 2e essai (1er : {premiere_erreur})"
        poids = POIDS_COMPLET if not controle else (POIDS_CONTROLE_OK if note >= 0.99 else POIDS_CONTROLE_ECHEC)
        self.base.ajouter_test(membre["entree"], membre["stream_id"], compte.nom, genre, note, poids, verdict, m.dict())
        self.invalider()
        niveau = logging.INFO if note >= 0.99 else logging.WARNING
        log.log(niveau, "%s  %s [%s] : %s", "contrôle" if controle else "test", membre["titre"], compte.nom, verdict)
        return note

    def _attendre_libre(self, travail, echeance=None):
        """Attend que personne ne regarde depuis `reprise_apres_min`. False si le travail doit s'arrêter."""
        while True:
            if travail.stop.is_set():
                return False
            if echeance and time.time() >= echeance:
                return False
            attente = self.reglages.reprise_apres_min * 60 - self.libre_depuis()
            if not self.occupe and attente <= 0:
                travail.attente = None
                return True
            if self.tuliprox_erreur:
                travail.attente = "Tuliprox injoignable"
            elif self.occupe and not self.spectateurs:
                travail.attente = "Tuliprox utilise le fournisseur (probe_live activé ?)"
            elif self.occupe:
                travail.attente = "quelqu'un regarde la TV"
            else:
                travail.attente = f"reprise dans {int(attente // 60) + 1} min (visionnage récent)"
            time.sleep(3)

    def _comptes_pour(self, entree, genre):
        comptes = self.comptes.get(entree) or []
        if genre == "controle" and len(comptes) > 1:
            return comptes[-1:]          # le compte de secours : Tuliprox utilise le principal en premier
        return comptes

    # == travaux =================================================================================================
    def _membres_ordonnes(self, groupes, nuit):
        """Chaînes prioritaires d'abord, puis dans l'ordre de la liste (001, 002…), sources dans l'ordre actuel."""
        prio = self.reglages.chaines_prioritaires_liste()
        maintenant = time.time()
        vus, taches = set(), []
        for i, g in enumerate(groupes):
            favori = any(p in g["nom"].lower() for p in prio)
            for j, mb in enumerate(g["membres"]):
                cle = (mb["entree"], mb["stream_id"])
                if cle in vus:
                    continue
                vus.add(cle)
                dernier_complet = self._dernier_test_complet(cle)
                if nuit and dernier_complet and maintenant - dernier_complet < DELAI_MIN_ENTRE_NUITS_H * 3600:
                    continue
                taches.append((0 if favori else 1, i, j, mb))
        taches.sort(key=lambda t: t[:3])
        return [t[3] for t in taches]

    def _dernier_test_complet(self, cle):
        if not hasattr(self, "_derniers_complets") or self._derniers_complets[0] < time.time() - 60:
            lignes = self.base._ex("SELECT entree, stream_id, MAX(ts) FROM tests WHERE genre='complet' GROUP BY 1, 2")
            self._derniers_complets = (time.time(), {(e, s): ts for e, s, ts in lignes})
        return self._derniers_complets[1].get(cle)

    def empreinte(self):
        """Ce qui, s'il change, rend les tests d'une analyse interrompue inutilisables : la façon de mesurer, la cible,
        les comptes et leurs serveurs."""
        comptes = sorted((c.entree, c.utilisateur, serveurs.normaliser(c.url)) for l in self.comptes.values() for c in l)
        return hashlib.sha1(json.dumps([METHODE, self.cx.cible, comptes]).encode()).hexdigest()[:12]

    def analyse_interrompue(self):
        """L'analyse complète laissée en plan (redémarrage, arrêt…) si elle peut reprendre, sinon None."""
        en_cours = self.base.lire("analyse_en_cours")
        if not en_cours or en_cours.get("empreinte") != self.empreinte() or \
                time.time() - en_cours.get("debut", 0) > REPRISE_MAX_J * 86400:
            return None
        membres = self._membres_ordonnes(self.groupes, False)
        faits = sum(1 for mb in membres if (self._dernier_test_complet((mb["entree"], mb["stream_id"])) or 0)
                    >= en_cours["debut"])
        return dict(en_cours, faits=faits, total=len(membres))

    def _analyse_complete(self, genre_travail, groupes, nuit=False, echeance=None, reprendre=False):
        membres = self._membres_ordonnes(groupes, nuit)
        libelle = {"nuit": "Analyse de nuit", "complet": "Analyse complète", "chaine": f"Analyse de {groupes[0]['nom']}"
                   if groupes else "Analyse"}[genre_travail]
        total, deja = len(membres), 0
        if genre_travail == "complet":
            en_cours, precedente = self.analyse_interrompue() if reprendre else None, self.base.lire("analyse_en_cours")
            if en_cours:
                self._derniers_complets = (0, {})
                membres = [mb for mb in membres if (self._dernier_test_complet((mb["entree"], mb["stream_id"])) or 0)
                           < en_cours["debut"]]
                deja = total - len(membres)
                self.base.ecrire("analyse_en_cours", dict(en_cours, arretee=False, faits=None, total=None))
                log.info("Reprise de l'analyse complète du %s : %d/%d sources déjà faites",
                         dt.datetime.fromtimestamp(en_cours["debut"]).strftime("%d/%m %H:%M"), deja, total)
            else:
                if reprendre and precedente:
                    log.info("Analyse précédente non reprise (mesure, comptes ou serveurs changés, ou trop ancienne)")
                self.base.ecrire("analyse_en_cours", {"empreinte": self.empreinte(), "debut": time.time(),
                                                      "arretee": False})
        travail = Travail(genre_travail, libelle, total)
        travail.fait = deja
        if not membres:
            log.info("%s : rien à tester", libelle)
            if genre_travail == "complet":
                self.base.ecrire("analyse_en_cours", None)
            return True
        par_entree = collections.defaultdict(collections.deque)
        for mb in membres:
            par_entree[mb["entree"]].append(mb)
        sans_compte = [e for e in par_entree if not self.comptes.get(e)]
        for e in sans_compte:
            log.warning("Aucun compte fournisseur pour l'entrée %s (source.yml) : %d sources ignorées", e,
                        len(par_entree.pop(e)))
        with self._verrou:
            self.travail = travail
        log.info("%s : %d sources à tester", libelle, len(membres))
        verrou = threading.Lock()
        un_a_la_fois = threading.Lock() if not self.reglages.comptes_en_parallele else None

        def ouvrier(compte):
            file = par_entree[compte.entree]
            while True:
                if not self._attendre_libre(travail, echeance):
                    return
                with verrou:
                    if not file:
                        return
                    mb = file.popleft()
                travail.en_cours[compte.nom] = {"compte": compte.nom, "source": mb["titre"], "depuis": time.time()}
                try:
                    if un_a_la_fois:
                        with un_a_la_fois:
                            note = self._tester(travail, compte, mb, "complet")
                    else:
                        note = self._tester(travail, compte, mb, "complet")
                except Exception:          # une source ne doit pas arrêter l'analyse
                    log.exception("Erreur pendant le test de %s", mb["titre"])
                    note = 0
                finally:
                    travail.en_cours.pop(compte.nom, None)
                if note is None:
                    with verrou:
                        file.appendleft(mb)
                else:
                    with verrou:
                        travail.fait += 1
                time.sleep(PAUSE_ENTRE_TESTS_S)

        fils = [threading.Thread(target=ouvrier, args=(c,), daemon=True)
                for e in par_entree for c in self._comptes_pour(e, "complet")]
        for f in fils:
            f.start()
        dernier_envoi = time.time()
        while any(f.is_alive() for f in fils):
            time.sleep(2)
            if self.reglages.application_auto and time.time() - dernier_envoi > ENVOI_PENDANT_ANALYSE_S:
                self.appliquer_si_besoin()
                dernier_envoi = time.time()
        termine = travail.fait >= travail.total
        with self._verrou:
            self.travail = None
        if genre_travail == "complet":
            en_cours = self.base.lire("analyse_en_cours")
            if termine:
                self.base.ecrire("analyse_en_cours", None)
            elif en_cours and travail.stop.is_set():
                self.base.ecrire("analyse_en_cours", dict(en_cours, arretee=True))   # pas de reprise automatique
        log.info("%s %s : %d/%d sources testées", libelle, "terminée" if termine else "arrêtée", travail.fait,
                 travail.total)
        return termine

    def _controle_rapide(self, groupes):
        prio = self.reglages.chaines_prioritaires_liste()
        groupes = sorted(groupes, key=lambda g: (0 if any(p in g["nom"].lower() for p in prio) else 1, g["nom"]))
        travail = Travail("controle", "Contrôle rapide", len(groupes))
        with self._verrou:
            self.travail = travail
        log.info("Contrôle rapide : 1re source de %d chaînes", len(groupes))
        changements = 0
        for g in groupes:
            deja = set()
            for _essai in range(3):
                ordre = self.classement().get(g["cle"]) or []
                premiere = next((s for s in ordre if (s["entree"], s["stream_id"]) not in deja), None)
                if premiere is None:
                    break
                comptes = self._comptes_pour(premiere["entree"], "controle")
                if not comptes:
                    break
                note = None
                while note is None:
                    if not self._attendre_libre(travail):
                        break
                    travail.en_cours[comptes[0].nom] = {"compte": comptes[0].nom, "source": premiere["titre"],
                                                         "depuis": time.time()}
                    try:
                        note = self._tester(travail, comptes[0], premiere, "controle")
                    except Exception:
                        log.exception("Erreur pendant le contrôle de %s", premiere["titre"])
                        note = 0
                    finally:
                        travail.en_cours.pop(comptes[0].nom, None)
                    time.sleep(PAUSE_ENTRE_TESTS_S)
                if travail.stop.is_set():
                    break
                deja.add((premiere["entree"], premiere["stream_id"]))
                if note and note >= 0.99:
                    break
                changements += 1
                log.warning("%s : la 1re source ne démarre pas, essai de la suivante", g["nom"])
            if travail.stop.is_set():
                break
            travail.fait += 1
        termine = travail.fait >= travail.total
        with self._verrou:
            self.travail = None
        self.base.ecrire("dernier_controle", time.time())
        log.info("Contrôle rapide %s : %d chaînes, %d remplacement(s) de 1re source", "terminé" if termine else "arrêté",
                 travail.fait, changements)
        return termine

    # == comparaison des serveurs (URL) de chaque compte ========================================================
    def _comptes_a_comparer(self):
        """Chaque compte de Tuliprox, avec son URL actuelle puis toutes les URL des réglages : les serveurs d'un même
        fournisseur sont souvent interchangeables, ceux qui refusent un compte sont écartés pour lui."""
        liste = serveurs.lire_urls(self.reglages.serveurs)
        sortie, vus = [], set()
        for comptes in self.comptes.values():
            for c in comptes:
                if c.utilisateur in vus:
                    continue
                vus.add(c.utilisateur)
                actuelle = serveurs.normaliser(c.url)
                urls = [actuelle] + [u for u in liste if u != actuelle]
                sortie.append({"utilisateur": c.utilisateur, "mot_de_passe": c.mot_de_passe, "urls": urls,
                               "actuelle": actuelle, "nom": c.nom, "entree": c.entree})
        return sortie

    def _comparer_serveurs(self, automatique=False):
        r = self.reglages
        comptes = self._comptes_a_comparer()
        if not comptes:
            log.warning("Comparaison des serveurs : aucune URL dans les réglages (section Serveurs)")
            return None
        groupes = [g for g in self.groupes if g["membres"]]
        ordre = self.classement()
        echantillon = random.sample(groupes, min(r.serveurs_chaines_completes, len(groupes)))
        sources = []
        for g in echantillon:                     # chaque chaîne tirée au hasard, avec toutes ses sources
            for src in ordre.get(g["cle"]) or []:
                sources.append({"chaine": g["nom"], "titre": src["titre"], "provider_id": src["provider_id"]})
        total = sum(len(c["urls"]) for c in comptes) * (1 + len(sources))
        travail = Travail("serveurs", "Comparaison des serveurs", total)
        with self._verrou:
            self.travail = travail
        log.info("Comparaison des serveurs : %d compte(s), %d URL, %s au hasard (%d sources)", len(comptes),
                 sum(len(c["urls"]) for c in comptes), ", ".join(g["nom"] for g in echantillon), len(sources))
        resultats = []

        def comparer(c):
            res = {"utilisateur": c["utilisateur"], "nom": c["nom"], "entree": c["entree"], "actuelle": c["actuelle"],
                   "urls": []}
            resultats.append(res)
            # 1. l'URL répond-elle et accepte-t-elle le compte ?  2. « ping » des URL qui marchent
            for url in c["urls"]:
                if not self.garde.attendre(c["utilisateur"], travail):
                    return
                info = serveurs.connexion(url, c["utilisateur"], c["mot_de_passe"])
                if info.get("ok") or info.get("http"):     # un serveur qui refuse ce compte n'est pas un signal
                    self.garde.signaler(c["utilisateur"], 0 if info.get("ok") or info.get("refuse") else info["http"])
                ligne = {"url": url, "connexion": info, "tests": []}
                if info.get("ok"):
                    ligne["latence_ms"] = serveurs.latence(url, c["utilisateur"], c["mot_de_passe"],
                                                           avant=lambda: self.garde.attendre(c["utilisateur"], travail))
                    log.info("%s sur %s : connexion OK, %s ms", c["nom"], url, ligne["latence_ms"])
                else:
                    (log.info if info.get("refuse") else log.warning)("%s sur %s : %s", c["nom"], url, info.get("erreur"))
                    travail.fait += len(sources)
                res["urls"].append(ligne)
                travail.fait += 1
            # 3. quelques chaînes au hasard sur chaque URL qui marche, à tour de rôle
            for src in sources:
                for ligne in res["urls"]:
                    if not ligne["connexion"].get("ok"):
                        continue
                    note = None
                    while note is None:
                        if not self._attendre_libre(travail):
                            return
                        compte = Compte(c["entree"] or "-", c["utilisateur"], ligne["url"], c["utilisateur"],
                                        c["mot_de_passe"], 0)
                        travail.en_cours[c["utilisateur"]] = {"compte": c["utilisateur"],
                                                              "source": f"{src['titre']} @ {ligne['url']}",
                                                              "depuis": time.time()}
                        try:
                            if not self.garde.attendre(c["utilisateur"], travail):
                                return
                            m = mesurer(compte.url_flux(src["provider_id"]), observation_s=r.controle_s,
                                        rafale_max_s=30, demarrage_max_s=r.demarrage_max_s,
                                        sans_donnees_s=r.sans_donnees_s, arreter=_Coupure(self, travail))
                            if not m.interrompue:
                                self.garde.signaler(c["utilisateur"], m.http, m.erreur)
                            note, verdict = noter(m, r.vitesse_min)
                        except Exception as e:      # une URL bizarre ne doit pas arrêter la comparaison
                            log.exception("Erreur pendant le test de %s", ligne["url"])
                            m, note, verdict = Mesure(), 0.0, f"erreur : {e}"
                        finally:
                            travail.en_cours.pop(c["utilisateur"], None)
                        time.sleep(PAUSE_ENTRE_TESTS_S)
                    ligne["tests"].append({"chaine": f"{src['chaine']} · {src['titre']}", "note": note, "verdict": verdict,
                                           "vitesse": m.vitesse_moy, "demarrage": m.demarrage_s})
                    log.info("serveur %s · %s : %s", ligne["url"], src["titre"], verdict)
                    travail.fait += 1

        fils = [threading.Thread(target=comparer, args=(c,), daemon=True) for c in comptes]
        for f in fils:
            f.start()
        for f in fils:
            f.join()
        arrete = travail.stop.is_set()
        with self._verrou:
            self.travail = None
        if arrete:
            log.info("Comparaison des serveurs arrêtée")
            return None

        # 4. bilan et choix
        changements = {}
        for res in resultats:
            for ligne in res["urls"]:
                notes = [t["note"] for t in ligne["tests"]]
                vit = [t["vitesse"] for t in ligne["tests"] if t["vitesse"]]
                dem = [t["demarrage"] for t in ligne["tests"] if t["demarrage"]]
                ligne["note"] = round(sum(notes) / len(notes), 3) if notes else None
                ligne["vitesse"] = round(sum(vit) / len(vit), 2) if vit else None
                ligne["demarrage"] = round(sum(dem) / len(dem), 1) if dem else None
            valides = [l for l in res["urls"] if l["connexion"].get("ok") and l["note"] is not None]
            valides.sort(key=lambda l: (-l["note"], -(l["vitesse"] or 0), l["latence_ms"] or 9999))
            meilleure = valides[0] if valides else None
            res["meilleure"] = meilleure["url"] if meilleure else None
            actuelle = next((l for l in res["urls"] if l["url"] == res["actuelle"]), None)
            if not res["actuelle"]:
                res["decision"] = "compte non utilisé par Tuliprox"
            elif not meilleure:
                res["decision"] = "aucune URL n'a fonctionné : rien n'est changé"
            elif meilleure["url"] == res["actuelle"]:
                res["decision"] = "l'URL actuelle est la meilleure"
            else:
                gain = meilleure["note"] - ((actuelle or {}).get("note") or 0)
                panne = not (actuelle and actuelle["connexion"].get("ok"))
                if panne or gain * 100 >= r.serveurs_ecart:
                    res["decision"] = (f"changer pour {meilleure['url']} (" +
                                       ("l'actuelle ne répond pas" if panne else f"+{round(gain * 100)} points") + ")")
                    changements[res["utilisateur"]] = meilleure["url"]
                else:
                    res["decision"] = f"{meilleure['url']} un peu meilleure (+{round(gain * 100)} pts), pas assez pour changer"
            log.info("Serveurs de %s : %s", res["nom"] or res["utilisateur"], res["decision"])
        bilan = {"ts": time.time(), "automatique": automatique, "comptes": resultats, "chaines": [s["chaine"] for s in sources],
                 "application": None}
        if changements:
            bilan["application"] = self._appliquer_serveurs(changements, auto=r.serveurs_appliquer)
            if (bilan["application"] or {}).get("changements"):
                for res in resultats:
                    if res["utilisateur"] in changements:
                        res["decision"] = res["decision"].replace("changer pour", "passé sur", 1)
        self.base.ecrire("serveurs", bilan)
        self.base.ecrire("derniere_comparaison", time.time())
        return bilan

    def _appliquer_serveurs(self, changements, auto):
        if not auto:
            return {"ok": False, "message": "changement proposé, non appliqué (application automatique désactivée)"}
        try:
            copie = serveurs.modifier_source_yml(self.cx.source_yml, changements)
        except (OSError, ValueError) as e:
            msg = f"source.yml non modifié : {e}"
            if isinstance(e, OSError) and e.errno in (30, 13):
                msg += " (le fichier est monté en lecture seule : retirez « :ro » du volume)"
            log.error("%s", msg)
            return {"ok": False, "message": msg}
        log.warning("source.yml modifié (%s), sauvegarde : %s", ", ".join(f"{u} → {url}" for u, url in changements.items()),
                    copie)
        travail = Travail("serveurs", "Redémarrage de Tuliprox", 1)
        with self._verrou:
            self.travail = travail
        try:
            self._attendre_libre(travail)          # jamais pendant un visionnage
            ok, msg = serveurs.redemarrer_tuliprox()
        finally:
            with self._verrou:
                self.travail = None
        if not ok:
            msg = f"source.yml modifié, mais {msg} : redémarrez Tuliprox vous-même"
            log.warning("%s", msg)
            self._recharger_comptes()
            return {"ok": False, "message": msg, "sauvegarde": copie, "changements": changements}
        log.info("%s ; attente du retour de Tuliprox…", msg)
        time.sleep(15)
        for _ in range(60):                         # jusqu'à 5 min : mise à jour des listes au démarrage
            if self.charger_groupes():
                break
            time.sleep(5)
        self._recharger_comptes()
        self.base.vider()                          # les scores mesurés sur l'ancien serveur ne valent plus
        self.invalider()
        return {"ok": True, "message": f"source.yml mis à jour et Tuliprox redémarré ; historique remis à zéro",
                "sauvegarde": copie, "changements": changements}

    def _recharger_comptes(self):
        try:
            self.comptes = lire_comptes(self.cx.source_yml, self.cx.comptes_json)
        except (OSError, ValueError, KeyError) as e:
            log.error("Relecture des comptes impossible : %s", e)

    # == pannes vues par Tuliprox ================================================================================
    def synchroniser_sante(self, force=False):
        if not self.reglages.incidents_reels and not force:
            return
        if not force and not self._activite_depuis_sync and self._sante_precedente is not None:
            return
        self._activite_depuis_sync = False
        etat = {}
        for g in list(self.groupes):
            if g.get("vid") is None:
                continue
            try:
                sante = self.tp.sante(g["vid"])
            except ErreurTuliprox as e:
                if e.statut == 404:
                    continue
                log.debug("santé %s : %s", g["nom"], e)
                return
            for m in sante.get("members", []):
                ref = m.get("member_ref") or {}
                etat[(ref.get("input"), str(ref.get("stream_id")))] = (int(m.get("failure_streak") or 0),
                                                                       m.get("circuit") or "", m.get("title", ""))
        nouveaux = 0
        if self._sante_precedente is not None:
            for cle, (serie, circuit, titre) in etat.items():
                avant = self._sante_precedente.get(cle, (0, "", ""))
                if serie > avant[0] or (circuit == "open" and avant[1] != "open"):
                    detail = (f"panne pendant un visionnage (série de {serie})" if serie > avant[0]
                              else "mise en pause par Tuliprox")
                    self.base.ajouter_incident(cle[0], cle[1], detail)
                    log.warning("Panne réelle : %s — %s", titre, detail)
                    nouveaux += 1
        self._sante_precedente = etat
        self._derniere_sync = time.time()
        if nouveaux:
            self.invalider()

    # == envoi de l'ordre à Tuliprox =============================================================================
    def appliquer_si_besoin(self, force=False):
        if not force and (not self._a_appliquer or not self.reglages.application_auto or self.occupe):
            return None
        return self.appliquer()

    def _nouvelles_corrections(self, actuelles):
        ordre = self.classement()
        neuves = copy.deepcopy(actuelles) if actuelles else {"target": self.cx.cible}
        neuves["target"] = self.cx.cible
        auto = {c["auto_key"]: c for c in neuves.get("auto_overrides", [])}
        manuels = {m["id"]: m for m in neuves.get("groups", [])}
        ignores = 0
        for g in self.groupes:
            sources = ordre.get(g["cle"])
            if not sources:
                continue
            refs = [{"input": s["entree"], "stream_id": s["stream_id"]} for s in sources]
            if g["origine"] == "Manual":
                mg = manuels.get(g["cle"])
                if mg is None or not all(set(x) <= {"input", "stream_id"} and x.get("stream_id")
                                         for x in mg.get("members", [])):
                    ignores += 1
                    continue
                connus = {(x["input"], str(x["stream_id"])) for x in mg["members"]}
                mg["members"] = [r for r in refs if (r["input"], r["stream_id"]) in connus]
                mg["policy"] = "priority"
            else:
                entree = auto.get(g["cle"])
                if entree is None:
                    entree = {"auto_key": g["cle"]}
                    neuves.setdefault("auto_overrides", []).append(entree)
                    auto[g["cle"]] = entree
                entree["policy"] = "priority"
                entree["order"] = refs
        if ignores:
            log.info("%d groupe(s) manuel(s) à sélecteurs laissé(s) tel(s) quel(s)", ignores)
        return neuves

    def appliquer(self):
        if not self.groupes:
            return {"ok": False, "message": "liste des chaînes pas encore chargée"}
        with self._verrou:
            self._a_appliquer = False
        for essai in range(2):
            try:
                actuel = self.tp.corrections()
                etag, actuelles = actuel.get("etag"), actuel.get("overrides") or {}
                sauvegarde = os.path.join(DONNEES, "sauvegarde-ordre-avant-scanner.json")
                if not os.path.exists(sauvegarde):
                    with open(sauvegarde, "w", encoding="utf-8") as f:
                        json.dump(actuel, f, ensure_ascii=False, indent=2)
                neuves = self._nouvelles_corrections(actuelles)
                if neuves == actuelles:
                    resultat = {"ok": True, "message": "ordre déjà à jour dans Tuliprox", "ts": time.time()}
                    break
                rep = self.tp.enregistrer_corrections(etag, neuves) or {}
                if not rep.get("hot_applied"):
                    try:
                        self.tp.mise_a_jour_cible()
                        msg = "ordre enregistré ; mise à jour de la liste lancée dans Tuliprox"
                    except ErreurTuliprox as e:
                        msg = f"ordre enregistré, mais la mise à jour de la liste a échoué : {e}"
                else:
                    msg = "ordre appliqué dans Tuliprox (sans redémarrage)"
                resultat = {"ok": True, "message": msg, "ts": time.time()}
                log.info("%s", msg)
                break
            except ErreurTuliprox as e:
                if e.statut == 409 and essai == 0:
                    continue
                detail = e.corps if isinstance(e.corps, (list, dict)) else str(e)
                resultat = {"ok": False, "message": f"Tuliprox a refusé l'ordre : {json.dumps(detail, ensure_ascii=False)[:400]}",
                            "ts": time.time()}
                log.error("%s", resultat["message"])
                with self._verrou:
                    self._a_appliquer = True
                break
        self.derniere_application = resultat
        self.base.ecrire("derniere_application", resultat)
        return resultat

    # == planning ================================================================================================
    def _nuit(self, maintenant=None):
        """(dans la plage de nuit ?, identifiant de la nuit, échéance en timestamp)."""
        maintenant = maintenant or dt.datetime.now()
        h1, m1 = map(int, self.reglages.nuit_debut.split(":"))
        h2, m2 = map(int, self.reglages.nuit_fin.split(":"))
        debut = maintenant.replace(hour=h1, minute=m1, second=0, microsecond=0)
        fin = maintenant.replace(hour=h2, minute=m2, second=0, microsecond=0)
        if fin <= debut:                         # la plage passe minuit
            if maintenant < fin:
                debut -= dt.timedelta(days=1)
            else:
                fin += dt.timedelta(days=1)
        dedans = debut <= maintenant < fin
        return dedans, debut.date().isoformat(), fin.timestamp()

    def prochaines_echeances(self):
        maintenant = dt.datetime.now()
        dedans, _id, _fin = self._nuit(maintenant)
        h1, m1 = map(int, self.reglages.nuit_debut.split(":"))
        prochaine_nuit = maintenant.replace(hour=h1, minute=m1, second=0, microsecond=0)
        if prochaine_nuit <= maintenant:
            prochaine_nuit += dt.timedelta(days=1)
        dernier = max(self.base.lire("dernier_controle", 0) or 0, self.base.lire("dernier_complet", 0) or 0)
        controle = dernier + self.reglages.controle_intervalle_h * 3600
        return {"nuit": prochaine_nuit.timestamp() if self.reglages.analyse_nuit else None,
                "nuit_en_cours": dedans,
                "controle": max(controle, time.time()) if self.reglages.controle_jour else None}

    def demander(self, genre, cle=None):
        if genre == "stop":
            self.demandes.clear()
            t = self.travail
            if t:
                t.stop.set()
                log.info("Arrêt demandé")
            return "arrêt demandé" if t else "rien en cours"
        if genre in ("recommencer", "reinitialiser"):
            self.demandes.clear()
            t = self.travail
            if t:
                t.stop.set()
            if genre == "reinitialiser":
                self.demandes.append(("reinitialiser", None))
            self.demandes.append(("complet", "neuf"))
            log.info("%s demandée", "Réinitialisation" if genre == "reinitialiser" else "Nouvelle analyse depuis le début")
            return ("historique effacé, nouvelle analyse complète lancée" if genre == "reinitialiser"
                    else "l'analyse repart depuis le début")
        if genre == "lever_pause":
            leves = self.garde.lever()
            return "pause levée : " + ", ".join(leves) if leves else "aucun compte en pause"
        if genre == "appliquer":
            return self.appliquer()["message"]
        if genre == "actualiser":
            return "liste rechargée" if self.charger_groupes() else self.groupes_erreur
        if genre == "serveurs" and not serveurs.lire_urls(self.reglages.serveurs):
            return "ajoutez d'abord les URL du fournisseur dans Réglages › Serveurs"
        if genre == "chaine" and not any(g["cle"] == cle for g in self.groupes):
            return "chaîne inconnue"
        self.demandes.append((genre, cle))
        return "ajouté à la file" if self.travail else "démarré"

    def planifier(self):
        while True:
            try:
                self._tour()
            except Exception:
                log.exception("Erreur du planificateur")
                time.sleep(30)
            time.sleep(5)

    def _tour(self):
        if time.time() - self.groupes_ts > REFRAICHIR_GROUPES_S or not self.groupes:
            if not self.charger_groupes():
                time.sleep(25)
                return
        if time.time() - self._derniere_sync > 900 or (self._activite_depuis_sync and not self.occupe):
            self.synchroniser_sante()
        self.appliquer_si_besoin()

        if self.demandes:
            genre, cle = self.demandes.popleft()
            if genre == "reinitialiser":
                self.base.vider()
                self._derniers_complets = (0, {})
                self.invalider()
                log.warning("Historique des tests effacé : tous les scores repartent de zéro")
                return
            if genre == "complet":
                if self._analyse_complete("complet", self.groupes, reprendre=cle != "neuf"):
                    self.base.ecrire("dernier_complet", time.time())
            elif genre == "controle":
                self._controle_rapide(self.groupes)
            elif genre == "serveurs":
                bilan = self._comparer_serveurs()
                # URL changée : analyse complète neuve ; sinon on reprend celle qui avait été interrompue, s'il y en a une
                if bilan and ((bilan.get("application") or {}).get("changements") or self.analyse_interrompue()):
                    self.demandes.append(("complet", None))    # puis analyse complète avec les meilleures URL
            elif genre == "chaine":
                self._analyse_complete("chaine", [g for g in self.groupes if g["cle"] == cle])
            self.appliquer_si_besoin()
            return

        r = self.reglages
        dedans, id_nuit, fin_nuit = self._nuit()
        if r.analyse_nuit and dedans and self.base.lire("nuit_faite") != id_nuit:
            if r.serveurs_auto_jours and serveurs.lire_urls(r.serveurs) and \
                    time.time() - (self.base.lire("derniere_comparaison", 0) or 0) > r.serveurs_auto_jours * 86400:
                self._comparer_serveurs(automatique=True)
            if self._analyse_complete("nuit", self.groupes, nuit=True, echeance=fin_nuit):
                self.base.ecrire("dernier_complet", time.time())
                self.base.ecrire("nuit_faite", id_nuit)
            elif time.time() >= fin_nuit:
                self.base.ecrire("nuit_faite", id_nuit)
            self.appliquer_si_besoin()
            return
        if not getattr(self, "_demarrage_fait", False):
            self._demarrage_fait = True
            interrompue = self.analyse_interrompue()
            if interrompue and not interrompue.get("arretee"):
                log.info("Analyse complète interrompue (%d/%d) : elle reprend là où elle s'était arrêtée",
                         interrompue["faits"], interrompue["total"])
                self.demandes.append(("complet", None))
                return
            if r.analyse_au_demarrage and time.time() - (self.base.lire("dernier_complet", 0) or 0) > 86400:
                log.info("Analyse au démarrage (dernière analyse complète il y a plus de 24 h)")
                self.demandes.append(("complet", None))
                return
        echeances = self.prochaines_echeances()
        if r.controle_jour and not dedans and echeances["controle"] and time.time() >= echeances["controle"] - 1:
            self._controle_rapide(self.groupes)
            self.appliquer_si_besoin()
