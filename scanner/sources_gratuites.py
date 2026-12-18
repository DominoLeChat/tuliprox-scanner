"""Sources gratuites (liste iptv-org filtrée par xmltvfr-tuliprox) ajoutées toutes seules à Tuliprox.

1. source.yml : une entrée M3U « iptvorg » (avec le guide du même service) est ajoutée et rattachée à la cible.
   Le fichier est modifié en place, le reste est gardé à l'identique (commentaires compris) et vérifié.
2. Groupes de secours : chaque flux de la liste rejoint le groupe de sa chaîne, reconnu par l'identifiant du guide
   ou par le nom. Il y entre comme sélecteur `{input: iptvorg, name: "Arte (iptv-org)"}`, qui survit à un
   changement d'identifiant du flux dans Tuliprox ; le scanner le classe ensuite comme les autres sources.
"""
import os
import re
import shutil
import time
import unicodedata

import yaml

from .reglages import DONNEES

NOM_ENTREE = "iptvorg"
SUFFIXE = re.compile(r"\s*\(iptv-org(\s+\d+)?\)\s*$")
MOTS_QUALITE = re.compile(r"\b(fhd|uhd|hd|sd|4k|8k|hevc|h265|h264|1080p?|720p?|2160p?|50fps|backup|vip|raw)\b")


def guide_pour(url):
    """Le guide servi à côté de la liste par xmltvfr-tuliprox."""
    return re.sub(r"iptvorg\.m3u$", "xmltvfr.xml.gz", url) if url.endswith("iptvorg.m3u") else ""


# -- noms -------------------------------------------------------------------------------------------------------------
def normaliser(nom):
    """« FR: ARTE ᴴᴰ » -> « arte » ; « BFM TV » et « BFMTV » -> « bfmtv »."""
    nom = unicodedata.normalize("NFKD", nom or "")
    nom = "".join(c for c in nom if not unicodedata.combining(c)).lower()
    nom = re.sub(r"^\s*[a-z]{2,4}\s*[:|]\s*", "", nom)        # préfixe de pays « FR: »
    nom = nom.replace("+", "plus")
    nom = MOTS_QUALITE.sub(" ", nom)
    return re.sub(r"[^a-z0-9]+", "", nom)


def nom_chaine(titre):
    return SUFFIXE.sub("", titre)


def base_guide(tvg_id):
    """« xfr.Arte.fr » -> « Arte »."""
    parties = (tvg_id or "").split(".")
    if len(parties) >= 3:
        parties = parties[1:]
    return parties[0] if parties else ""


def correspond(groupe, titre, tvg_id):
    """Le flux `titre` de la liste appartient-il au groupe de secours `groupe` ?"""
    epg = (groupe.get("epg") or "").lower()
    if epg and tvg_id and epg == tvg_id.lower():
        return True
    nom = normaliser(groupe.get("nom"))
    return bool(nom) and nom in {normaliser(nom_chaine(titre)), normaliser(base_guide(tvg_id))}


def est_selecteur_liste(regle, entrees_m3u):
    return (isinstance(regle, dict) and regle.get("input") in entrees_m3u and "stream_id" not in regle
            and set(regle) <= {"input", "name", "title"} and (regle.get("name") or regle.get("title")))


def selecteur_vise(regle, membre):
    """La règle `{input, name|title}` désigne-t-elle ce membre effectif du groupe ?"""
    if regle.get("input") != membre["entree"]:
        return False
    textes = {(membre.get("titre") or "").casefold(), (membre.get("nom") or "").casefold()} - {""}
    return any((regle.get(k) or "").casefold() in textes for k in ("name", "title") if regle.get(k))


# -- source.yml -------------------------------------------------------------------------------------------------------
def _indent(ligne):
    return len(ligne) - len(ligne.lstrip(" "))


def _bloc_haut(lignes, cle):
    """(début, fin) du bloc de premier niveau `cle:`."""
    debut = next((i for i, l in enumerate(lignes) if re.match(rf"^{cle}:\s*(#.*)?$", l)), None)
    if debut is None:
        return None, None
    fin = debut + 1
    while fin < len(lignes) and (not lignes[fin].strip() or lignes[fin][0] in " \t#-"):
        fin += 1
    while fin > debut + 1 and not lignes[fin - 1].strip():
        fin -= 1
    return debut, fin


def _elements(lignes, debut, fin):
    """Débuts des éléments « - » de la liste du bloc, et leur retrait."""
    tirets = [(i, _indent(lignes[i])) for i in range(debut + 1, fin) if re.match(r"^\s*-(\s|$)", lignes[i])]
    if not tirets:
        return [], None
    retrait = min(r for _i, r in tirets)
    return [i for i, r in tirets if r == retrait], retrait


def _ajouter_a_la_liste_inputs(lignes, debut, fin, nom):
    """Ajoute `nom` à la clé `inputs` de l'élément de `sources` compris entre debut et fin."""
    for i in range(debut, fin):
        m = re.match(r"^(\s*)(-\s+)?inputs:\s*(.*?)\s*(#.*)?$", lignes[i])
        if not m:
            continue
        col = len(m.group(1)) + len(m.group(2) or "")
        valeur = m.group(3)
        if valeur.startswith("["):
            interieur = valeur[1:valeur.rindex("]")].strip()
            neuf = f"[{interieur}, {nom}]" if interieur else f"[{nom}]"
            lignes[i] = f"{m.group(1)}{m.group(2) or ''}inputs: {neuf}" + (f" {m.group(4)}" if m.group(4) else "")
            return True
        if valeur:
            return False
        j, dernier, retrait = i + 1, None, None
        while j < len(lignes):
            l = lignes[j]
            if l.strip() and not l.lstrip().startswith("#"):
                mm = re.match(r"^(\s*)-\s+\S", l)
                if mm and (retrait is None or len(mm.group(1)) == retrait) and len(mm.group(1)) >= col:
                    retrait, dernier = len(mm.group(1)), j
                elif _indent(l) <= col:
                    break
            j += 1
        if dernier is None:
            return False
        lignes.insert(dernier + 1, " " * retrait + f"- {nom}")
        return True
    return False


def ajouter_entree(chemin, url, cible, nom=NOM_ENTREE, guide=None):
    """Ajoute l'entrée M3U `nom` (url, guide) à source.yml et à la source de la cible. Renvoie le chemin de la copie
    de sauvegarde, ou None si l'entrée y est déjà. Lève ValueError si le fichier ne s'y prête pas."""
    guide = guide_pour(url) if guide is None else guide
    with open(chemin, encoding="utf-8") as f:
        texte = f.read()
    avant = yaml.safe_load(texte) or {}
    entrees = [e for e in avant.get("inputs") or [] if isinstance(e, dict)]
    if any(e.get("url") == url for e in entrees):
        return None
    if any(e.get("name") == nom for e in entrees):
        raise ValueError(f"une entrée « {nom} » existe déjà avec une autre adresse")
    index_source = next((k for k, s in enumerate(avant.get("sources") or [])
                         if any(isinstance(t, dict) and t.get("name") == cible for t in s.get("targets") or [])), None)
    if index_source is None:
        raise ValueError(f"cible « {cible} » introuvable dans sources")

    lignes = texte.split("\n")
    debut, fin = _bloc_haut(lignes, "inputs")
    if debut is None:
        raise ValueError("bloc inputs introuvable")
    _elts, retrait = _elements(lignes, debut, fin)
    retrait = "  " if retrait is None else " " * retrait
    r = retrait + "  "
    bloc = [f"{retrait}- name: {nom}  # ajouté par tuliprox-scanner : sources gratuites officielles (iptv-org)",
            f"{r}type: m3u", f"{r}url: {url}"]
    if guide:
        bloc += [f"{r}epg:", f"{r}  sources:", f"{r}  - url: {guide}"]
    lignes[fin:fin] = bloc

    debut, fin = _bloc_haut(lignes, "sources")
    if debut is None:
        raise ValueError("bloc sources introuvable")
    elements, _r = _elements(lignes, debut, fin)
    if index_source >= len(elements):
        raise ValueError("bloc sources illisible")
    fin_elt = elements[index_source + 1] if index_source + 1 < len(elements) else fin
    if not _ajouter_a_la_liste_inputs(lignes, elements[index_source], fin_elt, nom):
        raise ValueError("liste inputs de la cible illisible")
    neuf = "\n".join(lignes)

    # vérification : l'entrée et son rattachement, rien d'autre
    apres = yaml.safe_load(neuf) or {}
    ajoutee = next((e for e in apres.get("inputs") or [] if isinstance(e, dict) and e.get("name") == nom), None)
    if not ajoutee or ajoutee.get("url") != url or (ajoutee.get("type") or "m3u") != "m3u":
        raise ValueError("vérification échouée : entrée mal écrite")
    if [e for e in apres["inputs"] if e is not ajoutee] != avant.get("inputs"):
        raise ValueError("vérification échouée : les autres entrées auraient changé")
    sources_avant = avant.get("sources")
    sources_apres = apres.get("sources")
    attendu = list((sources_avant[index_source].get("inputs") or [])) + [nom]
    if list(sources_apres[index_source].get("inputs") or []) != attendu:
        raise ValueError("vérification échouée : entrée non rattachée à la cible")
    for k, (a, b) in enumerate(zip(sources_avant, sources_apres)):
        if {c: v for c, v in a.items() if k != index_source or c != "inputs"} != \
                {c: v for c, v in b.items() if k != index_source or c != "inputs"}:
            raise ValueError("vérification échouée : une source aurait changé")
    for cle in set(avant) | set(apres):
        if cle not in ("inputs", "sources") and avant.get(cle) != apres.get(cle):
            raise ValueError(f"vérification échouée : la section {cle} aurait changé")

    dossier = os.path.join(DONNEES, "sauvegardes")
    os.makedirs(dossier, exist_ok=True)
    copie = os.path.join(dossier, time.strftime("source-%Y%m%d-%H%M%S.yml"))
    shutil.copyfile(chemin, copie)
    with open(chemin, "r+", encoding="utf-8") as f:       # sur place : un fichier monté seul ne se remplace pas
        f.seek(0)
        f.write(neuf)
        f.truncate()
    return copie
