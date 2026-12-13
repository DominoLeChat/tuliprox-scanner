"""Masquage des chaînes sans source qui marche : un filtre de contenu par utilisateur dans api-proxy.yml.

Tuliprox applique ce filtre en servant la liste (M3U, Xtream, guide) et le recharge à chaud : pas de mise à jour
de la playlist ni de redémarrage. Les chaînes restent dans les groupes de secours, donc le scanner continue de les
tester et les remet dès qu'une source marche.

Tuliprox réécrit api-proxy.yml à chaque chargement et en retire les commentaires : la partie du filtre écrite par le
scanner se reconnaît à un nom sentinelle dans sa liste.
"""
import os
import re
import shutil
import time

import yaml

from .reglages import DONNEES

SENTINELLE = "__tuliprox-scanner__"
_CHAMPS = ("Name", "Title", "Caption")
_LISTE = r'\[\s*"' + re.escape(SENTINELLE) + r'"(?:[^\]"\\]|\\.|"(?:[^"\\]|\\.)*")*\]'
_FRAGMENT = r"NOT \(\s*" + r"\s+OR\s+".join(rf"{c} IN {_LISTE}" for c in _CHAMPS) + r"\s*\)"
_SEUL = re.compile(rf"^\s*\(?\s*{_FRAGMENT}\s*\)?\s*$")
_COMBINE = re.compile(rf"^\s*\((?P<utilisateur>.*)\)\s+AND\s+\(\s*{_FRAGMENT}\s*\)\s*$", re.S)


def _chaine(texte):
    return '"' + texte.replace("\\", "\\\\").replace('"', '\\"') + '"'


def fragment(noms):
    liste = "[" + ", ".join(_chaine(n) for n in [SENTINELLE] + sorted(noms)) + "]"
    return "NOT (" + " OR ".join(f"{c} IN {liste}" for c in _CHAMPS) + ")"


def partie_utilisateur(filtre):
    """Le filtre sans la partie du scanner (None s'il n'en reste rien)."""
    if not filtre or SENTINELLE not in filtre:
        return filtre or None
    if _SEUL.match(filtre):
        return None
    m = _COMBINE.match(filtre)
    if m:
        return m.group("utilisateur").strip() or None
    raise ValueError("filtre modifié à la main autour de la partie du scanner : je n'y touche pas")


def combiner(filtre_utilisateur, noms):
    if not noms:
        return filtre_utilisateur or None
    if not filtre_utilisateur:
        return fragment(noms)
    return f"({filtre_utilisateur}) AND ({fragment(noms)})"


def lire_masquees(chemin, cible):
    """Noms masqués actuellement (d'après le premier utilisateur de la cible qui porte la partie du scanner)."""
    with open(chemin, encoding="utf-8") as f:
        doc = yaml.safe_load(f) or {}
    for _, cred in _identifiants(doc, cible):
        filtre = cred.get("filter") or ""
        if SENTINELLE in filtre:
            m = re.search(r"Name IN (" + _LISTE + ")", filtre)
            if m:
                return [n for n in yaml.safe_load(m.group(1)) if n != SENTINELLE]
    return []


def _identifiants(doc, cible):
    for bloc in doc.get("user") or []:
        if isinstance(bloc, dict) and bloc.get("target") == cible:
            for cred in bloc.get("credentials") or []:
                if isinstance(cred, dict):
                    yield bloc, cred


def appliquer(chemin, cible, noms):
    """Écrit le filtre de chaque utilisateur de la cible. Renvoie (nb d'utilisateurs, chemin de la sauvegarde)."""
    with open(chemin, encoding="utf-8") as f:
        texte = f.read()
    avant = yaml.safe_load(texte) or {}
    doc = yaml.safe_load(texte) or {}
    n = 0
    for _, cred in _identifiants(doc, cible):
        neuf = combiner(partie_utilisateur(cred.get("filter")), noms)
        if neuf:
            cred["filter"] = neuf
        else:
            cred.pop("filter", None)
        n += 1
    if not n:
        raise ValueError(f"aucun utilisateur de la cible {cible} dans api-proxy.yml")
    # vérifications : seule la clé filter des utilisateurs de la cible a changé
    for (_, a), (_, b) in zip(_identifiants(avant, cible), _identifiants(doc, cible)):
        if {k: v for k, v in a.items() if k != "filter"} != {k: v for k, v in b.items() if k != "filter"}:
            raise ValueError("vérification échouée : un utilisateur aurait changé")
        if partie_utilisateur(a.get("filter")) != partie_utilisateur(b.get("filter")):
            raise ValueError("vérification échouée : le filtre propre à un utilisateur aurait changé")
    for cle in set(avant) | set(doc):
        if cle != "user" and avant.get(cle) != doc.get(cle):
            raise ValueError(f"vérification échouée : la section {cle} aurait changé")
    neuf_texte = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, default_flow_style=False, width=4096)
    if yaml.safe_load(neuf_texte) != doc:
        raise ValueError("vérification échouée à la relecture")
    if neuf_texte == texte:
        return n, None
    dossier = os.path.join(DONNEES, "sauvegardes")
    os.makedirs(dossier, exist_ok=True)
    copie = os.path.join(dossier, time.strftime("api-proxy-%Y%m%d-%H%M%S.yml"))
    shutil.copyfile(chemin, copie)
    with open(chemin, "r+", encoding="utf-8") as f:      # fichier monté seul : on écrit dedans, sans le remplacer
        f.seek(0)
        f.write(neuf_texte)
        f.truncate()
    return n, copie
