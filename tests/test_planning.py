"""Analyse de nuit, test du soir, reprises et arrêts, résumé de la nuit, réponses du serveur web."""
import datetime as dt
import gzip
import http.client
import json
import logging
import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from scanner import moteur as module
from scanner.base import Base
from scanner.moteur import Moteur
from scanner.reglages import Reglages
from scanner.web import Journal, creer_serveur

MESURE = {}


def groupe(entree, i):
    return {"cle": f"c{i}", "nom": f"Chaîne {i}", "origine": "Auto", "vid": None, "epg": "", "theme": "", "logo": "",
            "membres": [{"entree": entree, "stream_id": str(i), "provider_id": i, "titre": f"T{i}", "nom": ""}]}


def compte(entree):
    return SimpleNamespace(entree=entree, nom=entree, utilisateur="u", url="http://x", mot_de_passe="p", m3u=False)


class Planning(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        dossier = tempfile.TemporaryDirectory()
        self.addCleanup(dossier.cleanup)
        for nom, valeur in (("PAUSE_ENTRE_TESTS_S", 0),):
            p = mock.patch.object(module, nom, valeur)
            p.start()
            self.addCleanup(p.stop)
        self.base = Base(os.path.join(dossier.name, "b.db"))
        self.addCleanup(self.base._cx.close)
        self.testes, self.notes = [], {}
        self.apres_test = lambda n: None

    def moteur(self, groupes, entrees=("a",)):
        cx = SimpleNamespace(cible="c", source_yml="/absent", comptes_json="", api_proxy_yml="/absent")
        m = Moteur(cx, Reglages(), self.base, None, {e: [compte(e)] for e in entrees})
        m.groupes, m.groupes_ts, m.occupe = groupes, time.time(), False
        m._derniere_sync, m._activite_depuis_sync = time.time(), False
        for nom in ("ajouter_entree_gratuite", "integrer_essais", "maj_masquage", "synchroniser_sante",
                    "appliquer_si_besoin", "_controle_rapide"):
            setattr(m, nom, lambda *a, **k: None)
        maintenant = dt.datetime.now()
        m.reglages.nuit_debut = (maintenant - dt.timedelta(hours=1)).strftime("%H:%M")
        m.reglages.nuit_fin = (maintenant + dt.timedelta(hours=2)).strftime("%H:%M")
        m.reglages.serveurs_auto_jours = 0

        def tester(_travail, _compte, membre, genre):
            self.testes.append(membre["titre"])
            note = self.notes.get(membre["titre"], 1)
            self.base.ajouter_test(membre["entree"], membre["stream_id"], "a", genre, note, 1, "", MESURE)
            m.invalider()
            self.apres_test(len(self.testes))
            return note
        m._tester = tester
        return m

    def test_arreter_la_nuit_ne_relance_pas(self):
        m = self.moteur([groupe("a", i) for i in range(6)])
        self.apres_test = lambda n: n == 2 and m.demander("stop")
        m._tour()
        self.assertEqual(len(self.testes), 2)
        self.assertFalse(m.prochaines_echeances()["nuit_en_cours"])
        for _ in range(3):
            m._tour()
        self.assertEqual(len(self.testes), 2)
        self.assertIsNone(self.base.lire("dernier_complet"))

    def test_arreter_en_journee_n_annule_pas_la_nuit(self):
        m = self.moteur([groupe("a", i) for i in range(4)])
        maintenant = dt.datetime.now()
        m.reglages.nuit_debut = (maintenant + dt.timedelta(hours=1)).strftime("%H:%M")
        m.reglages.nuit_fin = (maintenant + dt.timedelta(hours=2)).strftime("%H:%M")
        m.demandes.append(("complet", None))
        self.apres_test = lambda n: n == 1 and m.demander("stop")
        m._tour()
        self.assertEqual(len(self.testes), 1)
        self.assertIsNone(self.base.lire("nuit_faite"))

    def test_source_sans_compte_ne_bloque_pas_la_fin(self):
        m = self.moteur([groupe("a", 1), groupe("orpheline", 2)])
        m._tour()
        self.assertEqual(self.testes, ["T1"])
        self.assertEqual(self.base.lire("nuit_faite"), m._nuit()[1])
        self.assertIsNotNone(self.base.lire("dernier_complet"))

    def test_aucun_compte_pas_de_bilan(self):
        m = self.moteur([groupe("orpheline", 2)])
        m._bilan_analyse = mock.Mock()
        m._tour()
        self.assertEqual(self.base.lire("nuit_faite"), m._nuit()[1])     # pas de boucle jusqu'au matin
        self.assertIsNone(self.base.lire("dernier_complet"))
        m._bilan_analyse.assert_not_called()

    def _essais(self, m):
        entree = "essai_x"
        self.base.ecrire("nuit_faite", m._nuit()[1])
        self.base.ecrire("essais", {"x": {"id": "x", "nom": "X", "type": "xtream"}})
        m.essais_comptes[entree] = [compte(entree)]
        m.preparer_essai = mock.Mock()
        m._groupes_essais = lambda: [groupe(entree, i) for i in range(10, 16)]
        m.faire_topo = mock.Mock()
        self.apres_test = lambda n: n == 2 and m.demander("chaine", "c1")

    def test_essais_interrompus_reprennent(self):
        m = self.moteur([groupe("a", 1)])
        self._essais(m)
        echeances, analyse = [], m._analyse_complete

        def espion(genre, *a, **k):
            if genre == "essais":
                echeances.append(k["echeance"])
            return analyse(genre, *a, **k)
        m._analyse_complete = espion
        m._tour()
        m.faire_topo.assert_not_called()
        m._tour()                                # le test demandé
        m._tour()                                # la suite de la comparaison
        self.assertEqual(self.testes, ["T10", "T11", "T1", "T12", "T13", "T14", "T15"])
        self.assertEqual(len(echeances), 2)
        self.assertIsNotNone(echeances[0])
        self.assertEqual(echeances[0], echeances[1])
        m.faire_topo.assert_called_once()
        self.assertEqual((m.faire_topo.call_args.args[0], m.faire_topo.call_args.args[2]), (True, True))
        m.preparer_essai.assert_called_once()

    def test_essais_a_la_main_interrompus_reprennent(self):
        m = self.moteur([groupe("a", 1)])
        self._essais(m)
        m.demandes.append(("essais", None))
        for _ in range(3):
            m._tour()
        self.assertEqual(self.testes, ["T10", "T11", "T1", "T12", "T13", "T14", "T15"])
        m.faire_topo.assert_called_once()

    def test_essais_interrompus_par_un_redemarrage_du_conteneur(self):
        m = self.moteur([groupe("a", 1)])
        self._essais(m)
        self.apres_test = lambda n: None
        id_nuit = m._nuit()[1]
        pendant = []
        m.faire_topo = lambda *_a: pendant.append(self.base.lire("essais_faits"))
        m._tour()
        self.assertEqual(pendant, [None])                         # pas marquée faite avant la fin
        self.assertEqual(self.base.lire("essais_faits"), id_nuit)

    def test_resume_de_la_nuit(self):
        g1, g2, g3 = groupe("a", 1), groupe("a", 3), groupe("a", 4)
        g1["membres"] += groupe("a", 2)["membres"]
        m = self.moteur([g1, g2, g3])
        for sid, note in (("1", 1), ("2", 0.6), ("3", 1), ("4", 0)):
            self.base._ex("INSERT INTO tests (ts, entree, stream_id, compte, genre, note, poids, verdict, mesure) "
                          "VALUES (?,?,?,?,?,?,?,?,?)", (time.time() - 86400, "a", sid, "a", "complet", note, 1, "", "{}"))
        self.notes = {"T1": 0, "T3": 0}
        m._tour()
        r = self.base.lire("resume_nuit")
        self.assertTrue(r["termine"])
        self.assertEqual([(c["nom"], c["avant"], c["apres"]) for c in r["changements"]], [("Chaîne 1", "T1", "T2")])
        self.assertEqual((r["pannes"], r["retours"], r["tests"]), (["Chaîne 3"], ["Chaîne 4"], 4))

    def _soiree(self, m):
        maintenant = dt.datetime.now()
        m.reglages.nuit_debut = (maintenant + dt.timedelta(hours=5)).strftime("%H:%M")
        m.reglages.nuit_fin = (maintenant + dt.timedelta(hours=6)).strftime("%H:%M")
        m.reglages.soir_debut = (maintenant - dt.timedelta(hours=1)).strftime("%H:%M")
        m.reglages.soir_fin = (maintenant + dt.timedelta(hours=1)).strftime("%H:%M")
        m.reglages.controle_jour = m.reglages.analyse_au_demarrage = False

    def _quatre_chaines(self):
        groupes = []
        for i in range(4):
            g = groupe("a", 10 * i)
            g["membres"] += groupe("a", 10 * i + 1)["membres"] + groupe("a", 10 * i + 2)["membres"]
            groupes.append(g)
        return groupes

    def test_soir_les_premieres_sources_d_abord(self):
        m = self.moteur(self._quatre_chaines())
        self._soiree(m)
        m.reglages.soir_chaines, m.reglages.soir_sources = 2, 2
        for _ in range(3):
            m._tour()
        self.assertEqual(self.testes, ["T0", "T10", "T1", "T11"])       # une fois par soirée
        self.assertEqual(self.base.tests_depuis(0), [])                  # hors de la comparaison des fournisseurs
        self.assertEqual(len(self.base.notes_soir(0)), 4)

    def test_soir_chaines_prioritaires(self):
        m = self.moteur(self._quatre_chaines())
        self._soiree(m)
        m.reglages.chaines_prioritaires, m.reglages.soir_sources = "chaîne 20, chaîne 30", 1
        m._tour()
        self.assertEqual(self.testes, ["T20", "T30"])

    def test_soir_interrompu_puis_repris(self):
        m = self.moteur(self._quatre_chaines())
        self._soiree(m)
        m.reglages.soir_sources = 1
        self.apres_test = lambda n: n == 2 and m.demander("chaine", "c0")
        for _ in range(4):
            m._tour()
        self.assertEqual(self.testes, ["T0", "T10", "T0", "T1", "T2", "T20", "T30"])

    def test_soir_arrete_ou_tv_allumee(self):
        m = self.moteur(self._quatre_chaines())
        self._soiree(m)
        m.occupe = True
        m._tour()
        self.assertEqual(self.testes, [])
        m.occupe = False
        self.apres_test = lambda n: n == 1 and m.demander("stop")
        for _ in range(3):
            m._tour()
        self.assertEqual(len(self.testes), 1)

    def test_controle_rapide_cede_la_place(self):
        m = self.moteur([groupe("a", i) for i in range(4)])
        self._soiree(m)
        m.reglages.test_soir = False
        m._controle_rapide = lambda groupes: Moteur._controle_rapide(m, groupes)
        m.demandes.append(("controle", None))
        self.apres_test = lambda n: n == 2 and m.demander("chaine", "c3")
        for _ in range(3):
            m._tour()
        self.assertEqual(self.testes, ["T0", "T1", "T3", "T2", "T3"])

    def test_memoire_identique_a_une_relecture(self):
        def ajouter(sid, note, mesure):
            self.base.ajouter_test("a", sid, "a", "complet", note, 1, f"v{note}", mesure)
        ajouter("1", 1, {"vcodec": "h264"})
        for n in range(25):
            ajouter("1", n / 100, {})
        self.base.observations()                                          # chargée, puis complétée au fil des tests
        ajouter("2", 0.5, {"vcodec": "hevc"})
        ajouter("2", 0, {})
        self.base.ajouter_incident("a", "3", "panne")
        avant = self.base.observations(), self.base.dernieres_infos()
        self.base._memoire = None
        self.assertEqual(avant, (self.base.observations(), self.base.dernieres_infos()))
        self.assertEqual(avant[1][0], {("a", "1"): {"vcodec": "h264"}, ("a", "2"): {"vcodec": "hevc"}})
        self.assertNotIn(("a", "3"), self.base.observations(avec_incidents=False))
        self.base.vider()
        self.assertEqual(self.base.observations(), {})

    def test_arreter_annule_le_redemarrage_en_attente(self):
        m = self.moteur([groupe("a", 1)])
        m._recharger_comptes = lambda: None
        m._attendre_libre = lambda _t: False                       # « Arrêter » pendant un visionnage
        with mock.patch.object(module.serveurs, "redemarrer_tuliprox") as redemarrer:
            ok, _msg = m._redemarrer_tuliprox("Redémarrage")
        self.assertFalse(ok)
        redemarrer.assert_not_called()


class TestServeurWeb(unittest.TestCase):
    def test_page_compressee(self):
        serveur = creer_serveur(None, SimpleNamespace(port=0, mot_de_passe_ui=""), None, Journal(), None)
        threading.Thread(target=serveur.serve_forever, daemon=True).start()
        self.addCleanup(serveur.server_close)
        self.addCleanup(serveur.shutdown)
        pages = []
        for entetes in ({}, {"Accept-Encoding": "gzip"}):
            cx = http.client.HTTPConnection("127.0.0.1", serveur.server_address[1], timeout=5)
            cx.request("GET", "/", headers=entetes)
            rep = cx.getresponse()
            pages.append((rep.getheader("Content-Encoding"), rep.read()))
            cx.close()
        self.assertEqual([p[0] for p in pages], [None, "gzip"])
        self.assertEqual(gzip.decompress(pages[1][1]), pages[0][1])

    def test_json_obligatoire(self):
        moteur = mock.Mock()
        moteur.demander.return_value = "fait"
        serveur = creer_serveur(moteur, SimpleNamespace(port=0, mot_de_passe_ui=""), None, Journal(), None)
        threading.Thread(target=serveur.serve_forever, daemon=True).start()
        self.addCleanup(serveur.server_close)
        self.addCleanup(serveur.shutdown)

        def poster(entetes):
            cx = http.client.HTTPConnection("127.0.0.1", serveur.server_address[1], timeout=5)
            cx.request("POST", "/api/action", json.dumps({"action": "reinitialiser"}), entetes)
            statut = cx.getresponse().status
            cx.close()
            return statut
        for type_ in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data", None):
            self.assertEqual(poster({"Content-Type": type_} if type_ else {}), 415, type_)
        moteur.demander.assert_not_called()
        self.assertEqual(poster({"Content-Type": "application/json; charset=utf-8"}), 200)
        moteur.demander.assert_called_once()


if __name__ == "__main__":
    unittest.main()
