"""Historique des tests et des pannes réelles (SQLite, dans /data)."""
import json
import os
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS tests (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    entree TEXT NOT NULL,
    stream_id TEXT NOT NULL,
    compte TEXT,
    genre TEXT NOT NULL,            -- complet, controle
    note REAL NOT NULL,             -- 0..1
    poids REAL NOT NULL,
    verdict TEXT,
    mesure TEXT                      -- JSON de la mesure
);
CREATE INDEX IF NOT EXISTS tests_source ON tests (entree, stream_id, ts);
CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    entree TEXT NOT NULL,
    stream_id TEXT NOT NULL,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS incidents_source ON incidents (entree, stream_id, ts);
CREATE TABLE IF NOT EXISTS etat (cle TEXT PRIMARY KEY, valeur TEXT);
"""

CONSERVATION_JOURS = 60


class Base:
    def __init__(self, chemin):
        os.makedirs(os.path.dirname(chemin) or ".", exist_ok=True)
        self._cx = sqlite3.connect(chemin, check_same_thread=False, isolation_level=None)
        self._cx.execute("PRAGMA journal_mode=WAL")
        self._cx.executescript(SCHEMA)
        self._verrou = threading.Lock()
        self.purger()

    def _ex(self, sql, args=()):
        with self._verrou:
            return self._cx.execute(sql, args).fetchall()

    def purger(self):
        limite = time.time() - CONSERVATION_JOURS * 86400
        self._ex("DELETE FROM tests WHERE ts < ?", (limite,))
        self._ex("DELETE FROM incidents WHERE ts < ?", (limite,))

    def vider(self):
        """Efface l'historique des tests et des pannes (les réglages sont gardés)."""
        self._ex("DELETE FROM tests")
        self._ex("DELETE FROM incidents")
        for cle in ("dernier_complet", "dernier_controle", "nuit_faite", "analyse_en_cours"):
            self._ex("DELETE FROM etat WHERE cle=?", (cle,))

    def ajouter_test(self, entree, stream_id, compte, genre, note, poids, verdict, mesure):
        self._ex("INSERT INTO tests (ts, entree, stream_id, compte, genre, note, poids, verdict, mesure) "
                 "VALUES (?,?,?,?,?,?,?,?,?)",
                 (time.time(), entree, str(stream_id), compte, genre, note, poids, verdict, json.dumps(mesure)))

    def ajouter_incident(self, entree, stream_id, detail):
        self._ex("INSERT INTO incidents (ts, entree, stream_id, detail) VALUES (?,?,?,?)",
                 (time.time(), entree, str(stream_id), detail))

    def observations(self, avec_incidents=True):
        """{(entrée, id): [(ts, note, poids)]} : tests, et pannes réelles (note 0, poids 1)."""
        obs = {}
        for e, s, ts, note, poids in self._ex("SELECT entree, stream_id, ts, note, poids FROM tests"):
            obs.setdefault((e, s), []).append((ts, note, poids))
        if avec_incidents:
            for e, s, ts in self._ex("SELECT entree, stream_id, ts FROM incidents"):
                obs.setdefault((e, s), []).append((ts, 0.0, 1.0))
        return obs

    def dernieres_infos(self):
        """Dernière mesure complète réussie (codec, débits…) et dernier test de chaque source."""
        infos, derniers = {}, {}
        for e, s, ts, genre, note, verdict, mesure in self._ex(
                "SELECT entree, stream_id, ts, genre, note, verdict, mesure FROM tests ORDER BY ts"):
            m = json.loads(mesure or "{}")
            derniers[(e, s)] = {"ts": ts, "genre": genre, "note": note, "verdict": verdict}
            if m.get("vcodec") or m.get("acodec"):
                infos[(e, s)] = m
        return infos, derniers

    def nb_incidents(self, depuis):
        compte = {}
        for e, s, n in self._ex("SELECT entree, stream_id, COUNT(*) FROM incidents WHERE ts >= ? GROUP BY 1, 2",
                                (depuis,)):
            compte[(e, s)] = n
        return compte

    def historique(self, entree, stream_id, limite=30):
        lignes = self._ex("SELECT ts, genre, compte, note, verdict, mesure FROM tests WHERE entree=? AND stream_id=? "
                          "ORDER BY ts DESC LIMIT ?", (entree, str(stream_id), limite))
        inc = self._ex("SELECT ts, detail FROM incidents WHERE entree=? AND stream_id=? ORDER BY ts DESC LIMIT ?",
                       (entree, str(stream_id), limite))
        return {"tests": [{"ts": ts, "genre": g, "compte": c, "note": n, "verdict": v, "mesure": json.loads(m or "{}")}
                          for ts, g, c, n, v, m in lignes],
                "incidents": [{"ts": ts, "detail": d} for ts, d in inc]}

    def tests_depuis(self, depuis, genre="complet"):
        """[(ts, entrée, id, compte, note, verdict, mesure)] des tests d'un genre depuis `depuis`, du plus ancien au
        plus récent."""
        return [(ts, e, s, c, n, v, json.loads(m or "{}")) for ts, e, s, c, n, v, m in self._ex(
            "SELECT ts, entree, stream_id, compte, note, verdict, mesure FROM tests WHERE ts >= ? AND genre=? ORDER BY ts",
            (depuis, genre))]

    def incidents_depuis(self, depuis):
        return self._ex("SELECT ts, entree, stream_id FROM incidents WHERE ts >= ?", (depuis,))

    def premier_test(self):
        r = self._ex("SELECT MIN(ts) FROM tests")
        return r[0][0] if r and r[0][0] else None

    def lire(self, cle, defaut=None):
        r = self._ex("SELECT valeur FROM etat WHERE cle=?", (cle,))
        return json.loads(r[0][0]) if r else defaut

    def ecrire(self, cle, valeur):
        self._ex("INSERT INTO etat (cle, valeur) VALUES (?, ?) ON CONFLICT(cle) DO UPDATE SET valeur=excluded.valeur",
                 (cle, json.dumps(valeur)))

    def resume(self, depuis):
        n, = self._ex("SELECT COUNT(*) FROM tests WHERE ts >= ?", (depuis,))[0]
        ok, = self._ex("SELECT COUNT(*) FROM tests WHERE ts >= ? AND note >= 0.99", (depuis,))[0]
        return {"tests": n, "parfaits": ok}
