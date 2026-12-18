"""Point d'entrée : python -m scanner"""
import logging
import os
import sys
import threading

from .base import Base
from .fournisseur import lire_comptes, lire_listes
from .moteur import Moteur
from .reglages import DONNEES, Connexion, Reglages
from .tuliprox import Tuliprox
from .version import COMMIT, VERSION, Version
from .web import Journal, creer_serveur


def main():
    journal = Journal()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s : %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S", stream=sys.stdout)
    logging.getLogger().addHandler(journal)
    log = logging.getLogger("scanner")

    log.info("tuliprox-scanner %s (%s)", VERSION, COMMIT)
    cx = Connexion()
    if not cx.tuliprox_utilisateur:
        log.warning("TULIPROX_UTILISATEUR n'est pas défini : l'API de Tuliprox refusera probablement l'accès")
    try:
        comptes = lire_comptes(cx.source_yml, cx.comptes_json)
    except (OSError, ValueError, KeyError) as e:
        log.error("Impossible de lire les comptes du fournisseur (%s) : %s", cx.source_yml, e)
        comptes = {}
    for entree, liste in comptes.items():
        log.info("Entrée %s : comptes %s", entree, ", ".join(c.nom for c in liste))
    try:
        listes = lire_listes(cx.source_yml)
    except (ValueError, KeyError) as e:
        log.error("Impossible de lire les entrées M3U (%s) : %s", cx.source_yml, e)
        listes = {}
    for entree, liste in listes.items():
        log.info("Entrée %s : liste M3U %s (sources testées à leur propre adresse)", entree, liste.url)

    reglages = Reglages()
    base = Base(os.path.join(DONNEES, "scanner.db"))
    tp = Tuliprox(cx.tuliprox_url, cx.tuliprox_utilisateur, cx.tuliprox_mot_de_passe, cx.cible)
    moteur = Moteur(cx, reglages, base, tp, comptes, listes)

    threading.Thread(target=moteur.surveiller, name="surveillance", daemon=True).start()
    threading.Thread(target=moteur.planifier, name="planificateur", daemon=True).start()
    version = Version()
    threading.Thread(target=version.boucle, name="version", daemon=True).start()
    moteur.version = version
    threading.Thread(target=moteur.veiller, name="veille", daemon=True).start()
    serveur = creer_serveur(moteur, cx, reglages, journal, version)
    log.info("Interface sur le port %d", cx.port)
    serveur.serve_forever()


if __name__ == "__main__":
    main()
