"""Mesure d'une source : on la lit vraiment chez le fournisseur, comme Tuliprox le ferait pour un spectateur.

Le flux HTTP est lu ici (pour savoir à la milliseconde quand les données arrivent ou s'arrêtent) et passé à ffmpeg,
qui compte les images reçues. On en tire, en temps d'horloge :
  - le délai avant la première image ;
  - la fin de la « rafale » de démarrage (le fournisseur envoie d'abord vite quelques secondes d'avance) ;
  - après la rafale, la pire vitesse tenue sur 15 s glissantes (1.0 = temps réel) : sous 0.9, Tuliprox change de
    source (slow_source_pct) ;
  - les coupures (plus de données pendant 8 s : Tuliprox change aussi de source) ;
  - les gels qu'un lecteur parti avec 3 s d'avance aurait subis ;
et, sur un échantillon du début, le codec, la résolution, les images/s, les débits vidéo et audio.
"""
import json
import os
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass

from .hls import ErreurHLS, LecteurHLS, est_hls

_OUVREUR = urllib.request.build_opener(urllib.request.ProxyHandler({}))

METHODE = 2               # à augmenter quand la façon de mesurer change : une analyse interrompue repart alors de zéro
AVANCE_LECTEUR_S = 3.0     # avance avec laquelle Tuliprox lance le lecteur (shared_burst_secs)
RELANCE_LECTEUR_S = 2.0    # un lecteur qui a gelé repart quand il a de nouveau 2 s d'avance
FENETRE_VITESSE_S = 15.0   # comme slow_source_secs de Tuliprox
TOLERANCE_FENETRE_S = 3.0  # retard toléré sur l'arrivée qui ferme une fenêtre de vitesse


@dataclass
class Mesure:
    url_ok: bool = False
    http: int = 0
    erreur: str = ""
    interrompue: bool = False          # arrêtée parce que quelqu'un s'est mis à regarder : à rejouer
    demarrage_s: float = None          # requête -> première image
    duree_s: float = 0.0               # durée de lecture, en temps d'horloge
    fin_rafale_s: float = None
    vitesse_min: float = None          # pire vitesse sur 15 s glissantes après la rafale
    vitesse_moy: float = None
    coupure: str = ""                  # "plus de données", "fin du flux", ""
    gels: int = 0
    gel_total_s: float = 0.0
    octets: int = 0
    vcodec: str = ""
    largeur: int = 0
    hauteur: int = 0
    ips: float = 0.0
    vkbps: int = 0
    acodec: str = ""
    aprofil: str = ""
    akbps: int = 0
    acanaux: int = 0
    pistes_audio: int = 0

    def dict(self):
        return asdict(self)


# -- analyse (pure, testée seule) ----------------------------------------------------------------------------------
def _media_a(points, t):
    """Secondes de vidéo reçues à l'instant t (fonction en escalier)."""
    m = 0.0
    for ti, mi in points:
        if ti > t:
            break
        m = mi
    return m


def _pente(serie):
    """Pente de la droite des moindres carrés (secondes de vidéo par seconde) : un paquet un peu en avance ou en
    retard la déplace à peine, alors qu'il fausse un calcul entre deux instants."""
    n = len(serie)
    mt = sum(t for t, _m in serie) / n
    mm = sum(m for _t, m in serie) / n
    var = sum((t - mt) ** 2 for t, _m in serie)
    return sum((t - mt) * (m - mm) for t, m in serie) / var if var else 0.0


def analyser(points, fin_s, rafale_max_s=30.0, avance_s=AVANCE_LECTEUR_S, relance_s=RELANCE_LECTEUR_S,
             fenetre_s=FENETRE_VITESSE_S):
    """points : [(instant en s depuis la requête, secondes de vidéo reçues)], croissants."""
    res = {"fin_rafale_s": None, "vitesse_min": None, "vitesse_moy": None, "gels": 0, "gel_total_s": 0.0}
    points = [(t, m) for t, m in points if m > 0]
    if not points:
        return res
    t1 = points[0][0]
    # fin de la rafale : la première fenêtre de 2 s où le débit retombe sous 1.3x le temps réel
    fin_rafale = None
    k = t1 + 1.0
    limite = min(t1 + rafale_max_s, fin_s - 2.0)
    while k <= limite:
        if (_media_a(points, k + 2.0) - _media_a(points, k)) / 2.0 <= 1.3:
            fin_rafale = k
            break
        k += 0.5
    if fin_rafale is None:
        fin_rafale = min(t1 + rafale_max_s, fin_s)
    res["fin_rafale_s"] = round(fin_rafale, 1)
    duree = fin_s - fin_rafale
    if duree >= 5:
        arrivees, m_prec = [], None              # instants où de la vidéo arrive
        for t, m in points:
            if m_prec is None or m > m_prec:
                arrivees.append((t, m))
            m_prec = m
        arrivees = [a for a in arrivees if a[0] >= fin_rafale]
        # Vitesse moyenne d'une arrivée à l'autre : un flux livré par paquets (segments HLS, progression de ffmpeg)
        # mesuré depuis un instant quelconque serait faussé d'un paquet. Si plus rien n'arrive à la fin, l'attente compte.
        if len(arrivees) >= 3 and arrivees[-1][0] - arrivees[0][0] >= 5:
            serie = list(arrivees)
            if fin_s - arrivees[-1][0] > TOLERANCE_FENETRE_S:
                serie.append((fin_s, arrivees[-1][1]))
            res["vitesse_moy"] = round(_pente(serie), 3)
        else:
            res["vitesse_moy"] = round((_media_a(points, fin_s) - _media_a(points, fin_rafale)) / duree, 3)
        # Pire vitesse sur ~15 s, mesurée d'une arrivée de données à une autre : beaucoup de fournisseurs livrent
        # le flux par segments de quelques secondes, une fenêtre fixe tomberait entre deux segments et sous-estimerait.
        # Un segment livré un peu en retard (rechargement de playlist, réseau) ferait croire à une source lente : la
        # fenêtre peut se finir sur l'arrivée suivante ou l'une des ~3 s suivantes, la plus favorable. Une source
        # vraiment lente l'est sur toutes. La fin de la mesure ne compte que si plus rien n'arrive depuis ~3 s.
        fenetre = min(fenetre_s, duree)
        pire, j = None, 0
        for i, (ti, mi) in enumerate(arrivees):
            j = max(j, i + 1)
            while j < len(arrivees) and arrivees[j][0] - ti < fenetre:
                j += 1
            if j < len(arrivees):
                v = max((mk - mi) / (tk - ti) for k, (tk, mk) in enumerate(arrivees[j:])
                        if k <= 1 or tk - ti < fenetre + TOLERANCE_FENETRE_S)
            elif fin_s - ti >= fenetre and fin_s - arrivees[-1][0] > TOLERANCE_FENETRE_S:
                v = (_media_a(points, fin_s) - mi) / (fin_s - ti)     # plus rien n'arrive jusqu'à la fin
            else:
                break
            pire = v if pire is None else min(pire, v)
        if pire is None:
            pire = res["vitesse_moy"]
        res["vitesse_min"] = round(pire, 3)
    # lecteur simulé : il démarre dès qu'il a `avance_s` secondes de vidéo (la rafale du début lui fait une
    # réserve, comme avec Tuliprox), lit en temps réel et repart après un gel quand il a `relance_s` d'avance
    depart = next(((t, m) for t, m in points if m >= avance_s), None)
    if depart is None:
        res["gel_total_s"] = round(res["gel_total_s"], 1)
        return res
    fin_rafale_sim = depart[0]
    m_b = depart[1]
    lecture = 0.0
    en_lecture, debut_gel, t_prec, m_prec = True, None, fin_rafale_sim, m_b
    evenements = [(t, m) for t, m in points if t > fin_rafale_sim] + [(fin_s, None)]
    for t, m in evenements:
        if en_lecture:
            # la vidéo disponible reste m_prec jusqu'à t : le lecteur la rattrape-t-il avant ?
            if lecture + (t - t_prec) >= m_prec:
                debut_gel = t_prec + max(0.0, m_prec - lecture)
                lecture = m_prec
                en_lecture = False
                res["gels"] += 1
            else:
                lecture += t - t_prec
        if m is not None:
            m_prec = max(m_prec, m)
            if not en_lecture and m_prec - lecture >= relance_s:
                res["gel_total_s"] += t - debut_gel
                en_lecture, debut_gel = True, None
        t_prec = t
    if not en_lecture and debut_gel is not None:
        res["gel_total_s"] += fin_s - debut_gel
    res["gel_total_s"] = round(res["gel_total_s"], 1)
    return res


# -- informations média --------------------------------------------------------------------------------------------
def _sonder(fichier):
    """Codec, résolution, images/s et débits réels, sur l'échantillon du début du flux."""
    info = {}
    try:
        p = subprocess.run(
            ["ffprobe", "-v", "error", "-of", "json",
             "-show_entries", "stream=index,codec_type,codec_name,profile,width,height,r_frame_rate,avg_frame_rate,channels",
             "-show_entries", "packet=stream_index,size,pts_time", fichier],
            capture_output=True, timeout=60)
        doc = json.loads(p.stdout or b"{}")
    except (subprocess.TimeoutExpired, ValueError, OSError):
        return info
    flux = {s["index"]: s for s in doc.get("streams", [])}
    tailles, bornes = {}, {}
    for pk in doc.get("packets", []):
        i = pk.get("stream_index")
        try:
            t = float(pk.get("pts_time"))
        except (TypeError, ValueError):
            continue
        tailles[i] = tailles.get(i, 0) + int(pk.get("size", 0))
        a, b = bornes.get(i, (t, t))
        bornes[i] = (min(a, t), max(b, t))

    def kbps(i):
        a, b = bornes.get(i, (0, 0))
        return round(tailles.get(i, 0) * 8 / 1000 / (b - a)) if b - a >= 1 else 0

    videos = [s for s in flux.values() if s.get("codec_type") == "video" and s.get("width")]
    audios = [s for s in flux.values() if s.get("codec_type") == "audio"]
    if videos:
        v = max(videos, key=lambda s: tailles.get(s["index"], 0))
        num, _, den = (v.get("avg_frame_rate") or v.get("r_frame_rate") or "0/1").partition("/")
        try:
            ips = float(num) / float(den or 1)
        except (ValueError, ZeroDivisionError):
            ips = 0.0
        if not 5 <= ips <= 120:
            num, _, den = (v.get("r_frame_rate") or "0/1").partition("/")
            try:
                ips = float(num) / float(den or 1)
            except (ValueError, ZeroDivisionError):
                ips = 0.0
        info.update(vcodec=v.get("codec_name", ""), largeur=int(v.get("width") or 0), hauteur=int(v.get("height") or 0),
                    ips=round(ips, 2), vkbps=kbps(v["index"]))
    if audios:
        a = max(audios, key=lambda s: tailles.get(s["index"], 0))
        info.update(acodec=a.get("codec_name", ""), aprofil=a.get("profile", "") or "", akbps=kbps(a["index"]),
                    acanaux=int(a.get("channels") or 0), pistes_audio=len(audios))
    return info


# -- mesure ----------------------------------------------------------------------------------------------------------
def mesurer(url, *, observation_s=40, rafale_max_s=30, demarrage_max_s=12, sans_donnees_s=8,
            user_agent="VLC/3.0.16 LibVLC/3.0.16", arreter=None, echantillon_octets=6_000_000, sonder=True):
    """Lit la source pendant la rafale puis `observation_s` secondes. `arreter` (threading.Event) interrompt."""
    arreter = arreter or threading.Event()
    m = Mesure()
    t0 = time.monotonic()
    req = urllib.request.Request(url, headers={"User-Agent": user_agent, "Accept": "*/*", "Connection": "close",
                                               "Icy-MetaData": "1"})
    try:
        rep = _OUVREUR.open(req, timeout=sans_donnees_s)
    except urllib.error.HTTPError as e:
        m.http, m.erreur = e.code, f"refusée par le fournisseur (HTTP {e.code})"
        m.duree_s = round(time.monotonic() - t0, 1)
        return m
    except (urllib.error.URLError, OSError) as e:
        m.erreur = f"connexion impossible : {getattr(e, 'reason', e)}"
        m.duree_s = round(time.monotonic() - t0, 1)
        return m
    m.http, m.url_ok = rep.status, True

    format_entree, fenetre_s = "mpegts", FENETRE_VITESSE_S
    if est_hls(rep.geturl(), rep.headers.get("Content-Type", "")):
        # source HLS (listes M3U publiques) : les segments sont enchaînés comme un flux continu
        try:
            texte = rep.read(2_000_000).decode("utf-8", "replace")
            rep.close()
            rep = LecteurHLS(rep.geturl(), texte, _OUVREUR, req.headers, delai_s=sans_donnees_s)
        except urllib.error.HTTPError as e:
            m.http, m.url_ok, m.erreur = e.code, False, f"playlist HLS refusée (HTTP {e.code})"
        except (ErreurHLS, urllib.error.URLError, OSError, ValueError) as e:
            m.erreur = f"HLS : {getattr(e, 'reason', e)}"
        if m.erreur:
            m.duree_s = round(time.monotonic() - t0, 1)
            return m
        sans_donnees_s = rep.delai_s
        format_entree, fenetre_s = rep.format, max(FENETRE_VITESSE_S, 3 * rep.cible_s)

    fd, echantillon = tempfile.mkstemp(suffix=".ts" if format_entree == "mpegts" else ".mp4")
    os.close(fd)
    ff = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostats", "-progress", "pipe:1", "-stats_period", "0.5",
         "-f", format_entree, "-i", "pipe:0", "-map", "0:v?", "-map", "0:a?", "-c", "copy", "-f", "null", "-"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    verrou = threading.Lock()
    etat = {"octets": 0, "derniere_donnee": time.monotonic(), "fin": None}
    brut = []          # (instant, images, temps de sortie en s)

    def lire_reseau():
        ecrit = 0
        try:
            with open(echantillon, "wb") as f:
                while not arreter.is_set() and etat["fin"] is None:
                    try:
                        bloc = rep.read1(65536)
                    except (socket.timeout, TimeoutError):
                        etat["fin"] = "plus de données"
                        break
                    except (OSError, ValueError, AttributeError):
                        # AttributeError : la réponse vient d'être fermée par la fin de la mesure
                        etat["fin"] = etat["fin"] or "fin du flux"
                        break
                    if not bloc:
                        etat["fin"] = "fin du flux"
                        break
                    with verrou:
                        etat["octets"] += len(bloc)
                        etat["derniere_donnee"] = time.monotonic()
                    if ecrit < echantillon_octets:
                        f.write(bloc[:echantillon_octets - ecrit])
                        ecrit += min(len(bloc), echantillon_octets - ecrit)
                    try:
                        ff.stdin.write(bloc)
                    except (BrokenPipeError, OSError, ValueError):
                        etat["fin"] = "illisible"
                        break
        finally:
            try:
                ff.stdin.close()
            except OSError:
                pass

    def lire_progression():
        courant = {}
        for ligne in ff.stdout:
            cle, _, val = ligne.decode("ascii", "replace").strip().partition("=")
            if cle in ("frame", "out_time_us"):
                courant[cle] = val
            elif cle == "progress":
                try:
                    images = int(courant.get("frame", "0") or 0)
                    sortie = int(courant.get("out_time_us", "0")) / 1e6 if courant.get("out_time_us", "N/A") != "N/A" else 0.0
                except ValueError:
                    continue
                with verrou:
                    brut.append((time.monotonic() - t0, images, sortie))

    fil_reseau = threading.Thread(target=lire_reseau, daemon=True)
    fil_progres = threading.Thread(target=lire_progression, daemon=True)
    fil_reseau.start()
    fil_progres.start()

    def points_media():
        """Secondes de vidéo reçues : images ÷ images/s, insensible aux sauts d'horodatage des flux IPTV."""
        with verrou:
            b = list(brut)
        cadences = []
        for (_t0, i0, s0), (_t1, i1, s1) in zip(b, b[1:]):
            if i1 > i0 and 0.2 < s1 - s0 < 5:
                cadences.append((i1 - i0) / (s1 - s0))
        if cadences:
            cadences.sort()
            ips = cadences[len(cadences) // 2]
            return [(t, i / ips) for t, i, _s in b]
        pts, haut = [], 0.0
        for t, _i, s in b:                      # pas de vidéo : temps de sortie, en ignorant les sauts
            haut = max(haut, s)
            pts.append((t, haut))
        return pts

    fin_rafale = None
    premiere_image = None
    try:
        while True:
            time.sleep(0.25)
            maintenant = time.monotonic() - t0
            if arreter.is_set():
                m.interrompue = True
                break
            if etat["fin"]:
                m.coupure = etat["fin"]
                break
            with verrou:
                silence = time.monotonic() - etat["derniere_donnee"]
            if silence >= sans_donnees_s:
                m.coupure = "plus de données"
                break
            pts = points_media()
            if premiere_image is None:
                premiere_image = next((t for t, x in pts if x > 0), None)
                if premiere_image is None:
                    if maintenant > demarrage_max_s:
                        m.erreur = f"aucune image après {demarrage_max_s} s"
                        break
                    continue
            if fin_rafale is None:
                if maintenant - premiere_image >= rafale_max_s:
                    fin_rafale = maintenant
                elif maintenant - premiere_image >= 3:
                    r = analyser(pts, maintenant, rafale_max_s, fenetre_s=fenetre_s)
                    if r["fin_rafale_s"] is not None and r["fin_rafale_s"] < maintenant - 2.5:
                        fin_rafale = r["fin_rafale_s"]
            if fin_rafale is not None and maintenant - fin_rafale >= observation_s:
                break
    finally:
        fin_s = time.monotonic() - t0
        try:
            rep.close()                      # libère tout de suite la connexion chez le fournisseur
        except OSError:
            pass
        etat["fin"] = etat["fin"] or "arrêt"
        fil_reseau.join(timeout=10)
        try:
            ff.wait(timeout=10)
        except subprocess.TimeoutExpired:
            ff.kill()
            ff.wait()
        fil_progres.join(timeout=5)

    m.duree_s = round(fin_s, 1)
    m.octets = etat["octets"]
    pts = points_media()
    premiere_image = next((t for t, x in pts if x > 0), None)
    if premiere_image is not None:
        m.demarrage_s = round(premiere_image, 1)
        if m.coupure == "plus de données":
            # le lecteur ne s'en aperçoit qu'à la fin de son avance : on compte le gel jusqu'au délai de coupure
            fin_s = max(fin_s, etat["derniere_donnee"] - t0 + sans_donnees_s)
        m.__dict__.update(analyser(pts, fin_s, rafale_max_s, fenetre_s=fenetre_s))
    elif not m.erreur and not m.interrompue:
        m.erreur = "aucune image reçue" + (f" ({m.coupure})" if m.coupure else "")
    if sonder and not m.interrompue and os.path.getsize(echantillon) > 100_000:
        m.__dict__.update(_sonder(echantillon))
    try:
        os.unlink(echantillon)
    except OSError:
        pass
    return m


def note_lente(vitesse, vitesse_min):
    """Une source juste sous le seuil (0,89x) garde 0,6 ; une source à 0,5x ou moins, inregardable, vaut 0."""
    if vitesse_min <= 0.5:
        return 0.6
    return round(0.6 * min(1.0, max(0.0, (vitesse - 0.5) / (vitesse_min - 0.5))), 2)


def noter(m: Mesure, vitesse_min):
    """(note de 0 à 1, verdict lisible). None si la mesure ne compte pas (interrompue)."""
    if m.interrompue:
        return None, "interrompue (quelqu'un regarde)"
    if m.erreur:
        return 0.0, m.erreur
    if m.demarrage_s is None:
        return 0.0, "aucune image"
    if m.coupure in ("plus de données", "fin du flux", "illisible"):
        return 0.0, f"coupure ({m.coupure}) après {m.duree_s:.0f} s"
    if m.vitesse_min is not None and m.vitesse_min < vitesse_min:
        return note_lente(m.vitesse_min, vitesse_min), f"trop lente ({m.vitesse_min:.2f}x) : Tuliprox changerait de source"
    if m.gels:
        return 0.6, f"{m.gels} gel(s), {m.gel_total_s} s"
    return 1.0, "parfaite"
