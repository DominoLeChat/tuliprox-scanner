"""Réglages : connexion (variables d'environnement) et réglages ajustables depuis l'interface (/data/reglages.json)."""
import json
import os
import threading
from dataclasses import asdict, dataclass, fields

DONNEES = os.environ.get("DONNEES", "/data")


@dataclass
class Connexion:
    """Ce qui ne change pas en cours de route : lu une fois dans l'environnement du conteneur."""
    tuliprox_url: str = os.environ.get("TULIPROX_URL", "http://tuliprox:8901").rstrip("/")
    tuliprox_utilisateur: str = os.environ.get("TULIPROX_UTILISATEUR", "")
    tuliprox_mot_de_passe: str = os.environ.get("TULIPROX_MOT_DE_PASSE", "")
    cible: str = os.environ.get("TULIPROX_CIBLE", "france_tv")
    source_yml: str = os.environ.get("SOURCE_YML", "/tuliprox/source.yml")
    api_proxy_yml: str = os.environ.get("API_PROXY_YML", "/tuliprox/api-proxy.yml")
    comptes_json: str = os.environ.get("COMPTES_FOURNISSEUR", "")
    port: int = int(os.environ.get("PORT", "8080"))
    mot_de_passe_ui: str = os.environ.get("MOT_DE_PASSE_UI", "")


# (nom, défaut, min, max, libellé, aide) — l'interface se construit à partir de cette liste.
DEFINITIONS = [
    ("Planning", None, None, None, None, None),
    ("analyse_nuit", True, None, None, "Analyse complète chaque nuit", "Teste toutes les sources pendant la plage de nuit."),
    ("nuit_debut", "01:00", None, None, "Début de la nuit", "Heure de début de l'analyse complète."),
    ("nuit_fin", "06:30", None, None, "Fin de la nuit", "Ce qui n'est pas fini reprend la nuit suivante."),
    ("test_soir", True, None, None, "Test du soir",
     "Reteste les meilleures sources des chaînes prioritaires à l'heure où les fournisseurs sont le plus chargés, si "
     "personne ne regarde : une source parfaite la nuit mais saturée le soir perd sa 1re place."),
    ("soir_debut", "19:00", None, None, "Début du test du soir", None),
    ("soir_fin", "22:30", None, None, "Fin du test du soir",
     "Si la TV est regardée toute la soirée, le test attend le lendemain."),
    ("soir_chaines", 15, 1, 200, "Chaînes testées le soir",
     "Les chaînes prioritaires (Réglages › Classement) ; sans chaîne prioritaire, les premières de la liste."),
    ("soir_sources", 3, 1, 10, "Sources testées par chaîne le soir",
     "Les mieux classées. Compter environ 50 s par source, divisées par le nombre de comptes."),
    ("controle_jour", True, None, None, "Contrôle rapide en journée",
     "Vérifie que la 1re source de chaque chaîne démarre, sur le compte de secours seulement."),
    ("controle_intervalle_h", 3, 1, 24, "Intervalle du contrôle rapide (h)", None),
    ("analyse_au_demarrage", True, None, None, "Analyse au démarrage du conteneur",
     "Seulement si la dernière analyse complète date de plus de 24 h. Une analyse interrompue par un redémarrage "
     "reprend toujours là où elle en était, sauf si la mesure, les comptes ou les serveurs ont changé."),
    ("reprise_apres_min", 15, 1, 240, "Reprise après un visionnage (min)",
     "Délai sans spectateur avant de reprendre les tests (zapping, pause pub…)."),
    ("reparation_auto", True, None, None, "Réparer une chaîne après une panne pendant un visionnage",
     "Quand Tuliprox signale qu'une source a lâché, toutes les sources de la chaîne sont retestées dès que la TV est "
     "libre, avant le reste (une analyse en cours est mise de côté puis reprise), et l'ordre est corrigé aussitôt."),
    ("reparation_apres_min", 2, 1, 60, "Réparation après un visionnage (min)",
     "Délai sans spectateur avant de réparer : plus court que la reprise normale, pour que la chaîne soit prête au "
     "prochain zapping."),
    ("Mesure", None, None, None, None, None),
    ("comptes_en_parallele", True, None, None, "Tester les deux comptes en même temps",
     "Deux fois plus rapide. À décocher si vous soupçonnez votre connexion de ralentir les tests."),
    ("observation_s", 40, 15, 300, "Durée d'observation par source (s)",
     "Après la rafale de démarrage du fournisseur. Plus long = plus fiable, mais analyse plus longue."),
    ("controle_s", 20, 10, 60, "Durée d'un contrôle rapide (s)", None),
    ("demarrage_max_s", 12, 5, 30, "Délai max pour la 1re image (s)", None),
    ("sans_donnees_s", 8, 3, 30, "Coupure si plus de données pendant (s)",
     "Comme no_data_timeout_secs de Tuliprox (8 par défaut)."),
    ("vitesse_min", 0.9, 0.5, 1.0, "Vitesse minimale tenue (1.0 = temps réel)",
     "Comme slow_source_pct de Tuliprox (90 % par défaut) : en dessous, Tuliprox change de source."),
    ("Classement", None, None, None, None, None),
    ("seuil_fiabilite", 90, 50, 99, "Seuil de fiabilité (%)",
     "Les sources au-dessus sont classées par qualité, les autres viennent après, par fiabilité. "
     "Plus haut = plus de stabilité, parfois moins de qualité."),
    ("memoire_jours", 3.0, 0.5, 30, "Mémoire (demi-vie, jours)",
     "Un test d'il y a 3 jours compte deux fois moins qu'un test d'aujourd'hui."),
    ("audio_min_kbps", 40, 0, 256, "Son minimum (kb/s)",
     "En dessous (son métallique), la source passe après toutes celles qui marchent correctement. 0 = désactivé."),
    ("meme_codec_en_secours", True, None, None, "Secours du même codec juste après la 1re source",
     "Évite que le lecteur fige quand Tuliprox change de source en pleine lecture."),
    ("incidents_reels", True, None, None, "Tenir compte des pannes vues par Tuliprox",
     "Une source qui a lâché pendant un vrai visionnage perd de la fiabilité."),
    ("application_auto", True, None, None, "Appliquer l'ordre automatiquement dans Tuliprox",
     "Sinon, l'ordre est seulement proposé ; bouton « Appliquer » pour l'envoyer."),
    ("masquer_hs", True, None, None, "Masquer les chaînes sans source qui marche",
     "Elles disparaissent de la liste M3U/Xtream et du guide de tous les utilisateurs de la cible (filtre dans "
     "api-proxy.yml, rechargé à chaud par Tuliprox), restent testées et reviennent dès qu'une source marche. "
     "Masquées après une analyse complète ; remises dès qu'un test les trouve fonctionnelles."),
    ("masquer_max_pct", 30, 5, 100, "Ne pas masquer si plus de … % des chaînes sont en panne",
     "Au-delà, c'est sans doute le fournisseur qui est en panne : on ne masque rien de plus."),
    ("chaines_prioritaires", "", None, None, "Chaînes testées en premier",
     "Noms séparés par des virgules, ex. : TF1, France 2, Gulli."),
    ("Serveurs", None, None, None, None, None),
    ("serveurs", "", None, None, "URL du fournisseur",
     "Une par ligne, ou collez le message du revendeur tel quel. Chaque URL est essayée avec chaque compte de "
     "Tuliprox (les identifiants sont lus dans source.yml) ; celles qui refusent un compte sont écartées pour lui. "
     "L'URL actuelle de chaque compte est ajoutée d'office."),
    ("serveurs_chaines_completes", 2, 1, 10, "Chaînes testées au hasard sur chaque URL",
     "Chacune avec toutes ses sources (souvent 3 à 5). Plus de chaînes = comparaison plus sûre mais plus longue : "
     "compter environ 25 s par source et par URL."),
    ("serveurs_appliquer", True, None, None, "Classer les URL dans Tuliprox automatiquement",
     "Écrit dans source.yml (monté sans « :ro ») la liste des URL qui marchent, de la meilleure à la moins bonne : "
     "Tuliprox utilise la 1re et passe à la suivante si elle échoue. Puis redémarre Tuliprox (socket Docker), jamais "
     "pendant un visionnage. Si la 1re URL change, une analyse complète est relancée."),
    ("serveurs_auto_jours", 7, 0, 60, "Refaire la comparaison tous les N jours (0 = à la main)",
     "Juste avant l'analyse de nuit."),
    ("Sources gratuites", None, None, None, None, None),
    ("sources_gratuites_url", "", None, None, "Adresse de la liste iptv-org filtrée",
     "Celle de xmltvfr-tuliprox, ex. http://192.168.0.16:8095/iptvorg.m3u. Le scanner ajoute l'entrée « iptvorg » "
     "(avec le guide du même service) dans source.yml (monté sans « :ro ») et à la cible, puis redémarre Tuliprox, "
     "jamais pendant un visionnage. Vide = désactivé."),
    ("sources_gratuites_groupes", True, None, None, "Ajouter chaque flux au groupe de secours de sa chaîne",
     "Reconnu par l'identifiant du guide ou par le nom. Le flux est ensuite testé et classé comme les autres sources : "
     "il ne passe devant que s'il est meilleur ou si celles du fournisseur tombent."),
    ("Essais", None, None, None, None, None),
    ("essais_nuit", True, None, None, "Comparer les fournisseurs à l'essai chaque nuit",
     "Juste après l'analyse de nuit, les chaînes retrouvées chez chaque fournisseur à l'essai (onglet Fournisseurs) sont "
     "testées comme celles de Tuliprox, puis un bilan est envoyé. Ce qui n'est pas fini reprend la nuit suivante."),
    ("essais_fin", "09:00", None, None, "Fin de la comparaison de nuit",
     "Heure limite : les tests des essais s'arrêtent là et reprennent la nuit suivante, par ce qui attend le plus."),
    ("essais_sources_par_chaine", 2, 1, 5, "Flux testés par chaîne chez un fournisseur à l'essai",
     "Les meilleurs annoncés (catégorie française, 4K/FHD/HD). Plus = comparaison plus juste mais plus longue : "
     "environ 50 s par flux."),
    ("Visionnage", None, None, None, None, None),
    ("visionnage_max", 2, 1, 50, "Utilisateurs en même temps, au maximum",
     "Au-delà (utilisateurs ou connexions ouvertes chez le fournisseur), la carte Visionnage de l'accueil le signale. Le "
     "scanner observe seulement : il ne coupe personne."),
    ("Notifications", None, None, None, None, None),
    ("telegram_token", "", None, None, "Jeton du bot Telegram",
     "Celui de Tuliprox convient (config.yml › messaging › telegram › bot_token)."),
    ("telegram_chats", "", None, None, "Identifiant(s) du chat",
     "config.yml › messaging › telegram › chat_ids ; plusieurs séparés par des virgules."),
    ("notif_reparation", True, None, None, "Chaîne réparée après une panne",
     "Une source a lâché pendant un visionnage : résultat de la réparation."),
    ("notif_chaine_hs", True, None, None, "Chaînes sans source qui marche",
     "Après une analyse complète ; une fois par jour au plus pour une même chaîne."),
    ("notif_masquage", True, None, None, "Chaînes masquées ou de retour",
     "Une chaîne a été masquée (plus aucune source ne marche) ou remise dans la liste."),
    ("notif_pause", True, None, None, "Pause de sécurité", "Un compte a été mis en pause après des refus du fournisseur."),
    ("notif_serveur", True, None, None, "Changement de serveur", "L'URL d'un compte a été changée, ou aucune ne marche."),
    ("notif_tuliprox", True, None, None, "Tuliprox injoignable", "Après 5 min sans réponse, puis à son retour."),
    ("notif_expiration", True, None, None, "Abonnement qui expire",
     "Moins de 24 h avant la date de fin donnée par le fournisseur, ou si le compte est refusé."),
    ("notif_analyse", False, None, None, "Fin d'une analyse complète", "Résumé : chaînes fiables, durée, et pour l'analyse de nuit ce qui a changé."),
    ("notif_comparaison", True, None, None, "Bilan de la comparaison des fournisseurs",
     "À la fin de chaque comparaison des fournisseurs à l'essai (à la main ou de nuit) : classement et écarts."),
    ("notif_visionnage", True, None, None, "Trop d'utilisateurs en même temps",
     "La limite de Réglages › Visionnage est dépassée depuis plus de 15 s (un simple zapping ne compte pas)."),
    ("notif_maj", False, None, None, "Mise à jour du scanner disponible", None),
    ("Sécurité", None, None, None, None, None),
    ("garde_par_minute", 10, 2, 60, "Connexions max par minute vers chaque fournisseur",
     "Tous les comptes d'un fournisseur confondus (flux et appels d'API), espacées régulièrement : évite d'être pris "
     "pour du « flood ». Chaque fournisseur (entrée de Tuliprox) a sa propre limite. Tuliprox lui-même n'est pas limité."),
    ("garde_erreurs", 4, 2, 20, "Refus de suite avant une pause de sécurité",
     "HTTP 401, 403, 5xx ou connexion impossible, sur des sources différentes. Une chaîne absente (404) ne compte pas. "
     "HTTP 429 (« trop de requêtes ») met en pause tout de suite."),
    ("garde_pause_min", 15, 5, 240, "Durée de la pause de sécurité (min)",
     "Doublée à chaque récidive (jusqu'à 4 h), remise à zéro dès que le fournisseur répond normalement."),
]

HEURES = ("nuit_debut", "nuit_fin", "essais_fin", "soir_debut", "soir_fin")
DEFAUTS = {nom: defaut for nom, defaut, *_ in DEFINITIONS if defaut is not None}


class Reglages:
    def __init__(self, chemin=None):
        self.chemin = chemin or os.path.join(DONNEES, "reglages.json")
        self._verrou = threading.Lock()
        self._valeurs = dict(DEFAUTS)
        try:
            with open(self.chemin, encoding="utf-8") as f:
                self._valeurs.update({k: v for k, v in json.load(f).items() if k in DEFAUTS})
        except (OSError, ValueError):
            pass

    def __getattr__(self, nom):
        if nom.startswith("_") or nom not in DEFAUTS:
            raise AttributeError(nom)
        with self._verrou:
            return self._valeurs[nom]

    def tout(self):
        with self._verrou:
            return dict(self._valeurs)

    def modifier(self, nouvelles):
        """Valide et enregistre ; renvoie la liste des erreurs (vide si tout va bien)."""
        erreurs, propres = [], {}
        bornes = {nom: (mini, maxi) for nom, _d, mini, maxi, *_ in DEFINITIONS}
        for nom, valeur in nouvelles.items():
            if nom not in DEFAUTS:
                continue
            defaut = DEFAUTS[nom]
            try:
                if isinstance(defaut, bool):
                    valeur = valeur if isinstance(valeur, bool) else str(valeur).lower() in ("1", "true", "oui", "on")
                elif isinstance(defaut, int):
                    valeur = int(float(valeur))
                elif isinstance(defaut, float):
                    valeur = float(valeur)
                else:
                    valeur = str(valeur).strip()
                    if nom in HEURES:
                        h, m = valeur.split(":")
                        if not (0 <= int(h) < 24 and 0 <= int(m) < 60):
                            raise ValueError
                        valeur = f"{int(h):02d}:{int(m):02d}"
            except (ValueError, TypeError):
                erreurs.append(f"{nom} : valeur invalide")
                continue
            mini, maxi = bornes[nom]
            if mini is not None and not (mini <= valeur <= maxi):
                erreurs.append(f"{nom} : entre {mini} et {maxi}")
                continue
            propres[nom] = valeur
        if not erreurs:
            with self._verrou:
                self._valeurs.update(propres)
                os.makedirs(os.path.dirname(self.chemin), exist_ok=True)
                tmp = self.chemin + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self._valeurs, f, ensure_ascii=False, indent=2)
                os.replace(tmp, self.chemin)
        return erreurs

    def chaines_prioritaires_liste(self):
        return [c.strip().lower() for c in self.chaines_prioritaires.split(",") if c.strip()]


def definitions_pour_ui():
    sortie, section = [], None
    for nom, defaut, mini, maxi, libelle, aide in DEFINITIONS:
        if defaut is None:
            section = nom
            continue
        type_ = "bool" if isinstance(defaut, bool) else "int" if isinstance(defaut, int) else \
            "float" if isinstance(defaut, float) else "heure" if nom in HEURES else \
            "lignes" if nom == "serveurs" else "secret" if nom == "telegram_token" else "texte"
        sortie.append({"nom": nom, "section": section, "type": type_, "defaut": defaut, "min": mini, "max": maxi,
                       "libelle": libelle, "aide": aide})
    return sortie


def connexion_publique(c: Connexion):
    d = asdict(c)
    for secret in ("tuliprox_mot_de_passe", "mot_de_passe_ui", "comptes_json"):
        d[secret] = "••••" if d[secret] else ""
    return d


__all__ = ["Connexion", "Reglages", "definitions_pour_ui", "connexion_publique", "DONNEES", "fields"]
