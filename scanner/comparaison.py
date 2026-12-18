"""Comparaison des fournisseurs (entrées de Tuliprox) sur une période, à partir des tests complets de chaque nuit.

Chaque source appartient à une entrée (un fournisseur, ou une liste M3U gratuite) et à une chaîne (son groupe de
secours). Pour chaque fournisseur on regarde, jour par jour, si au moins une de ses sources marchait sur chaque chaîne
qu'il propose : c'est ce qui compte pour le spectateur quand on n'a que ce fournisseur.
"""
import datetime as dt
import statistics

from .classement import qualite
from .garde import suspecte

DOWN_SOUS = 0.5          # meilleure note du jour en dessous : la chaîne était en panne chez ce fournisseur
MARCHE_DES = 0.5         # une source au moins à ce niveau compte pour la qualité
POIDS_SCORE = {"disponibilite": 0.40, "qualite": 0.30, "stabilite": 0.15, "demarrage": 0.15}
DEMARRAGE_PARFAIT_S, DEMARRAGE_NUL_S = 2.0, 10.0


def jour_local(ts):
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def note_demarrage(secondes):
    """100 à 2 s ou moins, 0 à 10 s ou plus."""
    if secondes is None:
        return None
    x = (DEMARRAGE_NUL_S - secondes) / (DEMARRAGE_NUL_S - DEMARRAGE_PARFAIT_S)
    return round(100 * max(0.0, min(1.0, x)))


def score_global(disponibilite, qualite_moy, stabilite, demarrage):
    """Moyenne pondérée des quatre notes sur 100 (les notes inconnues sont laissées de côté)."""
    parts = {"disponibilite": disponibilite, "qualite": qualite_moy, "stabilite": stabilite, "demarrage": demarrage}
    connues = {k: v for k, v in parts.items() if v is not None}
    if not connues or disponibilite is None:
        return None
    total = sum(POIDS_SCORE[k] for k in connues)
    return round(sum(POIDS_SCORE[k] * v for k, v in connues.items()) / total, 1)


def _mediane(valeurs):
    return round(statistics.median(valeurs), 2) if valeurs else None


def _moyenne(valeurs, chiffres=2):
    return round(sum(valeurs) / len(valeurs), chiffres) if valeurs else None


def comparer(groupes, tests, incidents, classement_actuel, comptes, listes, infos_comptes, fiches, depuis,
             maintenant, communes=False, avec_listes=True):
    """
    groupes : [{cle, nom, membres: [{entree, stream_id}]}] (la cible actuelle de Tuliprox)
    tests : [(ts, entrée, id, compte, note, verdict, mesure)] des tests complets de la période
    incidents : [(ts, entrée, id)] pannes vues par Tuliprox pendant un visionnage
    classement_actuel : {cle: [sources dans l'ordre envoyé à Tuliprox]}
    comptes : {entrée: [Compte]} ; listes : noms des entrées M3U (listes gratuites)
    infos_comptes : {nom du compte: {ok, expiration, statut, max_connexions…}}
    fiches : {entrée: {nom, prix, debut, fin, note}} saisies dans l'interface
    communes : ne garder que les chaînes proposées par tous les fournisseurs (les listes M3U ne comptent pas)
    """
    listes = set(listes or ())
    source_chaine, couverture, noms = {}, {}, {}
    for g in groupes:
        noms[g["cle"]] = g["nom"]
        for mb in g["membres"]:
            e = mb["entree"]
            if not e:
                continue
            source_chaine[(e, str(mb["stream_id"]))] = g["cle"]
            couverture.setdefault(e, set()).add(g["cle"])
    entrees = set(couverture) | set(comptes or {})
    if not avec_listes:
        entrees -= listes
    payants = [e for e in entrees if e not in listes]
    retenues = set(noms)
    if communes and payants:
        retenues = set.intersection(*(couverture.get(e, set()) for e in payants))

    # -- par fournisseur --------------------------------------------------------------------------------------
    d = {e: {"jours": {}, "notes": [], "demarrages": [], "vitesses": [], "gels": 0, "refus": 0, "coupures": 0,
             "infos": {}, "marche": set(), "tests": 0} for e in entrees}
    for ts, e, sid, _compte, note, _verdict, m in tests:
        cle = source_chaine.get((e, str(sid)))
        if e not in d or cle not in retenues:
            continue
        x = d[e]
        x["tests"] += 1
        x["notes"].append(note)
        jour = x["jours"].setdefault(jour_local(ts), {})
        jour[cle] = max(jour.get(cle, 0.0), note)
        if note >= MARCHE_DES:
            x["marche"].add((str(sid), cle))
        if m.get("demarrage_s") is not None and not m.get("erreur"):
            x["demarrages"].append(m["demarrage_s"])
        if m.get("vitesse_moy"):
            x["vitesses"].append(m["vitesse_moy"])
        x["gels"] += m.get("gels") or 0
        if suspecte(m.get("http") or 0, m.get("erreur") or ""):
            x["refus"] += 1
        if note <= 0:
            x["coupures"] += 1
        if m.get("hauteur"):
            x["infos"][(str(sid), cle)] = m          # la plus récente gagne (tests du plus ancien au plus récent)

    inc = {}
    for _ts, e, sid in incidents:
        cle = source_chaine.get((e, str(sid)))
        if e in d and cle in retenues:
            inc[e] = inc.get(e, 0) + 1

    premiers = {}
    for cle, sources in (classement_actuel or {}).items():
        if cle in retenues and sources:
            premiers[sources[0]["entree"]] = premiers.get(sources[0]["entree"], 0) + 1

    sortie = []
    for e in sorted(entrees):
        x = d[e]
        chaines = couverture.get(e, set()) & retenues
        autres = [couverture.get(o, set()) for o in payants if o != e]
        exclusives = len([c for c in chaines if not any(c in a for a in autres)]) if e not in listes else 0

        # disponibilité : jour par jour, chaînes testées dont aucune source ne marchait
        serie, testees, down = [], 0, 0
        pannes_chaine = {}
        for jour in sorted(x["jours"]):
            notes_jour = x["jours"][jour]
            n_down = sum(1 for n in notes_jour.values() if n < DOWN_SOUS)
            serie.append({"jour": jour, "testees": len(notes_jour), "down": n_down})
            testees += len(notes_jour)
            down += n_down
            for cle, n in notes_jour.items():
                p = pannes_chaine.setdefault(cle, [0, 0])
                p[1] += 1
                if n < DOWN_SOUS:
                    p[0] += 1
        pct_down = down / testees if testees else None
        jours_complets = [s for s in serie if chaines and s["testees"] >= 0.5 * len(chaines)]
        pire = max(jours_complets, key=lambda s: s["down"], default=None)

        # qualité : la meilleure source qui marche de chaque chaîne
        meilleures = {}
        for (sid, cle), m in x["infos"].items():
            if (sid, cle) not in x["marche"]:
                continue
            q = qualite(m)
            if cle not in meilleures or q > meilleures[cle][0]:
                meilleures[cle] = (q, m)
        qual = _moyenne([q for q, _m in meilleures.values()], 1)
        hd = [m for _q, m in meilleures.values()]
        pct_hd = round(sum(1 for m in hd if (m.get("hauteur") or 0) >= 1000) / len(hd), 3) if hd else None
        pct_50ips = round(sum(1 for m in hd if (m.get("ips") or 0) >= 47) / len(hd), 3) if hd else None
        pct_hevc = round(sum(1 for m in hd if (m.get("vcodec") or "").lower() in ("hevc", "h265")) / len(hd), 3) \
            if hd else None

        demarrage = _mediane(x["demarrages"])
        disponibilite = round(100 * (1 - pct_down), 1) if pct_down is not None else None
        stabilite = round(100 * sum(x["notes"]) / len(x["notes"]), 1) if x["notes"] else None
        score = score_global(disponibilite, qual, stabilite, note_demarrage(demarrage))

        fiche = (fiches or {}).get(e) or {}
        prix = fiche.get("prix")
        chaines_ok = len(chaines) * (1 - pct_down) if pct_down is not None else None
        comptes_e = [c.nom for c in (comptes or {}).get(e, [])]
        infos = [infos_comptes.get(n) or {} for n in comptes_e]
        expirations = [i["expiration"] for i in infos if i.get("expiration")]
        max_cx = [i.get("max_connexions") for i in infos if i.get("max_connexions")]
        refuses = [n for n, i in zip(comptes_e, infos) if i and i.get("ok") is False]
        souvent = sorted(((p[0] / p[1], p[0], p[1], cle) for cle, p in pannes_chaine.items() if p[0]),
                         key=lambda t: (-t[0], -t[1], noms.get(t[3], "")))[:10]

        sortie.append({
            "entree": e, "nom": fiche.get("nom") or e, "liste": e in listes,
            "prix": prix, "debut": fiche.get("debut"), "fin": fiche.get("fin"), "note_libre": fiche.get("note"),
            "comptes": comptes_e, "expiration": min(expirations) if expirations else None,
            "max_connexions": sum(int(n) for n in max_cx if str(n).isdigit()) or None, "comptes_refuses": refuses,
            "chaines": len(chaines), "sources": len([k for k, c in source_chaine.items() if k[0] == e and c in retenues]),
            "exclusives": exclusives, "premiere_source": premiers.get(e, 0),
            "tests": x["tests"], "jours": len(serie),
            "pct_down": round(pct_down, 4) if pct_down is not None else None,
            "chaines_down_moy": round(pct_down * len(chaines), 1) if pct_down is not None else None,
            "pire_jour": pire,
            "disponibilite": disponibilite, "qualite": qual, "stabilite": stabilite,
            "demarrage_s": demarrage, "note_demarrage": note_demarrage(demarrage),
            "vitesse": _moyenne(x["vitesses"]),
            "gels_par_test": round(x["gels"] / x["tests"], 2) if x["tests"] else None,
            "pct_refus": round(x["refus"] / x["tests"], 4) if x["tests"] else None,
            "pct_echecs": round(x["coupures"] / x["tests"], 4) if x["tests"] else None,
            "incidents": inc.get(e, 0),
            "pct_hd": pct_hd, "pct_50ips": pct_50ips, "pct_hevc": pct_hevc,
            "score": score,
            "cout_par_chaine": round(prix / chaines_ok, 3) if prix and chaines_ok else None,
            "serie": serie,
            "souvent_down": [{"chaine": noms.get(cle, cle), "jours_down": n, "jours": t} for _r, n, t, cle in souvent],
        })

    sortie.sort(key=lambda f: (f["liste"], f["score"] is None, -(f["score"] or 0), f["nom"].lower()))
    return {"depuis": depuis, "jusqua": maintenant, "chaines": len(retenues), "communes": communes,
            "fournisseurs": sortie, "meilleurs": meilleurs(sortie)}


# (clé, plus grand = mieux) : le fournisseur en tête sur chaque indicateur reçoit une pastille
INDICATEURS = [("score", True), ("qualite", True), ("pct_down", False), ("disponibilite", True), ("stabilite", True),
               ("demarrage_s", False), ("chaines", True), ("exclusives", True), ("premiere_source", True),
               ("incidents", False), ("pct_hd", True), ("pct_refus", False), ("cout_par_chaine", False)]


def meilleurs(fournisseurs):
    """{indicateur: [entrées en tête]} parmi les fournisseurs payants qui ont des tests (ex æquo compris)."""
    candidats = [f for f in fournisseurs if not f["liste"] and f["tests"]]
    if len(candidats) < 2:
        return {}
    res = {}
    for cle, plus_grand in INDICATEURS:
        valeurs = [(f[cle], f["entree"]) for f in candidats if f[cle] is not None]
        if len(valeurs) < 2:
            continue
        top = max(v for v, _e in valeurs) if plus_grand else min(v for v, _e in valeurs)
        if all(v == top for v, _e in valeurs):
            continue                                  # tous égaux : personne ne se distingue
        res[cle] = [e for v, e in valeurs if v == top]
    return res
