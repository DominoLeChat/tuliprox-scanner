"""Sources gratuites : entrée ajoutée à source.yml, flux rangés dans les groupes de secours manuels."""
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import yaml

from scanner import sources_gratuites as sg

SOURCE_BLOC = """# ma config
templates:
- name: x
  value: y
inputs:
  - name: motherboard   # fournisseur
    type: xtream
    url: http://p.example
    username: u
    password: p
  - name: aiostreams
    type: m3u
    url: http://aio/playlist.m3u

sources:
  - inputs:
      - motherboard
      - aiostreams
    targets:
      - name: films
  - inputs:
      - motherboard
    targets:
      - name: france_tv
        output:
          - type: xtream
"""
SOURCE_FLUX = """inputs:
- {name: motherboard, type: xtream, url: http://p.example, username: u, password: p}
sources:
- inputs: [motherboard]   # la TV
  targets:
  - name: france_tv
"""
URL = "http://192.168.0.16:8095/iptvorg.m3u"


class TestSourceYml(unittest.TestCase):
    def setUp(self):
        self.dossier = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dossier)
        p = mock.patch.object(sg, "DONNEES", self.dossier)
        p.start()
        self.addCleanup(p.stop)

    def ecrire(self, texte):
        chemin = os.path.join(self.dossier, "source.yml")
        with open(chemin, "w", encoding="utf-8") as f:
            f.write(texte)
        return chemin

    def verifier(self, chemin, attendu_inputs):
        with open(chemin, encoding="utf-8") as f:
            texte = f.read()
        doc = yaml.safe_load(texte)
        entree = doc["inputs"][-1]
        self.assertEqual(entree, {"name": "iptvorg", "type": "m3u", "url": URL,
                                  "epg": {"sources": [{"url": "http://192.168.0.16:8095/xmltvfr.xml.gz"}]}})
        cible = next(s for s in doc["sources"] if s["targets"][0]["name"] == "france_tv")
        self.assertEqual(cible["inputs"], attendu_inputs)
        return texte

    def test_listes_en_bloc(self):
        chemin = self.ecrire(SOURCE_BLOC)
        copie = sg.ajouter_entree(chemin, URL, "france_tv")
        self.assertTrue(os.path.exists(copie))
        texte = self.verifier(chemin, ["motherboard", "iptvorg"])
        self.assertIn("# ma config", texte)
        self.assertIn("name: motherboard   # fournisseur", texte)
        films = yaml.safe_load(texte)["sources"][0]
        self.assertEqual(films["inputs"], ["motherboard", "aiostreams"])
        self.assertIsNone(sg.ajouter_entree(chemin, URL, "france_tv"))      # déjà là : rien à faire

    def test_listes_en_ligne(self):
        chemin = self.ecrire(SOURCE_FLUX)
        sg.ajouter_entree(chemin, URL, "france_tv")
        texte = self.verifier(chemin, ["motherboard", "iptvorg"])
        self.assertIn("- inputs: [motherboard, iptvorg] # la TV", texte)

    def test_cible_inconnue(self):
        chemin = self.ecrire(SOURCE_BLOC)
        with self.assertRaises(ValueError):
            sg.ajouter_entree(chemin, URL, "autre")
        with open(chemin, encoding="utf-8") as f:
            self.assertEqual(f.read(), SOURCE_BLOC)


class TestCorrespondance(unittest.TestCase):
    def test_noms(self):
        self.assertTrue(sg.correspond({"nom": "FR: ARTE ᴴᴰ", "epg": ""}, "Arte (iptv-org)", "xfr.Arte.fr"))
        self.assertTrue(sg.correspond({"nom": "BFM TV", "epg": ""}, "BFMTV (iptv-org 2)", "xfr.BFMTV.fr"))
        self.assertTrue(sg.correspond({"nom": "TFX", "epg": "xfr.NT1.fr"}, "TFX (iptv-org)", "xfr.NT1.fr"))
        self.assertTrue(sg.correspond({"nom": "RMC Story HD", "epg": "rmcstory.fr"}, "RMC Story (iptv-org)",
                                      "xfr.Numero23.fr"))
        self.assertFalse(sg.correspond({"nom": "France 3 Alsace", "epg": ""}, "France 3 (iptv-org)", "xfr.France3.fr"))
        self.assertFalse(sg.correspond({"nom": "Arte", "epg": ""}, "Arte Kids (iptv-org)", "xfr.ArteKids.fr"))


class TestGroupesManuels(unittest.TestCase):
    """Le flux gratuit entre dans le groupe comme sélecteur, puis est classé comme les autres sources."""

    def moteur(self, groupes, classement, gratuites):
        from scanner.moteur import Moteur
        m = Moteur.__new__(Moteur)
        m.cx = SimpleNamespace(cible="france_tv")
        m.groupes = groupes
        m.listes = {"iptvorg": None}
        m.classement = lambda: classement
        m._sources_gratuites_a_ajouter = lambda: gratuites
        return m

    def test_ajout_puis_classement(self):
        groupe = {"cle": "arte", "origine": "Manual", "nom": "Arte", "epg": "xfr.Arte.fr", "membres": []}
        actuelles = {"target": "france_tv", "groups": [
            {"id": "arte", "members": [{"input": "mb", "stream_id": "1"}, {"input": "mb", "stream_id": "2"}]}]}
        gratuites = [("iptvorg", "Arte (iptv-org)", "xfr.Arte.fr"), ("iptvorg", "TF1 (iptv-org)", "xfr.TF1.fr")]
        # 1er passage : le flux n'est pas encore un membre effectif, il est ajouté en dernier
        m = self.moteur([groupe], {"arte": [{"entree": "mb", "stream_id": "2"}, {"entree": "mb", "stream_id": "1"}]},
                        gratuites)
        neuves = m._nouvelles_corrections(actuelles)
        self.assertEqual(neuves["groups"][0]["members"], [{"input": "mb", "stream_id": "2"}, {"input": "mb", "stream_id": "1"},
                                                          {"input": "iptvorg", "name": "Arte (iptv-org)"}])
        # 2e passage : Tuliprox l'a résolu, il est le meilleur : il passe devant, toujours en sélecteur
        classement = {"arte": [{"entree": "iptvorg", "stream_id": "99", "titre": "Arte (iptv-org)", "nom": ""},
                               {"entree": "mb", "stream_id": "2"}, {"entree": "mb", "stream_id": "1"}]}
        m = self.moteur([groupe], classement, gratuites)
        neuves2 = m._nouvelles_corrections(neuves)
        self.assertEqual(neuves2["groups"][0]["members"], [{"input": "iptvorg", "name": "Arte (iptv-org)"},
                                                           {"input": "mb", "stream_id": "2"}, {"input": "mb", "stream_id": "1"}])
        self.assertEqual(neuves2["groups"][0]["policy"], "priority")

    def test_deja_membre_fixe(self):
        groupe = {"cle": "arte", "origine": "Manual", "nom": "Arte", "epg": "",
                  "membres": [{"entree": "iptvorg", "stream_id": "99", "titre": "Arte (iptv-org)"}]}
        actuelles = {"target": "france_tv", "groups": [{"id": "arte", "members": [{"input": "iptvorg", "stream_id": "99"}]}]}
        m = self.moteur([groupe], {"arte": [{"entree": "iptvorg", "stream_id": "99", "titre": "Arte (iptv-org)"}]},
                        [("iptvorg", "Arte (iptv-org)", "xfr.Arte.fr")])
        self.assertEqual(m._nouvelles_corrections(actuelles)["groups"][0]["members"], [{"input": "iptvorg", "stream_id": "99"}])

    def test_groupe_a_selecteurs_du_proprietaire_intact(self):
        groupe = {"cle": "arte", "origine": "Manual", "nom": "Arte", "epg": "", "membres": []}
        actuelles = {"target": "france_tv", "groups": [{"id": "arte", "members": [{"input": "mb", "name_regex": "^Arte"}]}]}
        m = self.moteur([groupe], {"arte": [{"entree": "mb", "stream_id": "1"}]},
                        [("iptvorg", "Arte (iptv-org)", "xfr.Arte.fr")])
        self.assertEqual(m._nouvelles_corrections(actuelles)["groups"], actuelles["groups"])


if __name__ == "__main__":
    unittest.main()
