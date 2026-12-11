import os
import sys
import time
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from scanner.notifications import Notifications  # noqa: E402


class FausseBase:
    def __init__(self):
        self.d = {}

    def lire(self, cle, defaut=None):
        return self.d.get(cle, defaut)

    def ecrire(self, cle, valeur):
        self.d[cle] = valeur


def reglages(**kw):
    base = dict(telegram_token="123:abc", telegram_chats="42", notif_reparation=True, notif_analyse=False)
    base.update(kw)
    return types.SimpleNamespace(**base)


class TestNotifications(unittest.TestCase):
    def preparer(self, **kw):
        n = Notifications(reglages(**kw), FausseBase())
        n.envoyes = []
        n._envoyer_maintenant = lambda texte: n.envoyes.append(texte) or []
        return n

    def attendre(self, n, nombre):
        fin = time.time() + 2
        while len(n.envoyes) < nombre and time.time() < fin:
            time.sleep(0.01)

    def test_evenement_desactive_ou_non_configure(self):
        n = self.preparer()
        self.assertFalse(n.envoyer("analyse", "fin"))
        n = self.preparer(telegram_token="")
        self.assertFalse(n.envoyer("reparation", "x"))

    def test_une_seule_fois_par_cle(self):
        n = self.preparer()
        self.assertTrue(n.envoyer("reparation", "a", cle="k"))
        self.assertFalse(n.envoyer("reparation", "b", cle="k"))
        self.attendre(n, 1)
        self.assertEqual(n.envoyes, ["a"])
        # avec une fenêtre de répétition expirée, on renvoie
        n.base.d["notifs_envoyees"]["k"] = time.time() - 25 * 3600
        self.assertTrue(n.envoyer("reparation", "c", cle="k", une_fois_par_h=24))

    def test_filtrer(self):
        n = self.preparer()
        self.assertEqual(n.filtrer(["a", "b"], 24), ["a", "b"])
        self.assertEqual(n.filtrer(["a", "c"], 24), ["c"])


if __name__ == "__main__":
    unittest.main()
