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


def lire_liste(texte):
    """« utilisateur motdepasse url1 url2… », un compte par ligne (virgules, « || » et « = » tolérés)."""
    comptes = []
    for ligne in (texte or "").splitlines():
        ligne = ligne.split("#", 1)[0].strip()
        if not ligne:
            continue
        mots = [m for m in re.split(r"[\s,;|]+", ligne) if m]
        urls = [normaliser(m) for m in mots if re.match(r"^(https?://|[\w-]+\.[\w.-]+)", m) and "." in m]
        etiquettes = {"username", "user", "utilisateur", "password", "pass", "mdp", "account", "compte", "url", "host",
                      "remark", "api", "xc", "=", "-", "main", "alternative"}
        autres = [m for m in mots if normaliser(m) not in urls and m.lower().rstrip(":=") not in etiquettes
                  and not m.endswith(("=", ":"))]
        if not urls:
            continue
        # texte du revendeur : « Username = x || Password = y » (ou « Account: x Password: y »)
        u = (re.search(r"\b(?:username|user|utilisateur)\s*[:=]\s*([^\s|,;]+)", ligne, re.I)
             or re.search(r"\b(?:account|compte)\s*[:=]\s*([^\s|,;]+)", ligne, re.I))
        p = re.search(r"\b(?:password|pass|mdp|mot de passe)\s*[:=]\s*([^\s|,;]+)", ligne, re.I)
        if u and p:
            utilisateur, mot_de_passe = u.group(1), p.group(1)
        elif len(autres) >= 2:
            utilisateur, mot_de_passe = autres[0], autres[1]
        else:
            continue
        comptes.append({"utilisateur": utilisateur, "mot_de_passe": mot_de_passe, "urls": list(dict.fromkeys(urls))})
    return comptes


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
        return {"ok": False, "erreur": f"HTTP {e.code}"}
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


def latence(url, utilisateur, mot_de_passe, essais=5):
    """Temps de réponse médian de l'API (ms) : un « ping » applicatif, le vrai ping étant souvent bloqué."""
    temps = []
    for _ in range(essais):
        r = connexion(url, utilisateur, mot_de_passe, delai=8)
        if r.get("ok"):
            temps.append(r["ms"])
        time.sleep(0.3)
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


def modifier_source_yml(chemin, changements):
    """changements : {utilisateur: nouvelle URL}. Sauvegarde, modifie sur place (montage d'un fichier), vérifie."""
    with open(chemin, encoding="utf-8") as f:
        texte = f.read()
    neuf = texte
    for utilisateur, url in changements.items():
        neuf, _ancienne = remplacer_url(neuf, utilisateur, url)
    doc = yaml.safe_load(neuf)
    for utilisateur, url in changements.items():
        if _url_du_compte(doc, utilisateur) != url:
            raise ValueError(f"vérification échouée pour {utilisateur}")
    dossier = os.path.join(DONNEES, "sauvegardes")
    os.makedirs(dossier, exist_ok=True)
    copie = os.path.join(dossier, time.strftime("source-%Y%m%d-%H%M%S.yml"))
    shutil.copyfile(chemin, copie)
    with open(chemin, "r+", encoding="utf-8") as f:     # sur place : un fichier monté seul ne se remplace pas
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
