"""Comptes du fournisseur, lus dans le source.yml de Tuliprox (monté en lecture seule)."""
import json
import logging
import os
import re
from dataclasses import dataclass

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
        for entree in doc.get("inputs") or []:
            nom = entree.get("name")
            if not nom or not entree.get("username"):
                continue
            liste = [Compte(nom, nom, _env(entree["url"]), _env(entree["username"]), _env(entree.get("password", "")), 0)]
            for i, alias in enumerate(entree.get("aliases") or []):
                if not alias.get("username"):
                    continue
                liste.append(Compte(nom, alias.get("name") or f"{nom}-{i + 1}", _env(alias.get("url") or entree["url"]),
                                    _env(alias["username"]), _env(alias.get("password", "")),
                                    int(alias.get("priority", i + 1))))
            comptes[nom] = liste
    for liste in comptes.values():
        liste.sort(key=lambda c: c.priorite)
    return comptes
