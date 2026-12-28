"""Le moteur : planification, tests en arrière-plan, classement et envoi de l'ordre à Tuliprox."""
import collections
import copy
import datetime as dt
import hashlib
import json
import logging
import os
import random
import re
import threading
import time
from types import SimpleNamespace

from . import classement, comparaison, essais, masquage, serveurs
from .garde import Garde
from .notifications import Notifications, esc
from . import sources_gratuites
from .fournisseur import Compte, lire_comptes, lire_listes
from .mesure import METHODE, Mesure, mesurer, note_lente, noter
from .reglages import DONNEES
from .tuliprox import ErreurTuliprox
from .visionnage import Visionnage

log = logging.getLogger("moteur")

POIDS_COMPLET = 1.0
POIDS_CONTROLE_OK = 0.3       # un contrôle réussi prouve seulement que la source démarre
POIDS_CONTROLE_ECHEC = 1.0
PAUSE_ENTRE_TESTS_S = 2.0     # le fournisseur libère la connexion
NOTE_APRES_2E_ESSAI = 0.9     # Tuliprox réessaie aussi : le spectateur attend juste quelques secondes de plus
ENVOI_PENDANT_ANALYSE_S = 120  # pendant une analyse, l'ordre est envoyé à Tuliprox au plus toutes les 2 min
REFRAICHIR_GROUPES_S = 1800
DELAI_MIN_ENTRE_NUITS_H = 12
REPRISE_MAX_J = 3
REPARATION_MIN_ENTRE_MIN = 30   # une même chaîne n'est pas réparée plus d'une fois par demi-heure
TULIPROX_ALERTE_S = 300         # Tuliprox injoignable depuis 5 min : notification
INFOS_COMPTES_S = 6 * 3600      # date d'expiration des comptes relue toutes les 6 h             # une analyse interrompue depuis plus longtemps repart de zéro  # la nuit suivante ne reteste pas ce qui l'a été depuis moins de 12 h


class Travail:
    def __init__(self, genre, libelle, total, estime_s=None):
        self.genre, self.libelle, self.total = genre, libelle, total
        self.fait = 0
        self.fait_depart = 0          # déjà fait au démarrage (reprise) : ne compte pas dans la vitesse
        self.estime_s = estime_s      # durée estimée d'un élément, tant qu'on n'a pas mesuré
        self.debut = time.time()
        # Horloge « active » : ne tourne pas quand tous les ouvriers attendent (TV regardée, pause de sécurité),
        # sinon le temps restant gonflerait pendant les attentes.
        self.ouvriers = 1
        self._en_attente = 0
        self._actif_s = 0.0
        self._horloge_ts = self.debut
        self._horloge = threading.Lock()
        self.en_cours = {}
        self.attente = None
        self.phase = None
        self.live = None              # détail en direct (comparaison des serveurs)
        self.reprise_min = None       # délai sans spectateur avant de tester (None = réglage général)
        self.preemptible = False      # une réparation urgente peut interrompre ce travail
        self.force = False            # test demandé à la main « quand même » : on n'attend pas que la TV soit libre
        self.stop = threading.Event()

    def _avancer(self):
        maintenant = time.time()
        if self._en_attente < max(1, self.ouvriers):
            self._actif_s += maintenant - self._horloge_ts
        self._horloge_ts = maintenant

    def attente_debut(self):
        with self._horloge:
            self._avancer()
            self._en_attente += 1

    def attente_fin(self):
        with self._horloge:
            self._avancer()
            self._en_attente = max(0, self._en_attente - 1)

    def ouvrier_fini(self):
        with self._horloge:
            self._avancer()
            self.ouvriers = max(1, self.ouvriers - 1)

    def en_pause(self):
        return self._en_attente >= max(1, self.ouvriers)

    def actif_s(self):
        with self._horloge:
            self._avancer()
            return self._actif_s

    def reste_s(self):
        restants = self.total - self.fait
        if restants <= 0:
            return 0
        faits = self.fait - self.fait_depart
        actif = self.actif_s()
        estime = restants * self.estime_s if self.estime_s else None
        if faits >= 2 and actif > 30:
            mesure = restants * actif / faits
            if estime is None or faits >= 6:
                return mesure
            poids = faits / 6                    # passage en douceur de l'estimation à la mesure
            return poids * mesure + (1 - poids) * estime
        return estime

    def public(self):
        reste = self.reste_s()
        return {"genre": self.genre, "libelle": self.libelle, "total": self.total, "fait": self.fait,
                "debut": self.debut, "en_cours": list(self.en_cours.values()), "attente": self.attente,
                "phase": self.phase, "reste_s": round(reste) if reste is not None else None,
                "en_pause": self.en_pause(), "live": self._direct()}

    def _direct(self):
        if not callable(self.live):
            return self.live
        try:
            return self.live()
        except (RuntimeError, ValueError):      # liste modifiée pendant la lecture : on réessaiera au rafraîchissement
            return None


class _Coupure:
    """Drapeau passé à la mesure : vrai si on arrête le travail ou si quelqu'un se met à regarder."""
    def __init__(self, moteur, travail):
        self.moteur, self.travail = moteur, travail

    def is_set(self):
        return self.travail.stop.is_set() or (self.moteur.occupe and not self.travail.force)


class Moteur:
    def __init__(self, connexion, reglages, base, tuliprox, comptes, listes=None):
        self.cx, self.reglages, self.base, self.tp, self.comptes = connexion, reglages, base, tuliprox, comptes
        self.listes = listes or {}         # entrées M3U (iptv-org…) : chaque source est testée à sa propre adresse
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
        self._generation = 0               # change à chaque nouveau résultat : un classement calculé entre-temps est jeté
        self.garde = Garde(reglages)
        self.notif = Notifications(reglages, base)
        self.visionnage = Visionnage(reglages, base, self.notif)
        self.garde.sur_pause = lambda cle, minutes, raison: self.notif.envoyer(
            "pause", f"⏸️ <b>Pause de sécurité</b> pour {esc(cle)} : {minutes} min\n{esc(raison)}")
        self.urgences = collections.OrderedDict()     # chaînes à réparer : clé -> {ts, detail, titre}
        self.tests_immediats = collections.OrderedDict()  # « Tester » cliqué : clé -> forcer même si on regarde
        self._reparees = {}
        self.essais_comptes = {}           # entrée « essai_… » -> comptes avec lesquels tester ses flux
        self._essais_verrou = threading.Lock()
        self.version = None
        self._tuliprox_ko_depuis = None
        self._tuliprox_ko_notifie = False
        self._renoter_lentes()
        self._oublier_vitesses_v1()
        self._renommer_essais_v1()

    def _oublier_vitesses_v1(self):
        """Les premières versions sous-estimaient la vitesse des flux livrés par segments : ces verdicts sont oubliés."""
        if self.base.lire("mesure_v2"):
            return
        n = len(self.base._ex("SELECT id FROM tests WHERE verdict LIKE 'trop lente%' OR verdict LIKE '%gel(s)%'"))
        self.base._ex("DELETE FROM tests WHERE verdict LIKE 'trop lente%' OR verdict LIKE '%gel(s)%'")
        self.base.ecrire("mesure_v2", True)
        if n:
            log.info("%d test(s) « trop lente » ou « gel » de l'ancienne mesure oublié(s) : ils seront refaits", n)

    def _renommer_essais_v1(self):
        """Les essais s'appelaient « essai:x » : « essai_x », le nom de leur entrée dans Tuliprox, garde leur historique."""
        if self.base.lire("essais_v2"):
            return
        for table in ("tests", "incidents"):
            self.base._ex(f"UPDATE {table} SET entree='essai_' || substr(entree, 7) WHERE entree LIKE 'essai:%'")
        corr = self.base.lire("essais_correspondances", {}) or {}
        for c in corr.values():
            for membres in (c.get("membres") or {}).values():
                for m in membres:
                    m["entree"] = m["entree"].replace("essai:", "essai_", 1)
        self.base.ecrire("essais_correspondances", corr)
        self.base.ecrire("essais_v2", True)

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
            else:
                try:
                    self.visionnage.relever(spect, conn)
                except Exception:           # l'historique ne doit jamais arrêter la surveillance
                    log.exception("Historique des visionnages")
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
                                "provider_id": m.get("provider_id") or ref.get("stream_id"), "titre": m.get("title", ""),
                                "nom": m.get("name", "")})
            if membres:
                groupes.append({"cle": g["key"], "origine": g.get("origin"), "vid": g.get("group_vid"),
                                "epg": g.get("epg_channel_id") or "",
                                "nom": g.get("name") or g["key"], "theme": g.get("playlist_group") or "",
                                "logo": g.get("logo") or "", "membres": membres})
        groupes.sort(key=lambda g: g["nom"].lower())
        with self._verrou:
            self.groupes, self.groupes_ts, self.groupes_erreur = groupes, time.time(), None
            self._cache_classement = None
            self._generation += 1
        log.info("%d chaînes, %d sources chargées depuis Tuliprox (cible %s)", len(groupes),
                 sum(len(g["membres"]) for g in groupes), self.cx.cible)
        return True

    # == classement ==============================================================================================
    def classement(self):
        with self._verrou:
            if self._cache_classement is not None:
                return self._cache_classement
            groupes, generation = list(self.groupes), self._generation
        obs = self.base.observations(avec_incidents=self.reglages.incidents_reels)
        infos, derniers = self.base.dernieres_infos()
        incidents = self.base.nb_incidents(time.time() - 7 * 86400)
        res = {}
        for g in groupes:
            res[g["cle"]] = classement.classer_groupe(g["membres"], obs, infos, derniers, incidents, self.reglages)
        with self._verrou:
            if generation == self._generation:
                self._cache_classement = res
        return res

    def flux_fournisseur(self, entree):
        """Chaque chaîne de la cible vue chez un fournisseur : ses flux, notés comme sur la page Chaînes, et la
        place du meilleur d'entre eux dans le classement tous fournisseurs confondus (ce que lit Stremio)."""
        with self._verrou:
            groupes = list(self.groupes)
        virtuels = self._membres_virtuels(groupes, {essais.id_de(entree)}) if essais.est_essai(entree) else {}
        obs = self.base.observations(avec_incidents=self.reglages.incidents_reels)
        infos, derniers = self.base.dernieres_infos()
        incidents = self.base.nb_incidents(time.time() - 7 * 86400)
        cl = self.classement()
        sortie = []
        for g in groupes:
            membres = [m for m in g["membres"] if m["entree"] == entree] + list(virtuels.get(g["cle"], []))
            ligne = {"cle": g["cle"], "nom": g["nom"], "theme": g["theme"], "logo": g["logo"], "sources": []}
            if membres:
                ligne["sources"] = classement.classer_groupe(membres, obs, infos, derniers, incidents, self.reglages)
                ligne["fiabilite"] = round(classement.fiabilite_chaine(ligne["sources"]), 3)
            tous = cl.get(g["cle"], [])
            ligne["total"] = len(tous)
            if tous:
                ligne["premiere"] = {"entree": tous[0]["entree"], "titre": tous[0].get("titre")}
            for s in ligne["sources"]:
                rang = next((t["rang"] for t in tous if t["entree"] == s["entree"]
                             and str(t["stream_id"]) == str(s["stream_id"])), None)
                s["rang_global"] = rang
            rangs = [s["rang_global"] for s in ligne["sources"] if s.get("rang_global")]
            ligne["rang_global"] = min(rangs) if rangs else None
            sortie.append(ligne)
        return sortie

    def invalider(self):
        with self._verrou:
            self._cache_classement = None
            self._generation += 1
            self._a_appliquer = True

    # == mesure d'une source =====================================================================================
    def _tester(self, travail, compte, membre, genre):
        r = self.reglages
        controle = genre == "controle"
        url = compte.url_membre(membre)
        coupure = _Coupure(self, travail)
        # une source de liste M3U est sur son propre serveur : ni limiteur ni pause du fournisseur
        garde = None if compte.m3u else self.garde

        def mesure():
            if url is None:
                return Mesure(erreur="absente de la liste M3U de l'entrée")
            if garde and not garde.attendre(compte.utilisateur, travail, compte.entree):
                return Mesure(interrompue=True)
            m = mesurer(url, observation_s=r.controle_s if controle else r.observation_s,
                        rafale_max_s=3 if controle else 30, demarrage_max_s=r.demarrage_max_s,
                        sans_donnees_s=r.sans_donnees_s, arreter=coupure)
            if garde and not m.interrompue:
                garde.signaler(compte.utilisateur, m.http, m.erreur)
            return m

        m = mesure()
        note, verdict = noter(m, r.vitesse_min)
        if note is None:
            return None
        if m.erreur and url is not None:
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
        attend = False
        try:
            while True:
                if travail.stop.is_set():
                    return False
                if travail.force:
                    travail.attente = None
                    return True
                if echeance and time.time() >= echeance:
                    return False
                delai_min = travail.reprise_min if travail.reprise_min is not None else self.reglages.reprise_apres_min
                attente = delai_min * 60 - self.libre_depuis()
                if travail.preemptible and self._priorite_en_attente():
                    return True                     # l'ouvrier s'arrête pour laisser passer la réparation
                if not self.occupe and attente <= 0:
                    travail.attente = None
                    return True
                if not attend:
                    attend = True
                    travail.attente_debut()         # l'horloge du temps restant s'arrête pendant l'attente
                if self.tuliprox_erreur:
                    travail.attente = "Tuliprox injoignable"
                elif self.occupe and not self.spectateurs:
                    travail.attente = "Tuliprox utilise le fournisseur (probe_live activé ?)"
                elif self.occupe:
                    travail.attente = "quelqu'un regarde la TV"
                else:
                    travail.attente = f"reprise dans {int(attente // 60) + 1} min (visionnage récent)"
                time.sleep(3)
        finally:
            if attend:
                travail.attente_fin()

    def _comptes_pour(self, entree, genre):
        if essais.est_essai(entree) and not self.comptes.get(entree) and entree not in self.listes:
            return self.essais_comptes.get(entree) or []      # essai pas (encore) dans Tuliprox
        if entree in self.listes and not self.comptes.get(entree):
            return [self.listes[entree]]
        comptes = self.comptes.get(entree) or []
        if genre == "controle" and len(comptes) > 1:
            return comptes[-1:]          # le compte de secours : Tuliprox utilise le principal en premier
        return comptes

    # == travaux =================================================================================================
    def _membres_ordonnes(self, groupes, nuit, plus_anciens_d_abord=False):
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
        if plus_anciens_d_abord:       # une comparaison pas finie reprend la nuit suivante par ce qui attend le plus
            taches.sort(key=lambda t: (self._dernier_test_complet((t[3]["entree"], t[3]["stream_id"])) or 0,) + t[:3])
        else:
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
        comptes += sorted((l.entree, "m3u", l.url) for l in self.listes.values())
        return hashlib.sha1(json.dumps([METHODE, self.cx.cible, comptes]).encode()).hexdigest()[:12]

    def _entrees_sans_compte(self, groupes):
        """Entrées dont aucune source ne peut être testée : ni compte fournisseur, ni liste M3U."""
        return {e for e in {mb["entree"] for g in groupes for mb in g["membres"]} if not self._comptes_pour(e, "complet")}

    def analyse_interrompue(self):
        """L'analyse complète laissée en plan (redémarrage, arrêt…) si elle peut reprendre, sinon None."""
        en_cours = self.base.lire("analyse_en_cours")
        if not en_cours or en_cours.get("empreinte") != self.empreinte() or \
                time.time() - en_cours.get("debut", 0) > REPRISE_MAX_J * 86400:
            return None
        sans_compte = self._entrees_sans_compte(self.groupes)
        membres = [mb for mb in self._membres_ordonnes(self.groupes, False) if mb["entree"] not in sans_compte]
        faits = sum(1 for mb in membres if (self._dernier_test_complet((mb["entree"], mb["stream_id"])) or 0)
                    >= en_cours["debut"])
        return dict(en_cours, faits=faits, total=len(membres))

    def _analyse_complete(self, genre_travail, groupes, nuit=False, echeance=None, reprendre=False, libelle=None,
                          reprise_min=None, force=False, suite=None):
        """Teste toutes les sources des groupes. True si tout est fait, False si l'analyse s'est arrêtée avant la fin,
        None si aucune source n'a de compte. `suite` : comparaison des essais à reprendre (voir _comparer_essais)."""
        self._derniers_complets = (0, {})          # ce qui vient d'être testé ne doit pas l'être deux fois
        membres = self._membres_ordonnes(groupes, nuit, plus_anciens_d_abord=genre_travail == "essais")
        sans_compte = self._entrees_sans_compte(groupes)
        for e in sorted(sans_compte):
            log.warning("Aucun compte fournisseur ni liste M3U pour l'entrée %s (source.yml) : %d sources ignorées", e,
                        sum(1 for mb in membres if mb["entree"] == e))
        testables = [mb for mb in membres if mb["entree"] not in sans_compte]
        if sans_compte and not testables and len(sans_compte) == len({mb["entree"] for g in groupes for mb in g["membres"]}):
            log.warning("Aucune source ne peut être testée : vérifiez les comptes dans source.yml")
            if genre_travail == "complet":
                self.base.ecrire("analyse_en_cours", None)
            return None
        membres = testables
        libelle = libelle or {"nuit": "Analyse de nuit", "complet": "Analyse complète", "soir": "Test du soir",
                              "essais": "Comparaison des fournisseurs à l'essai",
                              "chaine": f"Analyse de {groupes[0]['nom']}" if groupes else "Analyse"}[genre_travail]
        total, deja = len(membres), 0
        if suite and suite.get("reprise"):
            membres = [mb for mb in membres
                       if (self._dernier_test_complet((mb["entree"], mb["stream_id"])) or 0) < suite["debut"]]
            deja = total - len(membres)
        if genre_travail == "complet":
            en_cours, precedente = self.analyse_interrompue() if reprendre else None, self.base.lire("analyse_en_cours")
            if en_cours:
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
        r = self.reglages
        nb_comptes = len({c.nom for e in {mb["entree"] for mb in membres} for c in self._comptes_pour(e, "complet")}) or 1
        travail = Travail(genre_travail, libelle, total,
                          estime_s=(r.observation_s + 12) / (nb_comptes if r.comptes_en_parallele else 1))
        travail.fait = travail.fait_depart = deja
        travail.reprise_min = reprise_min
        travail.force = force
        if not membres:
            log.info("%s : rien à tester", libelle)
            if genre_travail == "complet":
                self.base.ecrire("analyse_en_cours", None)
            return True
        par_entree = collections.defaultdict(collections.deque)
        for mb in membres:
            par_entree[mb["entree"]].append(mb)
        with self._verrou:
            self.travail = travail
        log.info("%s : %d sources à tester", libelle, len(membres))
        verrou = threading.Lock()
        genre_test = "soir" if genre_travail == "soir" else "complet"    # à part : la comparaison se fait la nuit
        un_a_la_fois = threading.Lock() if not self.reglages.comptes_en_parallele else None

        preemptible = genre_travail in ("complet", "nuit", "essais", "soir")
        travail.preemptible = preemptible

        def ouvrier(compte):
            file = par_entree[compte.entree]
            while True:
                if not self._attendre_libre(travail, echeance):
                    return
                if preemptible and self._priorite_en_attente():   # réparation ou test demandé : passe avant
                    return
                with verrou:
                    if not file:
                        return
                    mb = file.popleft()
                travail.en_cours[compte.nom] = {"compte": compte.nom, "source": mb["titre"], "depuis": time.time()}
                try:
                    if un_a_la_fois:
                        with un_a_la_fois:
                            note = self._tester(travail, compte, mb, genre_test)
                    else:
                        note = self._tester(travail, compte, mb, genre_test)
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

        def ouvrier_protege(compte):
            try:
                ouvrier(compte)
            finally:
                travail.ouvrier_fini()

        fils = [threading.Thread(target=ouvrier_protege, args=(c,), daemon=True)
                for e in par_entree for c in self._comptes_pour(e, "complet")]
        travail.ouvriers = len(fils)
        for f in fils:
            f.start()
        dernier_envoi = time.time()
        while any(f.is_alive() for f in fils):
            time.sleep(2)
            if self._activite_depuis_sync and not self.occupe:
                self.synchroniser_sante()        # une panne pendant le visionnage ? la réparer sans attendre la fin
            if self.reglages.application_auto and time.time() - dernier_envoi > ENVOI_PENDANT_ANALYSE_S:
                self.appliquer_si_besoin()
                self.maj_masquage()          # une chaîne masquée qui remarche revient sans attendre la fin
                dernier_envoi = time.time()
        termine = travail.fait >= travail.total
        with self._verrou:
            self.travail = None
        if not termine and preemptible and self._priorite_en_attente() and not travail.stop.is_set():
            noms = [u["nom"] for u in self.urgences.values()] + [self._nom(c) for c in self.tests_immediats]
            log.info("%s mise de côté pour %s ; elle reprendra ensuite", libelle, ", ".join(noms))
            if genre_travail == "complet":
                self.demandes.appendleft(("complet", None))
            elif genre_travail == "essais":
                self.demandes.appendleft(("essais", dict(suite or {}, reprise=True)))
            return False
        if genre_travail == "complet":
            en_cours = self.base.lire("analyse_en_cours")
            if termine:
                self.base.ecrire("analyse_en_cours", None)
            elif en_cours and travail.stop.is_set():
                self.base.ecrire("analyse_en_cours", dict(en_cours, arretee=True))   # pas de reprise automatique
        log.info("%s %s : %d/%d sources testées", libelle, ("terminé" if termine else "arrêté") + ("" if libelle.startswith("Test ") else "e"), travail.fait,
                 travail.total)
        return termine

    def _controle_rapide(self, groupes):
        prio = self.reglages.chaines_prioritaires_liste()
        groupes = sorted(groupes, key=lambda g: (0 if any(p in g["nom"].lower() for p in prio) else 1, g["nom"]))
        travail = Travail("controle", "Contrôle rapide", len(groupes))
        travail.preemptible = True
        with self._verrou:
            self.travail = travail
        log.info("Contrôle rapide : 1re source de %d chaînes", len(groupes))
        changements = 0
        for i, g in enumerate(groupes):
            note = 0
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
                    if not self._attendre_libre(travail) or self._priorite_en_attente():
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
                if travail.stop.is_set() or note is None:
                    break
                deja.add((premiere["entree"], premiere["stream_id"]))
                if note and note >= 0.99:
                    break
                changements += 1
                log.warning("%s : la 1re source ne démarre pas, essai de la suivante", g["nom"])
            if travail.stop.is_set():
                break
            if self._priorite_en_attente():
                # réparation ou « Tester » : passe avant, puis le contrôle reprend (à cette chaîne si elle n'est pas faite)
                reste = [x["cle"] for x in groupes[i + (note is not None):]]
                if reste:
                    self.demandes.appendleft(("controle", reste))
                    with self._verrou:
                        self.travail = None
                    log.info("Contrôle rapide mis de côté, encore %d chaînes ; il reprendra ensuite", len(reste))
                    return False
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
                ordre = [serveurs.normaliser(u) for u in c.serveurs] or [actuelle]
                urls = list(dict.fromkeys(ordre + liste))
                sortie.append({"utilisateur": c.utilisateur, "mot_de_passe": c.mot_de_passe, "urls": urls,
                               "actuelle": actuelle, "ordre_actuel": ordre, "nom": c.nom, "entree": c.entree})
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
        travail = Travail("serveurs", "Comparaison des serveurs", total,
                          estime_s=(r.controle_s + 8) / max(1, len(comptes)))
        with self._verrou:
            self.travail = travail
        log.info("Comparaison des serveurs : %d compte(s), %d URL, %s au hasard (%d sources)", len(comptes),
                 sum(len(c["urls"]) for c in comptes), ", ".join(g["nom"] for g in echantillon), len(sources))
        resultats = []

        def direct():
            sortie = []
            for res in list(resultats):
                urls = []
                for l in list(res["urls"]):
                    tests = list(l["tests"])
                    cx = l["connexion"]
                    urls.append({"url": l["url"], "actuelle": l["url"] == res["actuelle"],
                                 "etat": "ok" if cx.get("ok") else "refuse" if cx.get("refuse") else "ko",
                                 "erreur": cx.get("erreur"), "latence_ms": l.get("latence_ms"),
                                 "faits": len(tests), "total": len(sources) if cx.get("ok") else 0,
                                 "parfaits": sum(1 for t in tests if t["note"] >= 0.99),
                                 "note": round(sum(t["note"] for t in tests) / len(tests), 3) if tests else None})
                for u in res["a_verifier"]:
                    urls.append({"url": u, "actuelle": u == res["actuelle"], "etat": "attente"})
                sortie.append({"nom": res["nom"], "phase": res.get("phase"), "urls": urls})
            return {"chaines": [g["nom"] for g in echantillon], "sources": len(sources), "comptes": sortie}

        travail.live = direct

        def comparer(c):
            res = {"utilisateur": c["utilisateur"], "nom": c["nom"], "entree": c["entree"], "actuelle": c["actuelle"],
                   "ordre_actuel": c["ordre_actuel"], "urls": [], "a_verifier": list(c["urls"]),
                   "phase": "connexion aux URL"}
            resultats.append(res)
            # 1. l'URL répond-elle et accepte-t-elle le compte ?  2. « ping » des URL qui marchent
            for i, url in enumerate(c["urls"]):
                res["phase"] = f"connexion et temps de réponse : URL {i + 1}/{len(c['urls'])} ({url})"
                if not self.garde.attendre(c["utilisateur"], travail, c["entree"]):
                    return
                info = serveurs.connexion(url, c["utilisateur"], c["mot_de_passe"])
                if info.get("ok") or info.get("http"):     # un serveur qui refuse ce compte n'est pas un signal
                    self.garde.signaler(c["utilisateur"], 0 if info.get("ok") or info.get("refuse") else info["http"])
                ligne = {"url": url, "connexion": info, "tests": []}
                if info.get("ok"):
                    ligne["latence_ms"] = serveurs.latence(url, c["utilisateur"], c["mot_de_passe"],
                                                           avant=lambda: self.garde.attendre(c["utilisateur"], travail, c["entree"]))
                    log.info("%s sur %s : connexion OK, %s ms", c["nom"], url, ligne["latence_ms"])
                else:
                    (log.info if info.get("refuse") else log.warning)("%s sur %s : %s", c["nom"], url, info.get("erreur"))
                    travail.fait += len(sources)
                res["urls"].append(ligne)
                res["a_verifier"].remove(url)
                travail.fait += 1
            ok = [l for l in res["urls"] if l["connexion"].get("ok")]
            n_tests, fait_tests = len(ok) * len(sources), 0
            # 3. quelques chaînes au hasard sur chaque URL qui marche, à tour de rôle
            for src in sources:
                for ligne in res["urls"]:
                    if not ligne["connexion"].get("ok"):
                        continue
                    note = None
                    fait_tests += 1
                    res["phase"] = (f"test {fait_tests}/{n_tests} : {src['chaine']} · {src['titre']} "
                                    f"sur {ligne['url']}")
                    while note is None:
                        if not self._attendre_libre(travail):
                            return
                        compte = Compte(c["entree"] or "-", c["utilisateur"], ligne["url"], c["utilisateur"],
                                        c["mot_de_passe"], 0)
                        travail.en_cours[c["utilisateur"]] = {"compte": c["utilisateur"],
                                                              "source": f"{src['titre']} @ {ligne['url']}",
                                                              "depuis": time.time()}
                        try:
                            if not self.garde.attendre(c["utilisateur"], travail, c["entree"]):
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

        def comparer_protege(c):
            try:
                comparer(c)
            finally:
                travail.ouvrier_fini()
                for res in resultats:
                    if res["utilisateur"] == c["utilisateur"]:
                        res["phase"] = "terminé"

        fils = [threading.Thread(target=comparer_protege, args=(c,), daemon=True) for c in comptes]
        travail.ouvriers = len(fils)
        for f in fils:
            f.start()
        for f in fils:
            f.join()
        for res in resultats:
            res.pop("a_verifier", None)
            res.pop("phase", None)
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
            ordre = [l["url"] for l in valides]
            res["ordre"] = ordre

            def court(l):
                return f"{serveurs.hote(l['url'])} ({round(l['note'] * 100)})"
            if not valides:
                res["decision"] = "aucune URL n'a fonctionné : rien n'est changé"
            elif ordre == res["ordre_actuel"]:
                res["decision"] = ("l'URL actuelle est la seule qui marche" if len(ordre) == 1
                                   else "l'ordre actuel est déjà le meilleur")
            else:
                changements[res["utilisateur"]] = (res["nom"], ordre)
                res["premiere_changee"] = ordre[0] != res["actuelle"]
                res["decision"] = "changer pour : " + " › ".join(court(l) for l in valides[:6]) + \
                    (f" › … ({len(valides)} URL)" if len(valides) > 6 else "")
            log.info("Serveurs de %s : %s", res["nom"] or res["utilisateur"], res["decision"])
        bilan = {"ts": time.time(), "automatique": automatique, "comptes": resultats, "chaines": [s["chaine"] for s in sources],
                 "application": None}
        if changements:
            bilan["application"] = self._appliquer_serveurs(changements, auto=r.serveurs_appliquer)
            if (bilan["application"] or {}).get("changements"):
                for res in resultats:
                    if res["utilisateur"] in changements:
                        res["decision"] = res["decision"].replace("changer pour :", "nouvel ordre :", 1)
        self.base.ecrire("serveurs", bilan)
        self.base.ecrire("derniere_comparaison", time.time())
        app = bilan.get("application") or {}
        if changements:
            lignes = [f"• {esc(res['nom'])} : {esc(res['decision'])}" for res in resultats if res["utilisateur"] in changements]
            self.notif.envoyer("serveur", "🔀 <b>Serveurs</b>\n" + "\n".join(lignes) + f"\n{esc(app.get('message', ''))}")
        for res in resultats:
            if res.get("decision", "").startswith("aucune URL"):
                self.notif.envoyer("serveur", f"⚠️ <b>Serveurs</b> : aucune URL n'a fonctionné pour {esc(res['nom'])}",
                                   cle=f"aucune_url:{res['nom']}", une_fois_par_h=24)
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
        log.warning("source.yml modifié (%s), sauvegarde : %s",
                    ", ".join(f"{nom} → {' › '.join(urls)}" for nom, urls in changements.values()), copie)
        premiere_changee = any(urls[0] != next((serveurs.normaliser(c.url) for l in self.comptes.values() for c in l
                                                if c.utilisateur == u), None)
                               for u, (_nom, urls) in changements.items())
        travail = Travail("serveurs", "Redémarrage de Tuliprox", 1)
        with self._verrou:
            self.travail = travail
        try:
            if self._attendre_libre(travail):      # jamais pendant un visionnage
                ok, msg = serveurs.redemarrer_tuliprox()
            else:
                ok, msg = False, "redémarrage annulé (bouton Arrêter)"
        finally:
            with self._verrou:
                self.travail = None
        if not ok:
            msg = f"source.yml modifié, mais {msg} : redémarrez Tuliprox vous-même"
            log.warning("%s", msg)
            self._recharger_comptes()
            return {"ok": False, "message": msg, "sauvegarde": copie, "changements": changements,
                    "premiere_changee": premiere_changee}
        log.info("%s ; attente du retour de Tuliprox…", msg)
        time.sleep(15)
        for _ in range(60):                         # jusqu'à 5 min : mise à jour des listes au démarrage
            if self.charger_groupes():
                break
            time.sleep(5)
        self._recharger_comptes()
        self.invalider()
        return {"ok": True, "sauvegarde": copie, "changements": changements, "premiere_changee": premiere_changee,
                "message": "source.yml mis à jour et Tuliprox redémarré" +
                           (" ; nouvelle analyse complète sur la nouvelle 1re URL" if premiere_changee else
                            " ; 1re URL inchangée, l'analyse n'est pas à refaire")}

    def _recharger_comptes(self):
        try:
            self.comptes = lire_comptes(self.cx.source_yml, self.cx.comptes_json)
            self.listes = lire_listes(self.cx.source_yml)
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
                    self._signaler_panne(cle, titre, detail)
        self._sante_precedente = etat
        self._derniere_sync = time.time()
        if nouveaux:
            self.invalider()

    # == réparation rapide après une vraie panne =================================================================
    def _signaler_panne(self, cle_membre, titre, detail):
        if not self.reglages.reparation_auto:
            return
        for g in self.groupes:
            if any((mb["entree"], mb["stream_id"]) == cle_membre for mb in g["membres"]):
                if time.time() - self._reparees.get(g["cle"], 0) < REPARATION_MIN_ENTRE_MIN * 60:
                    continue
                if g["cle"] not in self.urgences:
                    self.urgences[g["cle"]] = {"nom": g["nom"], "ts": time.time(), "source": titre, "detail": detail}
                    log.info("%s : réparation prévue dès que la TV est libre depuis %d min", g["nom"],
                             self.reglages.reparation_apres_min)

    def _priorite_en_attente(self):
        return bool(self.urgences or self.tests_immediats)

    def _nom(self, cle):
        return next((g["nom"] for g in self.groupes if g["cle"] == cle), cle)

    def _tester_maintenant(self, cle):
        force = self.tests_immediats.get(cle, False)
        groupe = next((g for g in self.groupes if g["cle"] == cle), None)
        if not groupe:
            self.tests_immediats.pop(cle, None)
            return
        try:
            self._analyse_complete("chaine", [groupe], libelle=f"Test de {groupe['nom']}", reprise_min=0,
                                   force=force)
        finally:
            self.tests_immediats.pop(cle, None)
        self.invalider()
        self.appliquer_si_besoin()

    def _reparer(self, cle):
        info = self.urgences.get(cle)
        groupe = next((g for g in self.groupes if g["cle"] == cle), None)
        if not groupe:
            self.urgences.pop(cle, None)
            return
        avant = (self.classement().get(cle) or [None])[0]
        termine = self._analyse_complete("chaine", [groupe], libelle=f"Réparation de {groupe['nom']}",
                                         reprise_min=self.reglages.reparation_apres_min)
        if not termine:
            if self.travail is None and not self.occupe and cle in self.urgences:
                self.urgences.pop(cle, None)          # arrêtée à la main : on n'insiste pas
            return
        self.urgences.pop(cle, None)
        self._reparees[cle] = time.time()
        self.invalider()
        resultat = self.appliquer_si_besoin()
        sources = self.classement().get(cle) or []
        apres = sources[0] if sources else None
        fiab = classement.fiabilite_chaine(sources)
        if apres is None or fiab < 0.5:
            bilan = "⚠️ aucune source fiable pour le moment"
        elif avant and apres["entree"] == avant["entree"] and apres["stream_id"] == avant["stream_id"]:
            bilan = f"1re source inchangée, elle refonctionne : {esc(apres['titre'])} ({round(apres['fiabilite'] * 100)} %)"
        else:
            bilan = f"nouvelle 1re source : {esc(apres['titre'])} ({round(apres['fiabilite'] * 100)} %)"
        envoye = (resultat or {}).get("ok") if isinstance(resultat, dict) else None
        log.info("Réparation de %s terminée : %s", groupe["nom"], bilan)
        self.notif.envoyer("reparation", f"🔧 <b>{esc(groupe['nom'])}</b> : panne pendant un visionnage "
                                         f"({esc(info['source'] if info else '?')}).\n"
                                         f"{len(groupe['membres'])} source(s) retestée(s) ; {bilan}."
                                         + ("" if envoye is not False else "\nL'ordre n'a pas pu être envoyé à Tuliprox."))

    def _chaines_hs(self):
        cl = self.classement()
        return [g for g in self.groupes if classement.fiabilite_chaine(cl.get(g["cle"]) or []) < 0.5
                and any(s.get("teste") for s in cl.get(g["cle"]) or [])]

    # == masquage des chaînes sans source qui marche ===============================================================
    def masquage_public(self):
        noms = {g["cle"]: g["nom"] for g in self.groupes}
        return {"actif": bool(self.reglages.masquer_hs), "fichier": self.cx.api_proxy_yml,
                "modifiable": os.access(self.cx.api_proxy_yml, os.W_OK),
                "chaines": [noms.get(c, c) for c in self.base.lire("masquees", []) or []],
                "erreur": getattr(self, "_masquage_erreur", None)}

    def maj_masquage(self, apres_analyse_complete=False):
        """Masque (après une analyse complète) ou remet (dès qu'un test les trouve fonctionnelles) les chaînes."""
        if not self.groupes:
            return
        avant = list(self.base.lire("masquees", []) or [])
        if not self.reglages.masquer_hs:
            voulues = []
        else:
            if not self.base.lire("masquage_init") and self.base.lire("dernier_complet"):
                apres_analyse_complete = True        # 1re fois : on part de la dernière analyse complète
            cles = {g["cle"] for g in self.groupes}
            hs = {g["cle"] for g in self._chaines_hs()}
            voulues = [c for c in avant if c in hs and c in cles]          # remises si elles remarchent
            if apres_analyse_complete:
                if len(hs) > len(self.groupes) * self.reglages.masquer_max_pct / 100:
                    log.warning("%d chaînes sur %d sans source qui marche : panne du fournisseur ? Rien de plus "
                                "n'est masqué", len(hs), len(self.groupes))
                else:
                    voulues = sorted(hs)
        if sorted(voulues) == sorted(avant):
            if apres_analyse_complete:
                self.base.ecrire("masquage_init", True)
            return
        if not os.path.exists(self.cx.api_proxy_yml):
            self._signaler_masquage(f"{self.cx.api_proxy_yml} absent : montez api-proxy.yml de Tuliprox")
            return
        noms_par_cle = {g["cle"]: g["nom"] for g in self.groupes}
        try:
            n, copie = masquage.appliquer(self.cx.api_proxy_yml, self.cx.cible,
                                          [noms_par_cle[c] for c in voulues if c in noms_par_cle])
        except (OSError, ValueError, Exception) as e:          # noqa: B014 - yaml.YAMLError compris
            self._signaler_masquage(f"api-proxy.yml non modifié : {e}")
            return
        self._masquage_erreur = None
        self.base.ecrire("masquees", sorted(voulues))
        self.base.ecrire("masquage_init", True)
        cachees = [noms_par_cle.get(c, c) for c in voulues if c not in avant]
        remises = [noms_par_cle.get(c, c) for c in avant if c not in voulues]
        if cachees:
            log.warning("Masquées dans Tuliprox (aucune source ne marche) : %s", ", ".join(cachees))
        if remises:
            log.info("De retour dans Tuliprox (une source remarche) : %s", ", ".join(remises))
        log.info("api-proxy.yml mis à jour pour %d utilisateur(s) ; ancienne version : %s", n, copie)
        lignes = []
        if cachees:
            lignes.append("🙈 <b>Masquées</b> (aucune source ne marche)\n" + "\n".join(f"• {esc(x)}" for x in cachees))
        if remises:
            lignes.append("👀 <b>De retour</b> (une source remarche)\n" + "\n".join(f"• {esc(x)}" for x in remises))
        self.notif.envoyer("masquage", "\n\n".join(lignes))

    def _signaler_masquage(self, message):
        if getattr(self, "_masquage_erreur", None) != message:
            log.warning("%s", message)
        self._masquage_erreur = message

    def _photo_chaines(self):
        """{chaîne: [entrée, id, titre de la 1re source, déjà testée ?, marche ?]} pour comparer avant et après la nuit."""
        cl, photo = self.classement(), {}
        for g in list(self.groupes):
            sources = cl.get(g["cle"]) or []
            if sources:
                p = sources[0]
                photo[g["cle"]] = [p["entree"], str(p["stream_id"]), p.get("titre") or "",
                                   any(x["teste"] for x in sources), classement.fiabilite_chaine(sources) >= 0.5]
        return photo

    def _resumer_nuit(self, id_nuit, termine):
        """Ce que l'analyse de nuit a changé : 1res sources, chaînes tombées en panne, chaînes revenues."""
        avant = self.base.lire("nuit_avant") or {}
        if avant.get("id") != id_nuit:
            return None
        noms = {g["cle"]: g["nom"] for g in self.groupes}
        res = {"id": id_nuit, "debut": avant["ts"], "fin": time.time(), "termine": bool(termine), "changements": [],
               "pannes": [], "retours": [], "total": len(self.groupes),
               "sures": sum(1 for x in self.classement().values() if x and x[0]["fiable"])}
        res.update(self.base.resume(avant["ts"]))
        for cle, (entree, sid, titre, teste, marche) in self._photo_chaines().items():
            a = avant["chaines"].get(cle)
            if not a or not a[3] or not teste:        # jamais testée avant cette nuit : rien à comparer
                continue
            if (a[0], a[1]) != (entree, sid):
                res["changements"].append({"nom": noms.get(cle, cle), "avant": a[2], "entree_avant": a[0],
                                           "apres": titre, "entree_apres": entree})
            if a[4] and not marche:
                res["pannes"].append(noms.get(cle, cle))
            elif marche and not a[4]:
                res["retours"].append(noms.get(cle, cle))
        self.base.ecrire("resume_nuit", res)
        log.info("Cette nuit : %d 1re(s) source(s) changée(s), %d chaîne(s) en panne, %d de retour",
                 len(res["changements"]), len(res["pannes"]), len(res["retours"]))
        return res

    def _bilan_analyse(self, libelle, travail_debut, resume=None):
        cl = self.classement()
        sures = sum(1 for s in cl.values() if s and s[0]["fiable"])
        duree = time.time() - travail_debut
        suite = ""
        for titre, noms in ((("🔀 1re source changée", [x["nom"] for x in resume["changements"]]),
                             ("❌ En panne", resume["pannes"]), ("✅ De retour", resume["retours"])) if resume else ()):
            if noms:
                suite += f"\n{titre} ({len(noms)}) : {esc(', '.join(noms[:15]))}" + (" …" if len(noms) > 15 else "")
        self.notif.envoyer("analyse", f"📊 <b>{esc(libelle)} terminée</b> en {int(duree // 3600)} h "
                                      f"{int(duree % 3600 // 60):02d}\n{sures}/{len(self.groupes)} chaînes avec une 1re "
                                      f"source fiable.{suite}")
        self.maj_masquage(apres_analyse_complete=True)
        masquees = set(self.base.lire("masquees", []) or [])
        hs = [g for g in self._chaines_hs() if g["cle"] not in masquees]     # les masquées ont leur propre message
        nouvelles = self.notif.filtrer([f"hs:{g['cle']}" for g in hs], une_fois_par_h=24)
        hs = [g for g in hs if f"hs:{g['cle']}" in nouvelles]
        if hs:
            self.notif.envoyer("chaine_hs", "📺 <b>Chaînes sans source qui marche</b>\n" +
                               "\n".join(f"• {esc(g['nom'])}" for g in hs[:30]) +
                               (f"\n… et {len(hs) - 30} autres" if len(hs) > 30 else ""))

    # == veille : Tuliprox, expiration des comptes, mises à jour ==================================================
    def veiller(self):
        prochaine_lecture_comptes = time.time() + 120
        prochaine_purge = time.time() + 86400
        while True:
            try:
                self._veiller_tuliprox()
                if self.version is not None:
                    v = self.version.public()
                    if v.get("etat") == "maj" and v.get("derniere"):
                        self.notif.envoyer("maj", f"⬆️ <b>Mise à jour du scanner disponible</b> "
                                                  f"({esc(v['derniere'].get('commit'))})\n"
                                                  f"{esc(v['derniere'].get('message') or '')}",
                                           cle=f"maj:{v['derniere'].get('commit')}")
                if time.time() >= prochaine_purge:
                    self.base.purger()
                    prochaine_purge = time.time() + 86400
                if time.time() >= prochaine_lecture_comptes:
                    self.lire_infos_comptes()
                    prochaine_lecture_comptes = time.time() + INFOS_COMPTES_S
            except Exception:
                log.exception("Erreur de la veille")
            time.sleep(30)

    def _veiller_tuliprox(self):
        if self.tuliprox_erreur:
            if self._tuliprox_ko_depuis is None:
                self._tuliprox_ko_depuis = time.time()
            elif not self._tuliprox_ko_notifie and time.time() - self._tuliprox_ko_depuis > TULIPROX_ALERTE_S:
                self._tuliprox_ko_notifie = self.notif.envoyer(
                    "tuliprox", f"🚨 <b>Tuliprox ne répond plus</b> depuis 5 min\n{esc(self.tuliprox_erreur)}") or True
        elif self._tuliprox_ko_depuis is not None:
            duree = round((time.time() - self._tuliprox_ko_depuis) / 60)
            if self._tuliprox_ko_notifie:
                self.notif.envoyer("tuliprox", f"✅ <b>Tuliprox répond de nouveau</b> (coupure d'environ {duree} min)")
            self._tuliprox_ko_depuis, self._tuliprox_ko_notifie = None, False

    def lire_infos_comptes(self):
        """Statut et date d'expiration de chaque compte de Tuliprox, sur son URL actuelle."""
        infos, vus = self.base.lire("comptes_info", {}) or {}, set()
        for comptes in self.comptes.values():
            for c in comptes:
                if c.utilisateur in vus:
                    continue
                vus.add(c.utilisateur)
                if not self.garde.attendre(c.utilisateur, fournisseur=c.entree):
                    continue
                r = serveurs.connexion(serveurs.normaliser(c.url), c.utilisateur, c.mot_de_passe)
                if r.get("http") and not r.get("refuse"):
                    self.garde.signaler(c.utilisateur, r["http"])
                infos[c.nom] = dict(r, ts=time.time(), serveur=serveurs.normaliser(c.url))
                exp = r.get("expiration")
                if r.get("ok") and exp:
                    reste_h = (exp - time.time()) / 3600
                    if 0 < reste_h <= 24:
                        quand = dt.datetime.fromtimestamp(exp).strftime("%d/%m à %H:%M")
                        self.notif.envoyer("expiration", f"⏳ <b>Abonnement {esc(c.nom)}</b> : expire le {quand} "
                                                         f"(dans {max(1, round(reste_h))} h)", cle=f"exp:{c.nom}:{exp}")
                elif not r.get("ok") and (r.get("refuse") or "refusé" in (r.get("erreur") or "")):
                    self.notif.envoyer("expiration", f"⛔ <b>Compte {esc(c.nom)} refusé</b> par son serveur "
                                                     f"({esc(r.get('erreur'))}) : abonnement expiré ?",
                                       cle=f"refus:{c.nom}", une_fois_par_h=24)
        self.base.ecrire("comptes_info", infos)
        try:
            self._rappeler_fins_essai()
        except Exception:
            log.exception("Rappel de fin d'essai impossible")
        return infos

    # == comparaison des fournisseurs ===========================================================================
    def fiches_fournisseurs(self):
        """{entrée: {nom, prix, debut, fin, note}} saisies dans l'onglet Comparer."""
        return self.base.lire("fournisseurs", {}) or {}

    @staticmethod
    def _valider_fiche(valeurs):
        erreurs = []
        prix = str(valeurs.get("prix") if valeurs.get("prix") is not None else "").strip().replace(",", ".")
        if prix:
            try:
                if not 0 <= float(prix) <= 1000:
                    raise ValueError
            except ValueError:
                erreurs.append("prix : un nombre entre 0 et 1000")
        for cle in ("debut", "fin"):
            v = str(valeurs.get(cle) or "").strip()
            if v:
                try:
                    dt.date.fromisoformat(v)
                except ValueError:
                    erreurs.append(f"{cle} : date AAAA-MM-JJ")
        return erreurs

    @staticmethod
    def _fiche_propre(valeurs):
        fiche = {}
        nom = str(valeurs.get("nom") or "").strip()[:60]
        if nom:
            fiche["nom"] = nom
        prix = str(valeurs.get("prix") if valeurs.get("prix") is not None else "").strip().replace(",", ".")
        if prix:
            fiche["prix"] = round(float(prix), 2)
        for cle in ("debut", "fin"):
            v = str(valeurs.get(cle) or "").strip()
            if v:
                fiche[cle] = v
        note = str(valeurs.get("note") or "").strip()[:300]
        if note:
            fiche["note"] = note
        return fiche

    def modifier_fiche(self, entree, valeurs):
        """Nom affiché, prix par mois, dates d'essai et note libre d'un fournisseur de Tuliprox. Renvoie les erreurs."""
        if essais.est_essai(entree):
            id_ = entree[len(essais.PREFIXE):]
            e = self.essais().get(id_)
            if not e:
                return ["fournisseur inconnu"]
            return self.enregistrer_essai(dict(e, **{k: v for k, v in valeurs.items() if k != "id"}, id=id_,
                                               serveurs="\n".join(e.get("serveurs") or []), mot_de_passe=""))[1]
        connues = set(self.comptes) | set(self.listes) | {mb["entree"] for g in self.groupes for mb in g["membres"]}
        if entree not in connues:
            return ["fournisseur inconnu"]
        erreurs = self._valider_fiche(valeurs)
        if erreurs:
            return erreurs
        fiches = self.fiches_fournisseurs()
        fiches[entree] = self._fiche_propre(valeurs)
        self.base.ecrire("fournisseurs", fiches)
        self._cache_comparaison = {}
        return []

    def debut_periode(self, periode, maintenant=None):
        """Début de la période de comparaison : « 7 », « 30 » (jours), « essai » (1er début d'essai saisi), « tout »."""
        maintenant = maintenant or time.time()
        if periode == "essai":
            debuts = [f["debut"] for f in list(self.fiches_fournisseurs().values()) + list(self.essais().values())
                      if f.get("debut")]
            if debuts:
                return dt.datetime.fromisoformat(min(debuts)).timestamp()
            periode = "30"
        if periode == "tout":
            return self.base.premier_test() or maintenant - 30 * 86400
        try:
            jours = max(1, min(60, int(periode)))
        except (TypeError, ValueError):
            jours = 30
        return maintenant - jours * 86400

    def comparaison(self, periode="30", communes=False, avec_listes=True):
        cle = (periode, communes, avec_listes)
        cache = getattr(self, "_cache_comparaison", None) or {}
        if cle in cache and time.time() - cache[cle][0] < 60:
            return cache[cle][1]
        maintenant = time.time()
        depuis = self.debut_periode(periode, maintenant)
        with self._verrou:
            groupes = list(self.groupes)
        # les fournisseurs à l'essai rejoignent la comparaison avec les flux retrouvés chez eux
        tous_essais, corr = self.essais(), self.correspondances_essais()
        if tous_essais:
            virtuels = self._membres_virtuels(groupes)
            groupes = [dict(g, membres=g["membres"] + virtuels.get(g["cle"], [])) for g in groupes]
        comptes = dict(self.comptes)
        fiches = dict(self.fiches_fournisseurs())
        listes = set(self.listes)
        for i, e in tous_essais.items():
            entree = essais.entree_de(i)
            comptes[entree] = [SimpleNamespace(nom=e.get("nom") or i)]      # pour ses infos (expiration…)
            fiches[entree] = {k: e[k] for k in ("nom", "prix", "debut", "fin", "note") if e.get(k) is not None}
            if e.get("type") == "m3u":
                listes.add(entree)
        res = comparaison.comparer(groupes, self.base.tests_depuis(depuis), self.base.incidents_depuis(depuis),
                                   self.classement() if groupes else {}, comptes, listes,
                                   self.base.lire("comptes_info", {}) or {}, fiches, depuis,
                                   maintenant, communes=communes, avec_listes=avec_listes)
        for f in res["fournisseurs"]:
            f["essai"] = essais.est_essai(f["entree"])
            f["dans_tuliprox"] = self._dans_tuliprox(f["entree"])
        res["meilleurs"] = comparaison.meilleurs(res["fournisseurs"])
        res["periode"] = periode
        cache = {k: v for k, v in cache.items() if time.time() - v[0] < 60}
        cache[cle] = (time.time(), res)
        self._cache_comparaison = cache
        return res

    def _rappeler_fins_essai(self):
        """Notification la veille de la fin d'essai saisie pour un fournisseur."""
        demain = (dt.date.today() + dt.timedelta(days=1)).isoformat()
        for entree, f in self.fiches_fournisseurs().items():
            if f.get("fin") in (dt.date.today().isoformat(), demain):
                quand = "aujourd'hui" if f["fin"] == dt.date.today().isoformat() else "demain"
                self.notif.envoyer("expiration", f"🧪 <b>Essai {esc(f.get('nom') or entree)}</b> : se termine {quand} "
                                                 f"({f['fin']}). Le comparatif est dans l'onglet Comparer.",
                                   cle=f"essai:{entree}:{f['fin']}")

    # == fournisseurs à l'essai ================================================================================
    def essais(self):
        """{id: essai} tels qu'enregistrés (mots de passe compris : ne jamais les renvoyer à l'interface)."""
        return self.base.lire("essais", {}) or {}

    def correspondances_essais(self):
        return self.base.lire("essais_correspondances", {}) or {}

    def essais_publics(self):
        corr = self.correspondances_essais()
        etat = self.base.lire("essais_tuliprox", {}) or {}
        sortie = []
        for i, e in sorted(self.essais().items(), key=lambda x: x[1].get("cree", 0)):
            p = essais.public(e, corr.get(i))
            p["dans_tuliprox"] = self._dans_tuliprox(essais.entree_de(i))
            p["etat_tuliprox"] = etat.get(i)
            sortie.append(p)
        return sortie

    def _entree_connue(self, entree):
        """L'entrée existe dans la config de Tuliprox (source.yml)."""
        return bool(self.comptes.get(entree)) or entree in self.listes

    def _dans_tuliprox(self, entree):
        """Tuliprox a des flux de cette entrée dans ses groupes de secours."""
        if not essais.est_essai(entree):
            return self._entree_connue(entree)
        return any(m["entree"] == entree for g in list(self.groupes) for m in g["membres"])

    def _membres_virtuels(self, groupes, ids=None):
        """Flux retrouvés chez les essais que Tuliprox n'a pas (encore) dans ses groupes : on les teste quand même,
        pour que la comparaison ne perde rien entre l'ajout à source.yml et leur arrivée dans les groupes."""
        corr = self.correspondances_essais()
        res = {}
        for g in groupes:
            presents = {(m["entree"], str(m["stream_id"])) for m in g["membres"]}
            res[g["cle"]] = [m for i, c in corr.items() if ids is None or i in ids
                             for m in (c.get("membres") or {}).get(g["cle"], [])
                             if (m["entree"], str(m["stream_id"])) not in presents]
        return res

    def enregistrer_essai(self, valeurs):
        """Crée ou modifie un fournisseur à l'essai. Renvoie (id, erreurs)."""
        tous = self.essais()
        id_ = str(valeurs.get("id") or "")
        ancien = tous.get(id_) or {}
        type_ = "m3u" if valeurs.get("type") == "m3u" else "xtream"
        nom = str(valeurs.get("nom") or "").strip()[:60]
        erreurs = []
        if not nom:
            erreurs.append("nom : obligatoire")
        e = dict(ancien, nom=nom, type=type_,
                 tuliprox=valeurs.get("tuliprox") in (True, "on", "1", "true", 1))
        if type_ == "m3u":
            url = str(valeurs.get("url_m3u") or "").strip()
            if not re.match(r"^https?://\S+$", url):
                erreurs.append("adresse de la liste : une URL http(s)")
            e.update(url_m3u=url, serveurs=[], utilisateur="", mot_de_passe="")
        else:
            urls, util, mdp = essais.lire_identifiants(valeurs.get("serveurs") or "")
            util = str(valeurs.get("utilisateur") or "").strip() or util or ancien.get("utilisateur", "")
            mdp = str(valeurs.get("mot_de_passe") or "") or mdp or ancien.get("mot_de_passe", "")
            if not urls:
                erreurs.append("serveurs : au moins une URL")
            if not util or not mdp:
                erreurs.append("identifiant et mot de passe : obligatoires (ou collez le lien get.php du revendeur)")
            e.update(serveurs=urls, utilisateur=util, mot_de_passe=mdp, url_m3u="")
        fiche = {"prix": valeurs.get("prix"), "debut": valeurs.get("debut"), "fin": valeurs.get("fin"),
                 "note": valeurs.get("note")}
        if not id_:
            id_ = essais.nouvel_id(nom, set(tous))
            e.update(id=id_, cree=time.time())
            if not fiche["debut"]:
                fiche["debut"] = dt.date.today().isoformat()
        erreurs += self._valider_fiche(fiche)
        if erreurs:
            return None, erreurs
        e.update(self._fiche_propre(fiche))
        for cle in ("prix", "debut", "fin", "note"):
            if cle not in self._fiche_propre(fiche):
                e.pop(cle, None)
        tous[id_] = e
        self.base.ecrire("essais", tous)
        self._cache_comparaison = {}
        log.info("Fournisseur à l'essai « %s » enregistré", nom)
        self._essais_integres_ts = 0                     # ajout/retrait dans Tuliprox au prochain tour
        threading.Thread(target=self.preparer_essai, args=(id_,), name="essai", daemon=True).start()
        return id_, []

    def supprimer_essai(self, id_):
        tous = self.essais()
        if id_ not in tous:
            return False
        nom = tous.pop(id_).get("nom")
        self.base.ecrire("essais", tous)
        corr = self.correspondances_essais()
        corr.pop(id_, None)
        self.base.ecrire("essais_correspondances", corr)
        self.essais_comptes.pop(essais.entree_de(id_), None)
        self._cache_comparaison = {}
        self._essais_integres_ts = 0
        log.info("Fournisseur à l'essai « %s » supprimé (ses tests restent dans l'historique 60 jours)", nom)
        return True

    def preparer_essai(self, id_):
        """Connexion, catalogue et chaînes retrouvées d'un essai."""
        e = self.essais().get(id_)
        if not e or not self.groupes:
            return None
        with self._essais_verrou:
            entree = essais.entree_de(id_)
            res = essais.preparer(e, self.groupes, self.reglages.essais_sources_par_chaine,
                                  avant=lambda: self.garde.attendre(e.get("utilisateur") or entree, fournisseur=entree))
            corr = self.correspondances_essais()
            corr[id_] = res
            self.base.ecrire("essais_correspondances", corr)
            self.essais_comptes[entree] = essais.comptes(e, res.get("serveur"))
            if res.get("connexion"):
                infos = self.base.lire("comptes_info", {}) or {}
                infos[e.get("nom") or id_] = dict(res["connexion"], ts=time.time(), serveur=res.get("serveur"))
                self.base.ecrire("comptes_info", infos)
            self._cache_comparaison = {}
        return res

    def _groupes_essais(self):
        """Les chaînes de la cible avec, pour membres, les flux retrouvés chez les fournisseurs à l'essai."""
        groupes = list(self.groupes)
        virtuels = self._membres_virtuels(groupes, set(self.essais()))
        res = []
        for g in groupes:
            membres = [m for m in g["membres"] if essais.est_essai(m["entree"])]        # essais déjà dans Tuliprox
            membres += virtuels.get(g["cle"], [])
            if membres:
                res.append({"cle": g["cle"], "nom": g["nom"], "membres": membres})
        return res

    def _essais_en_suite(self):
        return any(g == "essais" and isinstance(c, dict) for g, c in list(self.demandes))

    def _comparer_essais_de_nuit(self, id_nuit, echeance=None, suite=None):
        """La nuit n'est marquée faite qu'à la fin : après un redémarrage du conteneur, la comparaison reprend."""
        try:
            self._comparer_essais(automatique=True, echeance=echeance, suite=suite, id_nuit=id_nuit)
        finally:
            if not self._essais_en_suite():
                self.base.ecrire("essais_faits", id_nuit)

    def _comparer_essais(self, automatique=False, echeance=None, suite=None, id_nuit=None):
        """Prépare chaque essai (serveur, catalogue), teste ses flux, puis fait le bilan. `suite` : comparaison mise de
        côté pour une réparation ou un test demandé ; elle garde son heure limite et ne refait pas ce qui est fait."""
        if not self.essais():
            return None
        if suite:
            automatique, echeance = suite["automatique"], suite["echeance"]
        else:
            suite = {"automatique": automatique, "echeance": echeance, "debut": time.time(), "id_nuit": id_nuit}
            for id_ in self.essais():
                self.preparer_essai(id_)
        groupes = self._groupes_essais()
        if not groupes:
            log.warning("Comparaison des fournisseurs à l'essai : aucune chaîne retrouvée chez eux")
            return None
        termine = self._analyse_complete("essais", groupes, nuit=automatique, echeance=echeance, suite=suite)
        if termine is False and self._essais_en_suite():
            return None                                   # mise de côté pour une réparation : bilan plus tard
        return self.faire_topo(automatique, suite["debut"], bool(termine))

    def faire_topo(self, automatique=False, debut=None, termine=True):
        res = self.comparaison("essai")
        t = essais.topo(res, set(self.essais()))
        t.update(ts=time.time(), automatique=automatique, termine=termine,
                 duree_min=round((time.time() - debut) / 60) if debut else None)
        self.base.ecrire("dernier_topo", t)
        log.info("Bilan des fournisseurs : %s", t["titre"])
        texte = f"📊 <b>Comparaison des fournisseurs</b>{' (nuit)' if automatique else ''}" + \
            ("" if termine else " — pas finie, la suite la nuit prochaine") + "\n" + \
            "\n".join(esc(l) for l in t["lignes"])
        self.notif.envoyer("comparaison", texte)
        return t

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
        listes = set(self.listes) | {e for e in getattr(self, "comptes", {}) if essais.est_essai(e)}
        gratuites = self._sources_gratuites_a_ajouter()
        for g in self.groupes:
            sources = ordre.get(g["cle"])
            if not sources:
                continue
            refs = [{"input": s["entree"], "stream_id": s["stream_id"]} for s in sources]
            if g["origine"] == "Manual":
                mg = manuels.get(g["cle"])
                if mg is None or not all((set(x) <= {"input", "stream_id"} and x.get("stream_id"))
                                         or sources_gratuites.est_selecteur_liste(x, listes)
                                         for x in mg.get("members", [])):
                    ignores += 1
                    continue
                connus = {(x["input"], str(x["stream_id"])) for x in mg["members"] if "stream_id" in x}
                selecteurs = [x for x in mg["members"] if "stream_id" not in x]
                # flux des listes M3U pas encore dans le groupe : ajoutés comme sélecteurs, en dernier
                deja = {(mb["entree"], (mb.get("titre") or "").casefold()) for mb in g["membres"]}
                for entree, titre, tvg_id in gratuites:
                    if (entree, titre.casefold()) in deja:
                        continue
                    if sources_gratuites.correspond(g, titre, tvg_id) and not any(
                            x["input"] == entree and titre.casefold() in
                            {(x.get("name") or "").casefold(), (x.get("title") or "").casefold()} for x in selecteurs):
                        selecteurs.append({"input": entree, "name": titre})
                        log.info("%s : source gratuite « %s » ajoutée au groupe", g["nom"], titre)
                membres, places = [], set()
                for s, r in zip(sources, refs):
                    if (r["input"], r["stream_id"]) in connus:
                        membres.append(r)
                        continue
                    sel = next((x for x in selecteurs if id(x) not in places and
                                sources_gratuites.selecteur_vise(x, s)), None)
                    if sel is not None:
                        places.add(id(sel))
                        membres.append(sel)
                for x in self._flux_essais_a_ajouter(g):
                    if not any(y.get("input") == x["input"] and (y.get("name") or "").casefold() == x["name"].casefold()
                               for y in selecteurs):
                        selecteurs.append(x)
                        log.info("%s : flux d'essai « %s » ajouté au groupe", g["nom"], x["name"])
                mg["members"] = membres + [x for x in selecteurs if id(x) not in places]
                mg["policy"] = "priority"
            else:
                entree = auto.get(g["cle"])
                if entree is None:
                    entree = {"auto_key": g["cle"]}
                    neuves.setdefault("auto_overrides", []).append(entree)
                    auto[g["cle"]] = entree
                entree["policy"] = "priority"
                # flux d'essais pas encore dans le groupe automatique : ajoutés en fin d'ordre, Tuliprox les résout
                entree["order"] = refs + self._flux_essais_a_ajouter(g)
        if ignores:
            log.info("%d groupe(s) manuel(s) à sélecteurs laissé(s) tel(s) quel(s)", ignores)
        return neuves

    def _sources_gratuites_a_ajouter(self):
        """[(entrée, titre, tvg-id)] des flux des listes M3U à ranger dans les groupes (réglage activé)."""
        if not self.reglages.sources_gratuites_groupes:
            return []
        res = []
        for entree, liste in self.listes.items():
            if liste.url == self.reglages.sources_gratuites_url.strip() or entree == sources_gratuites.NOM_ENTREE:
                res += [(entree, titre, tvg_id) for titre, tvg_id in liste.chaines()]
        return res

    def ajouter_entree_gratuite(self):
        """Ajoute la liste des sources gratuites à source.yml si elle n'y est pas, puis redémarre Tuliprox."""
        url = (self.reglages.sources_gratuites_url or "").strip()
        if not url or any(l.url == url for l in self.listes.values()):
            return None
        if time.time() - getattr(self, "_essai_entree_gratuite", 0) < 3600:
            return None
        self._essai_entree_gratuite = time.time()
        try:
            copie = sources_gratuites.ajouter_entree(self.cx.source_yml, url, self.cx.cible)
        except (OSError, ValueError) as e:
            msg = f"entrée des sources gratuites non ajoutée à source.yml : {e}"
            if isinstance(e, OSError) and e.errno in (30, 13):
                msg += " (le fichier est monté en lecture seule : retirez « :ro » du volume)"
            log.error("%s", msg)
            return {"ok": False, "message": msg}
        self._recharger_comptes()
        if copie is None:
            return None
        log.warning("source.yml : entrée « %s » ajoutée (%s), sauvegarde : %s", sources_gratuites.NOM_ENTREE, url, copie)
        travail = Travail("serveurs", "Redémarrage de Tuliprox (sources gratuites)", 1)
        with self._verrou:
            self.travail = travail
        try:
            if self._attendre_libre(travail):      # jamais pendant un visionnage
                ok, msg = serveurs.redemarrer_tuliprox()
            else:
                ok, msg = False, "redémarrage annulé (bouton Arrêter)"
        finally:
            with self._verrou:
                self.travail = None
        if not ok:
            msg = f"source.yml modifié (sources gratuites), mais {msg} : redémarrez Tuliprox vous-même"
            log.warning("%s", msg)
            return {"ok": False, "message": msg, "sauvegarde": copie}
        log.info("%s ; attente du retour de Tuliprox…", msg)
        time.sleep(15)
        for _ in range(60):
            if self.charger_groupes():
                break
            time.sleep(5)
        self.invalider()
        self.notif.envoyer("serveur", f"🆓 <b>Sources gratuites</b> : entrée {sources_gratuites.NOM_ENTREE} ajoutée à "
                                      f"Tuliprox, ses flux rejoignent les groupes de secours.")
        return {"ok": True, "message": "entrée des sources gratuites ajoutée et Tuliprox redémarré", "sauvegarde": copie}

    def _redemarrer_tuliprox(self, libelle):
        """Redémarre Tuliprox quand personne ne regarde, puis recharge comptes et chaînes. (ok, message)"""
        travail = Travail("serveurs", libelle, 1)
        with self._verrou:
            self.travail = travail
        try:
            if self._attendre_libre(travail):      # jamais pendant un visionnage
                ok, msg = serveurs.redemarrer_tuliprox()
            else:
                ok, msg = False, "redémarrage annulé (bouton Arrêter)"
        finally:
            with self._verrou:
                self.travail = None
        self._recharger_comptes()
        if not ok:
            return False, msg
        log.info("%s ; attente du retour de Tuliprox…", msg)
        time.sleep(15)
        for _ in range(60):
            if self.charger_groupes():
                break
            time.sleep(5)
        self.invalider()
        self._cache_comparaison = {}
        return True, msg

    def integrer_essais(self, force=False):
        """Met dans Tuliprox les essais cochés « dans Tuliprox » (et retire ceux décochés ou supprimés) : leurs flux
        rejoignent les groupes de secours et sont classés avec les autres, le meilleur en premier."""
        if not force and time.time() - getattr(self, "_essais_integres_ts", 0) < 600:
            return None
        self._essais_integres_ts = time.time()
        if self.cx.comptes_json:
            return None                    # comptes donnés en JSON : source.yml n'est pas utilisé
        try:
            noms, marquees = essais.entrees_du_source(self.cx.source_yml)
        except (OSError, ValueError) as e:
            log.debug("source.yml illisible : %s", e)
            return None
        tous, corr = self.essais(), self.correspondances_essais()
        voulus = {essais.entree_de(i): i for i, e in tous.items() if e.get("tuliprox", True)}
        etat = self.base.lire("essais_tuliprox", {}) or {}
        faits, erreurs = [], []
        for entree, i in voulus.items():
            if entree in noms:
                continue
            serveur = (corr.get(i) or {}).get("serveur")
            if tous[i].get("type") != "m3u" and not serveur:
                continue                   # catalogue pas encore vérifié, ou aucun serveur n'accepte le compte
            try:
                copie = essais.ajouter_a_tuliprox(self.cx.source_yml, tous[i], serveur, self.cx.cible)
                faits.append(f"{tous[i]['nom']} ajouté")
                etat[i] = {"ok": True, "ts": time.time(), "message": "ajouté à Tuliprox", "sauvegarde": copie}
                log.warning("source.yml : essai « %s » ajouté (entrée %s), sauvegarde : %s", tous[i]["nom"], entree, copie)
            except (OSError, ValueError) as e:
                msg = str(e) + (" (source.yml monté en lecture seule : retirez « :ro »)"
                                if isinstance(e, OSError) and e.errno in (30, 13) else "")
                etat[i] = {"ok": False, "ts": time.time(), "message": msg}
                erreurs.append(f"{tous[i]['nom']} : {msg}")
                log.error("Essai %s non ajouté à Tuliprox : %s", tous[i]["nom"], msg)
        for entree in marquees - set(voulus):
            try:
                copie = essais.retirer_de_tuliprox(self.cx.source_yml, entree)
                if copie:
                    faits.append(f"{entree} retiré")
                    log.warning("source.yml : entrée %s retirée (essai supprimé ou décoché), sauvegarde : %s", entree, copie)
            except (OSError, ValueError) as e:
                erreurs.append(f"{entree} : {e}")
                log.error("Entrée %s non retirée de Tuliprox : %s", entree, e)
        self.base.ecrire("essais_tuliprox", etat)
        if not faits:
            return None
        ok, msg = self._redemarrer_tuliprox("Redémarrage de Tuliprox (fournisseurs à l'essai)")
        texte = ", ".join(faits) + (" ; Tuliprox redémarré" if ok else f" ; {msg} : redémarrez Tuliprox vous-même")
        for i in voulus.values():
            if i in etat and etat[i].get("ok"):
                etat[i]["message"] = "dans Tuliprox" if ok else f"ajouté à source.yml, Tuliprox à redémarrer ({msg})"
        self.base.ecrire("essais_tuliprox", etat)
        self.notif.envoyer("serveur", f"🧪 <b>Fournisseurs à l'essai</b> : {esc(texte)}. Leurs flux sont classés avec les "
                                      f"autres dans les groupes de secours.")
        if ok:
            self.appliquer_si_besoin(force=True)          # leurs flux rejoignent les groupes tout de suite
        return {"ok": ok, "message": texte, "erreurs": erreurs}

    def _flux_essais_a_ajouter(self, g):
        """Flux d'essais dans Tuliprox retrouvés pour ce groupe mais pas encore membres : sélecteurs {input, name}."""
        if not hasattr(self, "base"):
            return []
        corr = self.correspondances_essais()
        presents = {(mb["entree"], (mb.get("titre") or "").casefold()) for mb in g["membres"]} | \
            {(mb["entree"], (mb.get("nom") or "").casefold()) for mb in g["membres"]}
        res = []
        for i, e in self.essais().items():
            entree = essais.entree_de(i)
            if not e.get("tuliprox", True) or not self._entree_connue(entree):
                continue
            for m in (corr.get(i) or {}).get("membres", {}).get(g["cle"], []):
                if (entree, m["titre"].casefold()) not in presents:
                    res.append({"input": entree, "name": m["titre"]})
        return res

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
        dedans, debut, fin = self._plage(self.reglages.nuit_debut, self.reglages.nuit_fin, maintenant)
        return dedans, debut.date().isoformat(), fin.timestamp()

    @staticmethod
    def _plage(de, a, maintenant=None):
        """(dans la plage ?, début, fin) d'une plage horaire quotidienne, qui peut passer minuit."""
        maintenant = maintenant or dt.datetime.now()
        h1, m1 = map(int, de.split(":"))
        h2, m2 = map(int, a.split(":"))
        debut = maintenant.replace(hour=h1, minute=m1, second=0, microsecond=0)
        fin = maintenant.replace(hour=h2, minute=m2, second=0, microsecond=0)
        if fin <= debut:                         # la plage passe minuit
            if maintenant < fin:
                debut -= dt.timedelta(days=1)
            else:
                fin += dt.timedelta(days=1)
        return debut <= maintenant < fin, debut, fin

    def _soir(self, maintenant=None):
        """(dans la plage du soir ?, identifiant de la soirée, début, fin en timestamps)."""
        dedans, debut, fin = self._plage(self.reglages.soir_debut, self.reglages.soir_fin, maintenant)
        return dedans, debut.date().isoformat(), debut.timestamp(), fin.timestamp()

    def _groupes_soir(self, depuis):
        """Les meilleures sources des chaînes prioritaires, pas encore testées ce soir. Toutes les 1res d'abord : si
        quelqu'un allume la TV, l'essentiel est déjà fait."""
        prio = self.reglages.chaines_prioritaires_liste()
        groupes = list(self.groupes)
        choisis = ([g for g in groupes if any(p in g["nom"].lower() for p in prio)] or groupes)[:self.reglages.soir_chaines]
        faits, cl = self.base.notes_soir(depuis), self.classement()
        lignes = []
        for g in choisis:
            sources = cl.get(g["cle"]) or []
            reste = self.reglages.soir_sources - sum(1 for x in sources if (x["entree"], str(x["stream_id"])) in faits)
            # une source déjà en panne la nuit n'apprend rien de plus le soir
            a_tester = [x for x in sources if (x["entree"], str(x["stream_id"])) not in faits
                        and (x["fiabilite"] >= 0.5 or not x["teste"])]
            lignes.append((g, a_tester[:max(0, reste)]))
        return [{"cle": g["cle"], "nom": g["nom"], "membres": [sources[k]]}
                for k in range(self.reglages.soir_sources) for g, sources in lignes if k < len(sources)]

    def _fin_essais(self, fin_nuit):
        """Heure limite de la comparaison des essais (réglage), jamais avant la fin de la nuit."""
        h, m = map(int, self.reglages.essais_fin.split(":"))
        fin = dt.datetime.fromtimestamp(fin_nuit).replace(hour=h, minute=m, second=0, microsecond=0)
        return max(fin.timestamp(), fin_nuit)

    def prochaines_echeances(self):
        maintenant = dt.datetime.now()
        dedans, id_nuit, _fin = self._nuit(maintenant)
        h1, m1 = map(int, self.reglages.nuit_debut.split(":"))
        prochaine_nuit = maintenant.replace(hour=h1, minute=m1, second=0, microsecond=0)
        if prochaine_nuit <= maintenant:
            prochaine_nuit += dt.timedelta(days=1)
        dernier = max(self.base.lire("dernier_controle", 0) or 0, self.base.lire("dernier_complet", 0) or 0)
        controle = dernier + self.reglages.controle_intervalle_h * 3600
        dedans_soir, id_soir, debut_soir, _fin = self._soir(maintenant)
        soir_fini = maintenant.timestamp() >= _fin or (dedans_soir and self.base.lire("soir_fait") == id_soir)
        soir = debut_soir + 86400 if soir_fini else debut_soir
        return {"soir": soir if self.reglages.test_soir else None,
                "soir_en_cours": dedans_soir and not soir_fini,
                "nuit": prochaine_nuit.timestamp() if self.reglages.analyse_nuit else None,
                "nuit_en_cours": dedans and self.base.lire("nuit_faite") != id_nuit,
                "controle": max(controle, time.time()) if self.reglages.controle_jour else None}

    def demander(self, genre, cle=None, force=False):
        if genre == "stop":
            self.demandes.clear()
            t = self.travail
            if t:
                dedans, id_nuit, _fin = self._nuit()
                if dedans and t.genre in ("nuit", "complet", "serveurs", "essais"):
                    # sans ça, le planificateur relancerait l'analyse quelques secondes plus tard
                    self.base.ecrire("nuit_faite", id_nuit)
                    self.base.ecrire("essais_faits", id_nuit)
                    self._demarrage_fait = True
                if t.genre == "soir":
                    self.base.ecrire("soir_fait", self._soir()[1])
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
        if genre == "tester_notif":
            return self.notif.tester()
        if genre == "appliquer":
            return self.appliquer()["message"]
        if genre == "actualiser":
            return "liste rechargée" if self.charger_groupes() else self.groupes_erreur
        if genre == "serveurs" and not serveurs.lire_urls(self.reglages.serveurs):
            return "ajoutez d'abord les URL du fournisseur dans Réglages › Serveurs"
        if genre == "essais" and not self.essais():
            return "ajoutez d'abord un fournisseur à l'essai (onglet Fournisseurs)"
        if genre == "chaine":
            if not any(g["cle"] == cle for g in self.groupes):
                return "chaîne inconnue"
            # passe devant la file et l'analyse en cours, sans le délai après un visionnage
            self.tests_immediats[cle] = bool(force) or self.tests_immediats.get(cle, False)
            if force and self.occupe:
                return f"test de {self._nom(cle)} tout de suite, même si quelqu'un regarde"
            if self.occupe:
                return f"test de {self._nom(cle)} dès que personne ne regarde"
            return f"test de {self._nom(cle)} tout de suite"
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
        if not self.travail and not self.occupe:
            self.ajouter_entree_gratuite()
            self.integrer_essais()
        self.appliquer_si_besoin()
        self.maj_masquage()

        if self.tests_immediats:
            cle = next(iter(self.tests_immediats))
            if self.tests_immediats[cle] or not self.occupe:
                self._tester_maintenant(cle)
                return
        if self.urgences and not self.occupe:
            self._reparer(next(iter(self.urgences)))
            return
        if self._priorite_en_attente():
            return              # quelqu'un regarde : on garde la place pour le test ou la réparation

        if self.demandes:
            genre, cle = self.demandes.popleft()
            if genre == "reinitialiser":
                self.base.vider()
                self._derniers_complets = (0, {})
                self.invalider()
                log.warning("Historique des tests effacé : tous les scores repartent de zéro")
                return
            if genre == "complet":
                debut = time.time()
                if self._analyse_complete("complet", self.groupes, reprendre=cle != "neuf"):
                    self.base.ecrire("dernier_complet", time.time())
                    self._bilan_analyse("Analyse complète", debut)
            elif genre == "controle":
                self._controle_rapide([g for g in self.groupes if g["cle"] in cle] if cle else self.groupes)
            elif genre == "serveurs":
                bilan = self._comparer_serveurs()
                # 1re URL changée (après redémarrage de Tuliprox) : analyse complète neuve ;
                # sinon on reprend celle qui avait été interrompue, s'il y en a une
                if bilan and (bilan.get("application") or {}).get("premiere_changee"):
                    self.demandes.append(("complet", "neuf"))
                elif bilan and self.analyse_interrompue():
                    self.demandes.append(("complet", None))    # puis analyse complète avec les meilleures URL
            elif genre == "chaine":
                self._analyse_complete("chaine", [g for g in self.groupes if g["cle"] == cle])
            elif genre == "essais":
                if cle and cle.get("id_nuit"):
                    self._comparer_essais_de_nuit(cle["id_nuit"], suite=cle)
                else:
                    self._comparer_essais(suite=cle)
            self.appliquer_si_besoin()
            return

        r = self.reglages
        dedans, id_nuit, fin_nuit = self._nuit()
        if r.analyse_nuit and dedans and self.base.lire("nuit_faite") != id_nuit:
            if (self.base.lire("nuit_avant") or {}).get("id") != id_nuit:
                self.base.ecrire("nuit_avant", {"id": id_nuit, "ts": time.time(), "chaines": self._photo_chaines()})
            if r.serveurs_auto_jours and serveurs.lire_urls(r.serveurs) and \
                    time.time() - (self.base.lire("derniere_comparaison", 0) or 0) > r.serveurs_auto_jours * 86400:
                self._comparer_serveurs(automatique=True)
                if self.base.lire("nuit_faite") == id_nuit:
                    return                       # arrêtée à la main : pas d'analyse avant la nuit prochaine
            debut = time.time()
            termine = self._analyse_complete("nuit", self.groupes, nuit=True, echeance=fin_nuit)
            if termine:
                self.base.ecrire("dernier_complet", time.time())
                self.base.ecrire("nuit_faite", id_nuit)
                self._bilan_analyse("Analyse de nuit", debut, self._resumer_nuit(id_nuit, True))
            elif termine is None or time.time() >= fin_nuit:
                self.base.ecrire("nuit_faite", id_nuit)
            if termine is False and self.base.lire("nuit_faite") == id_nuit:       # heure limite ou « Arrêter »
                self._resumer_nuit(id_nuit, False)
            self.appliquer_si_besoin()
            return
        nuit_finie = self.base.lire("nuit_faite") == id_nuit or (not r.analyse_nuit and dedans)
        if r.essais_nuit and self.essais() and nuit_finie and self.base.lire("essais_faits") != id_nuit:
            fin_essais = self._fin_essais(fin_nuit)
            if time.time() < fin_essais:
                self._comparer_essais_de_nuit(id_nuit, echeance=fin_essais)
                return
        dedans_soir, id_soir, debut_soir, fin_soir = self._soir()
        if r.test_soir and dedans_soir and not dedans and not self.occupe and self.base.lire("soir_fait") != id_soir:
            groupes = self._groupes_soir(debut_soir)
            # False : quelqu'un d'autre passe avant (réparation, « Tester ») ou l'heure est passée
            if not groupes or self._analyse_complete("soir", groupes, echeance=fin_soir) is not False:
                self.base.ecrire("soir_fait", id_soir)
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
