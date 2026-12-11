"""Comparaison des URL d'un même compte, modification du source.yml de Tuliprox et redémarrage de Tuliprox."""
import http.client
import json
import logging
import os
import re
import shutil
import socket
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml

from .reglages import DONNEES

log = logging.getLogger("serveurs")
_OUVREUR = urllib.request.build_opener(urllib.request.ProxyHandler({}))
DOCKER_SOCKET = os.environ.get("DOCKER_SOCKET", "/var/run/docker.sock")
TULIPROX_CONTENEUR = os.environ.get("TULIPROX_CONTENEUR", "tuliprox")


def normaliser(url):
    url = url.strip().rstrip("/")
    if url and not re.match(r"^https?://", url):
        url = "http://" + url
    return url


_URL = re.compile(r"^(https?://)?((?:[a-z0-9-]+\.)+[a-z]{2,}|\d{1,3}(?:\.\d{1,3}){3})(:\d+)?(/\S*)?$", re.I)


def hote(url):
    return re.sub(r"^https?://", "", url or "")


def lire_urls(texte):
    """Toutes les URL du texte (une par ligne, ou le message du revendeur collé tel quel), sans doublon.
    Seuls le protocole, l'hôte et le port sont gardés."""
    urls = []
    for mot in re.split(r"[\s|,;]+", texte or ""):
        m = _URL.match(mot.strip("()[]<>\"'"))
        if not m:
            continue
        u = (m.group(1) or "http://").lower() + m.group(2).lower() + (m.group(3) or "")
        if u not in urls:
            urls.append(u)
    return urls


# -- connexion et latence ---------------------------------------------------------------------------------------
def connexion(url, utilisateur, mot_de_passe, delai=12):
    """Interroge player_api : le compte est-il accepté sur cette URL ? (+ temps de réponse)."""
    q = urllib.parse.urlencode({"username": utilisateur, "password": mot_de_passe})
    req = urllib.request.Request(f"{url}/player_api.php?{q}", headers={"User-Agent": "VLC/3.0.16 LibVLC/3.0.16"})
    t0 = time.monotonic()
    try:
        with _OUVREUR.open(req, timeout=delai) as rep:
            corps = rep.read(200_000)
        ms = round((time.monotonic() - t0) * 1000)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 513):
            return {"ok": False, "refuse": True, "http": e.code, "erreur": f"compte refusé par ce serveur (HTTP {e.code})"}
        return {"ok": False, "http": e.code, "erreur": f"HTTP {e.code}"}
    except (urllib.error.URLError, OSError) as e:
        return {"ok": False, "erreur": f"injoignable ({getattr(e, 'reason', e)})"}
    try:
        info = (json.loads(corps) or {}).get("user_info") or {}
    except ValueError:
        return {"ok": False, "erreur": "réponse illisible (pas un serveur Xtream ?)", "ms": ms}
    if str(info.get("auth")) != "1":
        return {"ok": False, "erreur": "compte refusé sur cette URL", "ms": ms}
    exp = info.get("exp_date")
    return {"ok": True, "ms": ms, "statut": info.get("status") or "", "max_connexions": info.get("max_connections"),
            "connexions": info.get("active_cons"),
            "expiration": int(exp) if str(exp or "").isdigit() else None}


def latence(url, utilisateur, mot_de_passe, essais=3, avant=None):
    """Temps de réponse médian de l'API (ms) : un « ping » applicatif, le vrai ping étant souvent bloqué.
    `avant()` est appelé avant chaque appel (limiteur anti-flood) ; s'il renvoie False, on s'arrête."""
    temps = []
    for _ in range(essais):
        if avant is not None and not avant():
            break
        r = connexion(url, utilisateur, mot_de_passe, delai=8)
        if r.get("ok"):
            temps.append(r["ms"])
    return round(statistics.median(temps)) if temps else None


# -- source.yml ----------------------------------------------------------------------------------------------------
def _indent(ligne):
    return len(ligne) - len(ligne.lstrip(" "))


def remplacer_url(texte, utilisateur, nouvelle_url):
    """Change l'URL de l'entrée ou de l'alias qui porte `utilisateur`, sans toucher au reste du fichier.
    Renvoie (nouveau texte, ancienne URL)."""
    lignes = texte.split("\n")
    motif_u = re.compile(r"^(\s*)(-\s+)?username:\s*['\"]?" + re.escape(utilisateur) + r"['\"]?\s*(#.*)?$")
    trouves = [i for i, l in enumerate(lignes) if motif_u.match(l)]
    if not trouves:
        # forme sur une ligne : - {name: x, url: ..., username: ..., password: ...}
        motif_f = re.compile(r"\busername:\s*['\"]?" + re.escape(utilisateur) + r"['\"]?\s*[,}]")
        en_ligne = [i for i, l in enumerate(lignes) if "{" in l and motif_f.search(l)]
        if len(en_ligne) != 1:
            raise ValueError(f"compte {utilisateur} introuvable dans source.yml")
        i = en_ligne[0]
        mu = re.search(r"(\burl:\s*)([^,}]+)", lignes[i])
        if mu:
            ancienne = mu.group(2).strip().strip("'\"")
            lignes[i] = lignes[i][:mu.start(2)] + nouvelle_url + lignes[i][mu.end(2):]
        else:
            ancienne = None
            lignes[i] = lignes[i].replace("{", "{url: " + nouvelle_url + ", ", 1)
        return "\n".join(lignes), ancienne
    if len(trouves) != 1:
        raise ValueError(f"compte {utilisateur} trouvé {len(trouves)} fois dans source.yml")
    i = trouves[0]
    m = motif_u.match(lignes[i])
    cle = len(m.group(1)) + (len(m.group(2)) if m.group(2) else 0)      # colonne des clés de cet élément
    # début de l'élément : la ligne « - » qui l'ouvre
    debut = i
    if not m.group(2):
        j = i - 1
        while j >= 0:
            l = lignes[j]
            mm = re.match(r"^(\s*)(-\s+)\S", l)
            if mm and len(mm.group(1)) + len(mm.group(2)) == cle:
                debut = j
                break
            if l.strip() and not l.strip().startswith("#") and _indent(l) < cle:
                break
            j -= 1
    # fin : première ligne non vide moins indentée que les clés, ou un nouvel élément de la même liste
    fin = i + 1
    while fin < len(lignes):
        l = lignes[fin]
        if l.strip() and not l.strip().startswith("#"):
            if _indent(l) < cle:
                break
        fin += 1
    motif_url = re.compile(r"^(\s*)(-\s+)?url:\s*(.*?)\s*(#.*)?$")
    for j in range(debut, fin):
        mu = motif_url.match(lignes[j])
        if mu and len(mu.group(1)) + (len(mu.group(2)) if mu.group(2) else 0) == cle:
            ancienne = mu.group(3).strip("'\"")
            lignes[j] = f"{mu.group(1)}{mu.group(2) or ''}url: {nouvelle_url}" + (f" {mu.group(4)}" if mu.group(4) else "")
            return "\n".join(lignes), ancienne
    # un alias sans url hérite de celle de l'entrée : on lui en donne une
    lignes.insert(i + 1, " " * cle + f"url: {nouvelle_url}")
    return "\n".join(lignes), None


def _url_du_compte(doc, utilisateur):
    for entree in doc.get("inputs") or []:
        if entree.get("username") == utilisateur:
            return entree.get("url")
        for alias in entree.get("aliases") or []:
            if alias.get("username") == utilisateur:
                return alias.get("url") or entree.get("url")
    return None


def nom_provider(nom_compte):
    return "scanner_" + re.sub(r"[^a-z0-9_]+", "_", nom_compte.lower()).strip("_")


def ecrire_provider(texte, nom, urls):
    """Crée ou remplace, dans le bloc `provider:` de source.yml, la liste ordonnée d'URL `nom`."""
    lignes = texte.split("\n")
    debut = next((i for i, l in enumerate(lignes) if re.match(r"^provider:\s*(#.*)?$", l)), None)
    if debut is None:
        pos = next((i for i, l in enumerate(lignes) if re.match(r"^inputs:", l)), 0)
        bloc = ["provider:"] + _item_provider("  ", nom, urls) + [""]
        lignes[pos:pos] = bloc
        return "\n".join(lignes)
    fin = debut + 1                   # fin du bloc : prochaine clé de premier niveau
    while fin < len(lignes) and (not lignes[fin].strip() or lignes[fin][0] in " \t#-"):
        fin += 1
    retrait = next((re.match(r"^(\s*)-", l).group(1) for l in lignes[debut + 1:fin] if re.match(r"^\s*-", l)), "  ")
    motif = re.compile(r"^" + re.escape(retrait) + r"-\s+name:\s*['\"]?" + re.escape(nom) + r"['\"]?\s*(#.*)?$")
    i = next((j for j in range(debut + 1, fin) if motif.match(lignes[j])), None)
    if i is None:
        while fin > debut + 1 and not lignes[fin - 1].strip():
            fin -= 1
        lignes[fin:fin] = _item_provider(retrait, nom, urls)
        return "\n".join(lignes)
    j = i + 1
    while j < fin:
        l = lignes[j]
        if l.strip() and not l.lstrip().startswith("#") and len(l) - len(l.lstrip()) <= len(retrait):
            break                     # élément suivant de la liste
        j += 1
    while j > i + 1 and not lignes[j - 1].strip():
        j -= 1
    lignes[i:j] = _item_provider(retrait, nom, urls)
    return "\n".join(lignes)


def _item_provider(retrait, nom, urls):
    r = retrait + "  "
    return ([f"{retrait}- name: {nom}  # écrit par tuliprox-scanner : URL classées de la meilleure à la moins bonne",
             f"{r}urls:"] + [f"{r}  - {u}" for u in urls] +
            [f"{r}provider_url_selection_policy: restart_from_first"])


def modifier_source_yml(chemin, changements):
    """changements : {utilisateur: (nom du compte, [URL de la meilleure à la moins bonne])}.
    Une seule URL : `url` simple. Plusieurs : liste `provider` + `url: provider://…` (Tuliprox passe à la suivante si
    la 1re échoue). Sauvegarde, vérifie, puis écrit sur place (un fichier monté seul ne se remplace pas)."""
    with open(chemin, encoding="utf-8") as f:
        texte = f.read()
    avant = yaml.safe_load(texte) or {}
    neuf = texte
    # un alias sans url hérite de celle de son entrée : on la lui fixe avant de changer celle de l'entrée
    for entree in avant.get("inputs") or []:
        if entree.get("username") in changements:
            for alias in entree.get("aliases") or []:
                if alias.get("username") and not alias.get("url") and alias["username"] not in changements:
                    neuf, _ = remplacer_url(neuf, alias["username"], entree.get("url"))
    attendu = {}
    for utilisateur, (nom, urls) in changements.items():
        if len(urls) > 1:
            fournisseur = nom_provider(nom)
            neuf = ecrire_provider(neuf, fournisseur, urls)
            cible = f"provider://{fournisseur}"
        else:
            cible = urls[0]
        neuf, _ancienne = remplacer_url(neuf, utilisateur, cible)
        attendu[utilisateur] = (cible, urls)
    doc = yaml.safe_load(neuf)
    providers = {p.get("name"): p.get("urls") for p in doc.get("provider") or [] if isinstance(p, dict)}
    for utilisateur, (cible, urls) in attendu.items():
        if _url_du_compte(doc, utilisateur) != cible:
            raise ValueError(f"vérification échouée pour {utilisateur}")
        if cible.startswith("provider://") and providers.get(cible[len("provider://"):]) != urls:
            raise ValueError(f"vérification de la liste d'URL échouée pour {utilisateur}")
    # rien d'autre ne doit avoir changé
    for cle in set(avant) | set(doc):
        if cle not in ("provider", "inputs") and avant.get(cle) != doc.get(cle):
            raise ValueError(f"vérification échouée : la section {cle} aurait changé")
    dossier = os.path.join(DONNEES, "sauvegardes")
    os.makedirs(dossier, exist_ok=True)
    copie = os.path.join(dossier, time.strftime("source-%Y%m%d-%H%M%S.yml"))
    shutil.copyfile(chemin, copie)
    with open(chemin, "r+", encoding="utf-8") as f:
        f.seek(0)
        f.write(neuf)
        f.truncate()
    return copie


# -- Docker ----------------------------------------------------------------------------------------------------------
class _ConnexionUnix(http.client.HTTPConnection):
    def __init__(self, chemin, delai=60):
        super().__init__("localhost", timeout=delai)
        self._chemin = chemin

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._chemin)


def docker_disponible():
    """Vrai si le socket Docker est monté et répond, et si le conteneur de Tuliprox existe."""
    if not os.path.exists(DOCKER_SOCKET):
        return False
    try:
        c = _ConnexionUnix(DOCKER_SOCKET, delai=3)
        c.request("GET", f"/containers/{TULIPROX_CONTENEUR}/json")
        ok = c.getresponse().status == 200
        c.close()
        return ok
    except OSError:
        return False


def redemarrer_tuliprox():
    """Redémarre le conteneur de Tuliprox par le socket Docker. (ok, message)"""
    if not os.path.exists(DOCKER_SOCKET):
        return False, f"socket Docker absent ({DOCKER_SOCKET})"
    try:
        c = _ConnexionUnix(DOCKER_SOCKET, delai=90)
        c.request("POST", f"/containers/{urllib.parse.quote(TULIPROX_CONTENEUR)}/restart?t=10")
        rep = c.getresponse()
        corps = rep.read().decode("utf-8", "replace")
        c.close()
    except OSError as e:
        return False, f"Docker injoignable : {e}"
    if rep.status == 204:
        return True, f"conteneur {TULIPROX_CONTENEUR} redémarré"
    return False, f"Docker a refusé le redémarrage (HTTP {rep.status}) : {corps[:200]}"
