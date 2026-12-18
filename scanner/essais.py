"""Fournisseurs à l'essai : créés dans l'interface du scanner, sans toucher à Tuliprox.

Un essai est un fournisseur Xtream (serveurs + identifiants) ou une liste M3U (par exemple la liste iptv-org complète,
non filtrée). Le scanner lit son catalogue, y retrouve les chaînes de la cible de Tuliprox (identifiant du guide, puis
nom), et teste ces sources comme celles de Tuliprox. Les résultats vont dans la même base : l'onglet Fournisseurs les
compare aux fournisseurs actuels.
"""
import json
import logging
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from . import serveurs
from .fournisseur import Compte, lire_m3u

log = logging.getLogger("essais")
_OUVREUR = urllib.request.build_opener(urllib.request.ProxyHandler({}))
PREFIXE = "essai:"
IPTVORG_FRANCE = "https://iptv-org.github.io/iptv/countries/fr.m3u"
CATALOGUE_MAX_OCTETS = 80_000_000

MOTS_IGNORES = {"hd", "fhd", "uhd", "sd", "4k", "8k", "hevc", "h265", "h264", "backup", "raw", "vip", "direct", "live",
                "fr"}
QUALITE_NOM = [(re.compile(r"\b(4k|uhd|2160p?)\b"), 4), (re.compile(r"\b(fhd|1080p?)\b"), 3),
               (re.compile(r"\b(hd|720p?)\b|ᴴᴰ"), 2), (re.compile(r"\b(sd|576p?|480p?)\b"), 0)]


# -- identité et saisie -------------------------------------------------------------------------------------------
def entree_de(id_):
    return PREFIXE + id_


def est_essai(entree):
    return (entree or "").startswith(PREFIXE)


def nouvel_id(nom, existants):
    base = re.sub(r"[^a-z0-9]+", "-", _sans_accents(nom).lower()).strip("-")[:30] or "fournisseur"
    id_, n = base, 2
    while id_ in existants:
        id_, n = f"{base}-{n}", n + 1
    return id_


def lire_identifiants(texte):
    """Serveurs et identifiants trouvés dans le message du revendeur collé tel quel :
    liens get.php / player_api.php (username=…&password=…), lignes « Utilisateur : … » / « Mot de passe : … »,
    adresses des serveurs. Renvoie (serveurs, utilisateur, mot_de_passe)."""
    texte = texte or ""
    utilisateur = mot_de_passe = ""
    for lien in re.findall(r"https?://\S+", texte):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(lien.strip("()[]<>\"'")).query)
        if q.get("username") and not utilisateur:
            utilisateur = q["username"][0]
        if q.get("password") and not mot_de_passe:
            mot_de_passe = q["password"][0]
    m = re.search(r"(?im)^\W*(?:user(?:name)?|utilisateur|login|identifiant|nom d'utilisateur)\s*[:=]\s*(\S+)", texte)
    if m and not utilisateur:
        utilisateur = m.group(1)
    m = re.search(r"(?im)^\W*(?:pass(?:word)?|mot de passe|mdp)\s*[:=]\s*(\S+)", texte)
    if m and not mot_de_passe:
        mot_de_passe = m.group(1)
    return serveurs.lire_urls(texte), utilisateur, mot_de_passe


def public(essai, correspondance=None):
    """Ce que l'interface peut voir : jamais le mot de passe."""
    e = {k: v for k, v in essai.items() if k != "mot_de_passe"}
    e["mot_de_passe_saisi"] = bool(essai.get("mot_de_passe"))
    e["entree"] = entree_de(essai["id"])
    if correspondance:
        e["catalogue"] = {k: correspondance.get(k) for k in ("ts", "serveur", "streams", "trouvees", "total",
                                                            "manquantes", "erreur", "connexion")}
    return e


# -- noms des chaînes ---------------------------------------------------------------------------------------------
def _sans_accents(texte):
    texte = unicodedata.normalize("NFKD", texte or "")
    return "".join(c for c in texte if not unicodedata.combining(c))


def cle_nom(nom):
    """« 001. TF1 », « FR: TF1 ᴴᴰ », « |FR| TF1 FHD » et « TF1 (1080p) » -> « tf1 »."""
    n = _sans_accents(nom).lower()
    n = re.sub(r"^\s*\d+\s*[.)\-]\s*", "", n)                    # numéro « 001. »
    n = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", n)                   # (1080p) [Geo-blocked]
    for _ in range(2):
        n = re.sub(r"^\s*(\|[a-z]{2,4}\|\s*-?|[a-z]{2,4}\s*[:|]|[a-z]{2}\s+-\s+)\s*", "", n)    # FR: |FR| FR -
    n = n.replace("+", " plus ")
    mots = [m for m in re.findall(r"[a-z0-9]+", n) if m not in MOTS_IGNORES and not re.fullmatch(r"\d{3,4}p", m)
            and m not in ("50fps", "25fps", "60fps")]
    return "".join(mots)


def qualite_nom(nom):
    n = (nom or "").lower()
    for motif, q in QUALITE_NOM:
        if motif.search(n):
            return q
    return 1


def cles_groupe(groupe):
    """Les noms sous lesquels on reconnaît une chaîne de Tuliprox : celui du groupe et ceux de ses sources."""
    cles = {cle_nom(groupe.get("nom"))}
    for mb in groupe.get("membres", []):
        for champ in ("nom", "titre"):
            c = cle_nom(mb.get(champ))
            if c and len(c) >= 2:
                cles.add(c)
    cles.discard("")
    return cles


def correspondances(groupes, catalogue, par_chaine=2):
    """catalogue : [{id, nom, epg, categorie, url?}]. Renvoie {cle de la chaîne: [flux, du meilleur au moins bon]}.
    Une chaîne est reconnue par l'identifiant du guide, sinon par le nom ; parmi plusieurs flux, ceux d'une catégorie
    française puis de meilleure qualité annoncée passent devant."""
    par_epg, par_nom = {}, {}
    for f in catalogue:
        if f.get("epg"):
            par_epg.setdefault(f["epg"].lower(), []).append(f)
        c = cle_nom(f.get("nom"))
        if c:
            par_nom.setdefault(c, []).append(f)
    res = {}
    for g in groupes:
        trouves, vus = [], set()
        epg = (g.get("epg") or "").lower()
        for f in (par_epg.get(epg, []) if epg else []):
            trouves.append((2, f))
            vus.add(f["id"])
        for c in cles_groupe(g):
            for f in par_nom.get(c, []):
                if f["id"] not in vus:
                    trouves.append((1, f))
                    vus.add(f["id"])
        if not trouves:
            continue

        def rang(t):
            prio, f = t
            cat = (f.get("categorie") or "").lower()
            francais = bool(re.search(r"\bfr\b|france|french|tnt", cat)) or bool(re.match(r"\W*fr\W", (f.get("nom") or "").lower()))
            return (-prio, not francais, -qualite_nom(f.get("nom")), f.get("nom") or "")
        trouves.sort(key=rang)
        res[g["cle"]] = [f for _p, f in trouves[:max(1, par_chaine)]]
    return res


# -- catalogue ----------------------------------------------------------------------------------------------------
def _lire(url, delai=60):
    req = urllib.request.Request(url, headers={"User-Agent": "VLC/3.0.16 LibVLC/3.0.16"})
    with _OUVREUR.open(req, timeout=delai) as rep:
        return rep.read(CATALOGUE_MAX_OCTETS)


def catalogue_xtream(url, utilisateur, mot_de_passe):
    q = urllib.parse.urlencode({"username": utilisateur, "password": mot_de_passe})
    cats = {}
    try:
        for c in json.loads(_lire(f"{url}/player_api.php?{q}&action=get_live_categories")) or []:
            cats[str(c.get("category_id"))] = c.get("category_name") or ""
    except (OSError, ValueError, urllib.error.URLError):
        pass                                           # les catégories ne servent qu'à départager
    flux = json.loads(_lire(f"{url}/player_api.php?{q}&action=get_live_streams")) or []
    return [{"id": str(f.get("stream_id")), "nom": f.get("name") or "", "epg": f.get("epg_channel_id") or "",
             "categorie": cats.get(str(f.get("category_id")), "")} for f in flux if f.get("stream_id") is not None]


def catalogue_m3u(url):
    texte = _lire(url).decode("utf-8", "replace")
    res = []
    for i, (titre, nom, adresse, guide) in enumerate(lire_m3u(texte, avec_guide=True)):
        res.append({"id": str(i), "nom": titre or nom, "epg": guide, "categorie": "", "url": adresse})
    return res


@dataclass(frozen=True)
class ListeDirecte:
    """Les flux d'une liste M3U à l'essai : chacun à sa propre adresse, ni compte ni limiteur."""
    entree: str
    m3u = True

    @property
    def nom(self):
        return self.entree

    @property
    def utilisateur(self):
        return f"m3u:{self.entree}"

    def url_membre(self, membre):
        return membre.get("url")


def choisir_serveur(essai, avant=None):
    """La 1re URL qui accepte le compte, la plus rapide. (url, infos de connexion) ou (None, erreur)."""
    meilleur, erreurs = None, []
    for url in essai.get("serveurs") or []:
        if avant:
            avant()
        r = serveurs.connexion(url, essai.get("utilisateur", ""), essai.get("mot_de_passe", ""))
        if r.get("ok") and (meilleur is None or r.get("ms", 9e9) < meilleur[1].get("ms", 9e9)):
            meilleur = (url, r)
        elif not r.get("ok"):
            erreurs.append(f"{serveurs.hote(url)} : {r.get('erreur')}")
    if meilleur:
        return meilleur
    return None, {"ok": False, "erreur": " ; ".join(erreurs) or "aucun serveur"}


def comptes(essai, serveur):
    """Les comptes avec lesquels tester les flux de l'essai."""
    entree = entree_de(essai["id"])
    if essai.get("type") == "m3u":
        return [ListeDirecte(entree)]
    if not serveur:
        return []
    return [Compte(entree, essai.get("nom") or essai["id"], serveur, essai["utilisateur"], essai["mot_de_passe"], 0)]


def preparer(essai, groupes, par_chaine, avant=None):
    """Connexion, catalogue et chaînes retrouvées. Renvoie la correspondance à garder en base."""
    res = {"ts": time.time(), "serveur": None, "streams": 0, "trouvees": 0, "total": len(groupes), "manquantes": [],
           "membres": {}, "erreur": None, "connexion": None}
    try:
        if essai.get("type") == "m3u":
            if not essai.get("url_m3u"):
                raise ValueError("adresse de la liste manquante")
            catalogue = catalogue_m3u(essai["url_m3u"])
        else:
            if not essai.get("serveurs") or not essai.get("utilisateur"):
                raise ValueError("serveur ou identifiant manquant")
            url, info = choisir_serveur(essai, avant)
            res["connexion"] = {k: info.get(k) for k in ("ok", "erreur", "ms", "statut", "max_connexions", "expiration")}
            if not url:
                raise ValueError(info.get("erreur"))
            res["serveur"] = url
            if avant:
                avant()
            catalogue = catalogue_xtream(url, essai["utilisateur"], essai["mot_de_passe"])
    except (OSError, ValueError, urllib.error.URLError) as e:
        res["erreur"] = str(getattr(e, "reason", e))
        log.warning("Essai %s : %s", essai.get("nom"), res["erreur"])
        return res
    res["streams"] = len(catalogue)
    trouves = correspondances(groupes, catalogue, par_chaine)
    entree = entree_de(essai["id"])
    for cle, flux in trouves.items():
        res["membres"][cle] = [{"entree": entree, "stream_id": f["id"], "provider_id": f["id"], "titre": f["nom"],
                                "nom": f["nom"], **({"url": f["url"]} if f.get("url") else {})} for f in flux]
    res["trouvees"] = len(trouves)
    res["manquantes"] = sorted(g["nom"] for g in groupes if g["cle"] not in trouves)
    log.info("Essai %s : %d flux au catalogue, %d/%d chaînes retrouvées", essai.get("nom"), len(catalogue),
             len(trouves), len(groupes))
    return res


# -- bilan --------------------------------------------------------------------------------------------------------
def topo(comparaison, essais_ids):
    """Résumé lisible de la comparaison : classement, puis chaque essai face au meilleur fournisseur actuel."""
    fs = [f for f in comparaison["fournisseurs"] if f["tests"]]
    if not fs:
        return {"titre": "Pas encore de résultat", "lignes": ["Aucun test terminé sur la période."], "meilleur": None}
    classes = sorted([f for f in fs if f["score"] is not None], key=lambda f: -f["score"])
    lignes = []
    for i, f in enumerate(classes, 1):
        lignes.append(f"{i}. {f['nom']}{' (essai)' if f.get('essai') else ''} : {_n(f['score'])}/100, "
                      f"{_n(f['chaines_down_moy'])} chaîne(s) en panne par nuit, qualité {_n(f['qualite'])}/100, "
                      f"{f['chaines']} chaînes")
    actuels = [f for f in classes if not f.get("essai") and not f["liste"]]
    reference = actuels[0] if actuels else None
    for f in classes:
        if not f.get("essai") or reference is None:
            continue
        ecart = f["score"] - reference["score"]
        sens = "mieux" if ecart > 0 else "moins bien"
        jours = f"sur {f['jours']} nuit(s)" + (" : à confirmer" if f["jours"] < 7 else "")
        lignes.append(f"{f['nom']} fait {sens} que {reference['nom']} ({'+' if ecart > 0 else ''}{_n(ecart)} points) "
                      f"{jours}.")
    meilleur = classes[0] if classes else None
    titre = f"En tête : {meilleur['nom']} ({_n(meilleur['score'])}/100)" if meilleur else "Pas de score"
    return {"titre": titre, "lignes": lignes, "meilleur": meilleur["entree"] if meilleur else None}


def _n(x):
    if x is None:
        return "?"
    return f"{x:.1f}".replace(".", ",").replace(",0", "") if isinstance(x, float) else str(x)
