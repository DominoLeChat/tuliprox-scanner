"""Classement des sources d'une chaîne : la plus sûre et la meilleure d'abord, un secours du même codec juste après."""
import math
import time

# Une source jamais testée vaut 50 % ; un test complet parfait la fait passer à 92 %, un échec à 8 %.
A_PRIORI_NOTE, A_PRIORI_POIDS = 0.1, 0.2


def fiabilite(observations, demi_vie_jours, maintenant=None):
    """(fiabilité 0..1, confiance = poids effectif des observations)."""
    maintenant = maintenant or time.time()
    somme, poids_total = A_PRIORI_NOTE, A_PRIORI_POIDS
    confiance = 0.0
    for ts, note, poids in observations:
        age_j = max(0.0, (maintenant - ts) / 86400)
        p = poids * math.pow(0.5, age_j / demi_vie_jours)
        somme += p * note
        poids_total += p
        confiance += p
    return somme / poids_total, confiance


def qualite(info):
    """Note de qualité d'image et de son, 0..100 (50 si inconnue)."""
    if not info or not info.get("hauteur"):
        return 50
    h = info["hauteur"]
    q = 100 if h >= 2000 else 85 if h >= 1000 else 65 if h >= 700 else 45 if h >= 560 else 25
    if (info.get("ips") or 0) >= 47:
        q += 8
    q += min(7, (info.get("vkbps") or 0) / 2000)
    if (info.get("akbps") or 0) >= 96:
        q += 2
    return round(min(100, q))


def defauts(info, reglages):
    """Défauts qui envoient une source en dernier recours, quelle que soit sa fiabilité."""
    d = []
    if not info:
        return d
    if info.get("hauteur") and not info.get("acodec"):
        d.append("sans son")
    elif reglages.audio_min_kbps and info.get("akbps") and info["akbps"] < reglages.audio_min_kbps:
        d.append(f"son dégradé ({info['akbps']} kb/s)")
    if info.get("hauteur", 0) >= 480 and 0 < (info.get("vkbps") or 0) < 300:
        d.append(f"image figée ? ({info['vkbps']} kb/s)")
    return d


def signature(info):
    if not info or not info.get("vcodec"):
        return None
    return info["vcodec"]


def classer_groupe(membres, obs, infos, derniers, incidents_recents, reglages, maintenant=None):
    """membres : [{entree, stream_id, titre}] dans l'ordre naturel. Renvoie la liste ordonnée, enrichie."""
    seuil = reglages.seuil_fiabilite / 100
    sources = []
    for rang_naturel, mb in enumerate(membres):
        cle = (mb["entree"], str(mb["stream_id"]))
        rel, conf = fiabilite(obs.get(cle, []), reglages.memoire_jours, maintenant)
        info = infos.get(cle) or {}
        s = dict(mb)
        s.update(fiabilite=round(rel, 3), confiance=round(conf, 2), qualite=qualite(info), defauts=defauts(info, reglages),
                 info={k: info.get(k) for k in ("vcodec", "largeur", "hauteur", "ips", "vkbps", "acodec", "aprofil",
                                                  "akbps", "acanaux")} if info else {},
                 dernier=derniers.get(cle), incidents=incidents_recents.get(cle, 0), teste=bool(obs.get(cle)),
                 rang_naturel=rang_naturel)
        s["fiable"] = rel >= seuil and not s["defauts"]
        sources.append(s)

    def cle_tri(s):
        # 0 fiables, par qualité ; 1 utilisables (>= 50 %) ; 2 défaut (son dégradé…) mais qui marchent ;
        # 3 en panne ou inregardables ; 4 défaut et en panne
        utilisable = s["fiabilite"] >= 0.5
        if s["defauts"]:
            return (2 if utilisable else 4, -s["fiabilite"], -s["qualite"], s["rang_naturel"])
        if s["fiable"]:
            return (0, -s["qualite"], -s["fiabilite"], s["rang_naturel"])
        return (1 if utilisable else 3, -s["fiabilite"], -s["qualite"], s["rang_naturel"])

    sources.sort(key=cle_tri)
    raisons = {}
    if sources:
        raisons[id(sources[0])] = "la plus sûre et la meilleure" if sources[0]["fiable"] else "meilleure disponible"
    if reglages.meme_codec_en_secours and len(sources) > 2 and sources[0]["fiable"]:
        sig = signature(sources[0]["info"])
        if sig:
            memes = [s for s in sources[1:] if s["fiable"] and signature(s["info"]) == sig]
            if memes and signature(sources[1]["info"]) != sig:
                autres = [s for s in sources[1:] if s not in memes]
                for s in memes:
                    raisons[id(s)] = f"même codec ({sig}) que la 1re : bascule sans gel"
                sources = [sources[0]] + memes + autres
    for i, s in enumerate(sources):
        s["rang"] = i + 1
        if id(s) in raisons:
            s["raison"] = raisons[id(s)]
        elif s["defauts"]:
            s["raison"] = "après les sources correctes : " + ", ".join(s["defauts"])
        elif s["fiable"]:
            s["raison"] = "fiable"
        elif not s["teste"]:
            s["raison"] = "pas encore testée"
        else:
            s["raison"] = f"peu fiable ({round(s['fiabilite'] * 100)} %)"
    return sources


def fiabilite_chaine(sources):
    """Probabilité estimée qu'au moins une des deux premières sources fonctionne (ordre de grandeur)."""
    if not sources:
        return 0.0
    echec = 1.0
    for s in sources[:2]:
        echec *= 1 - s["fiabilite"]
    return 1 - echec
