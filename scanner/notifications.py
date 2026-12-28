"""Notifications Telegram : chaque type d'évènement s'active dans Réglages › Notifications."""
import html
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request

log = logging.getLogger("notifications")
API_TELEGRAM = os.environ.get("TELEGRAM_API", "https://api.telegram.org")

# évènement -> (réglage qui l'active, libellé pour le journal)
EVENEMENTS = {
    "reparation": "notif_reparation",
    "chaine_hs": "notif_chaine_hs",
    "masquage": "notif_masquage",
    "pause": "notif_pause",
    "serveur": "notif_serveur",
    "tuliprox": "notif_tuliprox",
    "expiration": "notif_expiration",
    "analyse": "notif_analyse",
    "maj": "notif_maj",
    "comparaison": "notif_comparaison",
    "visionnage": "notif_visionnage",
}


def esc(texte):
    return html.escape(str(texte), quote=False)


class Notifications:
    def __init__(self, reglages, base):
        self.reglages, self.base = reglages, base
        self._verrou = threading.Lock()

    def _chats(self):
        return [c.strip() for c in (self.reglages.telegram_chats or "").replace(";", ",").split(",") if c.strip()]

    def configuree(self):
        return bool((self.reglages.telegram_token or "").strip() and self._chats())

    def _envoyer_maintenant(self, texte):
        jeton = self.reglages.telegram_token.strip()
        erreurs = []
        for chat in self._chats():
            corps = json.dumps({"chat_id": chat, "text": texte, "parse_mode": "HTML",
                                "disable_web_page_preview": True}).encode()
            req = urllib.request.Request(f"{API_TELEGRAM}/bot{jeton}/sendMessage", data=corps,
                                         headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=15) as rep:
                    rep.read()
            except urllib.error.HTTPError as e:
                detail = e.read(300).decode("utf-8", "replace")
                erreurs.append(f"chat {chat} : HTTP {e.code} {detail}")
            except (urllib.error.URLError, OSError) as e:
                erreurs.append(f"chat {chat} : {getattr(e, 'reason', e)}")
        return erreurs

    def envoyer(self, evenement, texte, cle=None, une_fois_par_h=None):
        """Envoie (en arrière-plan) si ce type d'évènement est activé. `cle` + `une_fois_par_h` évitent les répétitions."""
        if not self.configuree() or not getattr(self.reglages, EVENEMENTS[evenement], False):
            return False
        if cle is not None:
            with self._verrou:
                deja = self.base.lire("notifs_envoyees", {}) or {}
                ts = deja.get(cle)
                if ts and (une_fois_par_h is None or time.time() - ts < une_fois_par_h * 3600):
                    return False
                deja[cle] = time.time()
                # ménage : on oublie ce qui a plus de 30 jours
                deja = {k: v for k, v in deja.items() if time.time() - v < 30 * 86400}
                self.base.ecrire("notifs_envoyees", deja)

        def tache():
            erreurs = self._envoyer_maintenant(texte)
            for e in erreurs:
                log.warning("Notification Telegram non envoyée : %s", e)

        threading.Thread(target=tache, name="telegram", daemon=True).start()
        return True

    def filtrer(self, cles, une_fois_par_h):
        """Les clés pas encore notifiées depuis `une_fois_par_h` heures ; elles sont marquées comme envoyées."""
        if not self.configuree():
            return []
        with self._verrou:
            deja = self.base.lire("notifs_envoyees", {}) or {}
            nouvelles = [c for c in cles if not deja.get(c) or time.time() - deja[c] >= une_fois_par_h * 3600]
            for c in nouvelles:
                deja[c] = time.time()
            self.base.ecrire("notifs_envoyees", deja)
        return nouvelles

    def tester(self):
        if not self.configuree():
            return "renseignez le jeton du bot et l'identifiant du chat, puis enregistrez"
        erreurs = self._envoyer_maintenant("✅ <b>Tuliprox Scanner</b>\nLes notifications fonctionnent.")
        return "message de test envoyé" if not erreurs else "échec : " + " ; ".join(erreurs)
