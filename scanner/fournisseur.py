"""Comptes du fournisseur, lus dans le source.yml de Tuliprox (url simple ou provider://… avec ses URL de secours),
et entrées M3U (listes publiques comme iptv-org) dont les sources sont testées à leur propre adresse."""
import json
import logging
import os
import re
import threading
import time
import urllib.request
from dataclasses import dataclass, field

import yaml

log = logging.getLogger("fournisseur")


@dataclass(frozen=True)
class Compte:
    entree: str          # nom de l'entrée (input) dans Tuliprox
    nom: str             # nom du compte (l'entrée elle-même ou un alias)
    url: str
    utilisateur: str
    mot_de_passe: str
    priorite: int        # 0 = compte principal, utilisé en premier par Tuliprox
    serveurs: tuple = ()  # url en provider://… : la liste ordonnée des URL de secours (la 1re est `url`)

    m3u = False

    def url_membre(self, membre):
        return self.url_flux(membre["provider_id"])

    def url_flux(self, stream_id):
        return f"{self.url.rstrip('/')}/live/{self.utilisateur}/{self.mot_de_passe}/{stream_id}.ts"

    def public(self):
        return {"entree": self.entree, "nom": self.nom, "serveur": re.sub(r"^(https?://[^/]+).*", r"\1", self.url),
                "priorite": self.priorite}


def _env(valeur):
    """Résout ${env:NOM} comme Tuliprox."""
    if not isinstance(valeur, str):
        return valeur
    return re.sub(r"\$\{env:([A-Za-z0-9_]+)\}", lambda m: os.environ.get(m.group(1), ""), valeur)


def lire_comptes(source_yml, comptes_json=""):
    """{entrée: [comptes du plus prioritaire au moins prioritaire]}."""
    comptes = {}
    if comptes_json:
        for c in json.loads(comptes_json):
            comptes.setdefault(c["entree"], []).append(Compte(c["entree"], c.get("nom", c["entree"]), c["url"],
                                                              c["utilisateur"], c["mot_de_passe"],
                                                              int(c.get("priorite", 0))))
    else:
        with open(source_yml, encoding="utf-8") as f:
            doc = yaml.safe_load(f) or {}
        providers = {p.get("name"): [_env(u) for u in p.get("urls") or []] for p in doc.get("provider") or []
                     if isinstance(p, dict)}

        def compte(entree_nom, nom, url, utilisateur, mot_de_passe, priorite):
            url = _env(url)
            serveurs = ()
            m = re.match(r"^provider://([^/]+)", url or "")
            if m:
                serveurs = tuple(providers.get(m.group(1)) or ())
                if not serveurs:
                    log.warning("%s : provider %s introuvable dans source.yml", nom, m.group(1))
                url = serveurs[0] if serveurs else url
            return Compte(entree_nom, nom, url, utilisateur, mot_de_passe, priorite, serveurs)

        for entree in doc.get("inputs") or []:
            nom = entree.get("name")
            if not nom or not entree.get("username"):
                continue
            liste = [compte(nom, nom, entree["url"], _env(entree["username"]), _env(entree.get("password", "")), 0)]
            for i, alias in enumerate(entree.get("aliases") or []):
                if not alias.get("username"):
                    continue
                liste.append(compte(nom, alias.get("name") or f"{nom}-{i + 1}", alias.get("url") or entree["url"],
                                    _env(alias["username"]), _env(alias.get("password", "")),
                                    int(alias.get("priority", i + 1))))
            comptes[nom] = liste
    for liste in comptes.values():
        liste.sort(key=lambda c: c.priorite)
    return comptes


# -- entrées M3U ------------------------------------------------------------------------------------------------------
RELECTURE_M3U_S = 1800
_OUVREUR = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def lire_m3u(texte, avec_guide=False):
    """[(titre affiché, tvg-name, url)] d'une liste M3U ; avec_guide : (titre, tvg-name, url, tvg-id)."""
    entrees, attente = [], None
    for ligne in texte.splitlines():
        ligne = ligne.strip()
        if ligne.startswith("#EXTINF"):
            nom = re.search(r'tvg-name="([^"]*)"', ligne)
            guide = re.search(r'tvg-id="([^"]*)"', ligne)
            titre = ligne.rsplit(",", 1)[1].strip() if "," in ligne else ""
            attente = (titre, nom.group(1).strip() if nom else "", guide.group(1).strip() if guide else "")
        elif ligne and not ligne.startswith("#") and attente is not None:
            entrees.append((attente[0], attente[1], ligne, attente[2]) if avec_guide else (attente[0], attente[1], ligne))
            attente = None
    return entrees


@dataclass
class ListeM3U:
    """Une entrée M3U de Tuliprox. Ses sources n'ont ni compte ni limiteur : chacune est sur son propre serveur."""
    entree: str
    url: str
    dossier: str = ""
    priorite: int = 0
    m3u = True
    _cache: dict = field(default_factory=dict, repr=False)
    _entrees: list = field(default_factory=list, repr=False)
    _lu: float = field(default=0.0, repr=False)
    _verrou: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def nom(self):
        return self.entree

    @property
    def utilisateur(self):
        return f"m3u:{self.entree}"

    def _telecharger(self):
        url = self.url
        if url.startswith("file://"):
            url = url[len("file://"):]
        if re.match(r"^https?://", url):
            req = urllib.request.Request(url, headers={"User-Agent": "tuliprox-scanner"})
            with _OUVREUR.open(req, timeout=60) as rep:
                return rep.read().decode("utf-8", "replace")
        chemin = url if os.path.isabs(url) else os.path.join(self.dossier, url)
        with open(chemin, encoding="utf-8", errors="replace") as f:
            return f.read()

    def _lire(self):
        with self._verrou:
            if time.time() - self._lu > RELECTURE_M3U_S or not self._cache:
                try:
                    entrees = lire_m3u(self._telecharger(), avec_guide=True)
                    cache = {}
                    for titre, nom, url, _guide in entrees:
                        for cle in (titre, nom):
                            if cle:
                                cache.setdefault(cle.casefold(), url)
                    self._cache, self._entrees, self._lu = cache, entrees, time.time()
                except (OSError, ValueError) as e:
                    log.warning("Liste M3U de l'entrée %s illisible (%s) : %s", self.entree, self.url, e)
                    self._lu = time.time() - RELECTURE_M3U_S + 120      # nouvel essai dans 2 min
            return self._cache, self._entrees

    def chaines(self):
        """[(titre, tvg-id)] des chaînes de la liste."""
        return [(titre, guide) for titre, _nom, _url, guide in self._lire()[1] if titre]

    def url_membre(self, membre):
        """Adresse de la source dans la liste, trouvée par son titre (ou son nom), comme Tuliprox l'affiche."""
        cache = self._lire()[0]
        for cle in (membre.get("titre"), membre.get("nom")):
            if cle and cle.casefold() in cache:
                return cache[cle.casefold()]
        return None

    def public(self):
        return {"entree": self.entree, "nom": self.entree, "serveur": "liste M3U", "priorite": 0}


def lire_listes(source_yml):
    """{entrée: ListeM3U} pour les entrées M3U du source.yml (type m3u, celui par défaut de Tuliprox)."""
    try:
        with open(source_yml, encoding="utf-8") as f:
            doc = yaml.safe_load(f) or {}
    except OSError:
        return {}
    listes = {}
    for entree in doc.get("inputs") or []:
        if not isinstance(entree, dict) or not entree.get("name") or not entree.get("url"):
            continue
        if (entree.get("type") or "m3u") != "m3u":
            continue
        listes[entree["name"]] = ListeM3U(entree["name"], _env(entree["url"]), os.path.dirname(source_yml))
    return listes
