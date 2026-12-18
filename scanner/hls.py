"""Lecture d'une source HLS (.m3u8) comme le ferait un lecteur : la mesure reçoit les segments bout à bout.

Les sources des listes M3U publiques (iptv-org…) sont presque toutes en HLS : une playlist qui donne les derniers
segments de quelques secondes, rechargée en continu. `LecteurHLS` se comporte comme la réponse HTTP d'un flux
MPEG-TS continu (méthode `read1`) : la mesure (mesure.py) le lit sans savoir qu'il s'agit de HLS.

Comme un lecteur, il choisit la meilleure qualité de la playlist principale, démarre 3 segments avant le direct
(la « rafale » du début), puis attend chaque nouveau segment.
"""
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

SEGMENTS_AVANT_DIRECT = 3
TAILLE_MAX_PLAYLIST = 2_000_000


class ErreurHLS(Exception):
    pass


def est_hls(url, type_contenu=""):
    type_contenu = (type_contenu or "").lower()
    return "mpegurl" in type_contenu or urllib.parse.urlsplit(url).path.lower().endswith(".m3u8")


def _attributs(texte):
    return {m.group(1): m.group(2).strip('"') for m in re.finditer(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', texte)}


def analyser_playlist(texte, base):
    """Playlist principale -> {"variantes": [(débit, url, attributs)]} ; playlist de segments -> détails."""
    lignes = [l.strip() for l in texte.splitlines() if l.strip()]
    if not lignes or not lignes[0].startswith("#EXTM3U"):
        raise ErreurHLS("playlist HLS illisible")
    variantes, segments = [], []
    res = {"variantes": variantes, "segments": segments, "sequence": 0, "cible_s": 6.0, "fin": False,
           "init": None, "chiffre": False}
    attente_variante, duree = None, None
    for l in lignes[1:]:
        if l.startswith("#EXT-X-STREAM-INF:"):
            attente_variante = _attributs(l.split(":", 1)[1])
        elif l.startswith("#EXT-X-TARGETDURATION:"):
            try:
                res["cible_s"] = max(1.0, float(l.split(":", 1)[1]))
            except ValueError:
                pass
        elif l.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                res["sequence"] = int(l.split(":", 1)[1])
            except ValueError:
                pass
        elif l.startswith("#EXT-X-ENDLIST"):
            res["fin"] = True
        elif l.startswith("#EXT-X-MAP:"):
            uri = _attributs(l.split(":", 1)[1]).get("URI")
            if uri:
                res["init"] = urllib.parse.urljoin(base, uri)
        elif l.startswith("#EXT-X-KEY:"):
            if _attributs(l.split(":", 1)[1]).get("METHOD", "NONE") != "NONE":
                res["chiffre"] = True
        elif l.startswith("#EXTINF:"):
            try:
                duree = float(l.split(":", 1)[1].split(",")[0])
            except ValueError:
                duree = res["cible_s"]
        elif not l.startswith("#"):
            url = urllib.parse.urljoin(base, l)
            if attente_variante is not None:
                try:
                    debit = int(attente_variante.get("BANDWIDTH") or 0)
                except ValueError:
                    debit = 0
                variantes.append((debit, url, attente_variante))
                attente_variante = None
            else:
                segments.append((res["sequence"] + len(segments), url, duree or res["cible_s"]))
                duree = None
    return res


class LecteurHLS:
    """Interface minimale d'une réponse HTTP (status, read1, close) qui enchaîne les segments d'un direct HLS."""

    def __init__(self, url, texte, ouvreur, entetes, delai_s=8):
        self._ouvreur, self._entetes, self._delai = ouvreur, dict(entetes), delai_s
        self.debit_annonce = 0
        self.status = 200
        self._ferme = False
        pl = analyser_playlist(texte, url)
        if pl["variantes"]:
            debit, url, _attr = max(pl["variantes"], key=lambda v: v[0])
            self.debit_annonce = debit
            pl = analyser_playlist(self._lire_texte(url), url)
            if pl["variantes"]:
                raise ErreurHLS("playlist HLS imbriquée")
        if pl["chiffre"]:
            raise ErreurHLS("flux HLS chiffré")
        if not pl["segments"]:
            raise ErreurHLS("playlist HLS sans segment")
        self.url_playlist = url
        self.cible_s = pl["cible_s"]
        # un segment de quelques secondes arrive d'un coup, puis plus rien jusqu'au suivant : c'est normal
        self.delai_s = self._delai = max(delai_s, 3 * self.cible_s)
        self.format = "mov" if pl["init"] else "mpegts"
        self._a_lire = []                    # segments (séquence, url) pas encore lus
        self._derniere_seq = None
        self._tampon = b""
        self._segment = None
        self._prochain_rechargement = 0.0
        if pl["init"]:
            self._tampon = self._lire_octets(pl["init"])
        depart = pl["segments"] if pl["fin"] else pl["segments"][-SEGMENTS_AVANT_DIRECT:]
        self._ajouter(depart)
        self._fin = pl["fin"]
        self._programmer()

    # -- réseau -----------------------------------------------------------------------------------------------
    def _ouvrir(self, url):
        req = urllib.request.Request(url, headers=self._entetes)
        return self._ouvreur.open(req, timeout=self._delai)

    def _lire_octets(self, url, maxi=None):
        with self._ouvrir(url) as rep:
            return rep.read(maxi) if maxi else rep.read()

    def _lire_texte(self, url):
        return self._lire_octets(url, TAILLE_MAX_PLAYLIST).decode("utf-8", "replace")

    # -- playlist ---------------------------------------------------------------------------------------------
    def _ajouter(self, segments):
        for seq, url, _duree in segments:
            if self._derniere_seq is None or seq > self._derniere_seq:
                self._a_lire.append((seq, url))
                self._derniere_seq = seq

    def _programmer(self):
        # rechargement toutes les demi-durées de segment, comme le recommande la norme quand rien n'a changé
        self._prochain_rechargement = time.monotonic() + max(0.5, self.cible_s / 2)

    def _recharger(self):
        pl = analyser_playlist(self._lire_texte(self.url_playlist), self.url_playlist)
        self._ajouter(pl["segments"])
        self._fin = pl["fin"]
        self._programmer()

    # -- lecture ----------------------------------------------------------------------------------------------
    def read1(self, n=65536):
        if self._ferme:
            raise ValueError("lecteur fermé")
        attente_depuis = time.monotonic()
        while True:
            if self._ferme:
                raise ValueError("lecteur fermé")
            if self._tampon:
                bloc, self._tampon = self._tampon[:n], self._tampon[n:]
                return bloc
            if self._segment is not None:
                bloc = self._segment.read1(n)
                if bloc:
                    return bloc
                self._segment.close()
                self._segment = None
                attente_depuis = time.monotonic()
                continue
            if self._a_lire:
                _seq, url = self._a_lire.pop(0)
                try:
                    self._segment = self._ouvrir(url)
                except urllib.error.HTTPError as e:
                    if e.code in (404, 410):
                        continue                 # segment déjà retiré du serveur : le lecteur passe au suivant
                    raise OSError(f"segment refusé (HTTP {e.code})") from None
                continue
            if self._fin:
                return b""
            if time.monotonic() - attente_depuis >= self._delai:
                raise socket.timeout("aucun nouveau segment")
            if time.monotonic() >= self._prochain_rechargement:
                try:
                    self._recharger()
                except urllib.error.HTTPError as e:
                    raise OSError(f"playlist refusée (HTTP {e.code})") from None
                except ErreurHLS as e:
                    raise OSError(str(e)) from None
                continue
            time.sleep(0.2)

    def close(self):
        self._ferme = True
        if self._segment is not None:
            try:
                self._segment.close()
            except OSError:
                pass
