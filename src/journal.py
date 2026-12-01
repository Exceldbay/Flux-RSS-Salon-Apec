"""
Horodatage temps réel du journal d'exécution.

Après `installer_horodatage()`, chaque ligne affichée par `print()` dans
n'importe quel module commence par l'heure : « [14:02:11] … ».
Les lignes vides et les séparateurs « ==== » restent inchangés.

Désactivation : variable d'environnement LOG_HORODATAGE=0.
Fuseau : Europe/Paris (modifiable avec LOG_FUSEAU).
"""

import builtins
import os
import sys
import threading
import time
from datetime import datetime, timedelta

try:
    from zoneinfo import ZoneInfo
    _FUSEAU = ZoneInfo(os.getenv("LOG_FUSEAU", "Europe/Paris"))
except Exception:  # tzdata absent : heure locale du serveur
    _FUSEAU = None

_VERROU = threading.Lock()
_PRINT_ORIGINAL = builtins.print
_INSTALLE = False
_DEBUT = time.time()


def maintenant():
    return datetime.now(_FUSEAU) if _FUSEAU else datetime.now()


def heure():
    """Heure courante au format HH:MM:SS."""
    return maintenant().strftime("%H:%M:%S")


def heure_plus(secondes):
    """Heure dans `secondes` secondes (pour annoncer une reprise)."""
    return (maintenant() + timedelta(seconds=float(secondes))).strftime("%H:%M:%S")


def ecoule():
    """Temps écoulé depuis le démarrage du programme, ex. « 03:27 »."""
    total = int(time.time() - _DEBUT)
    return f"{total // 60:02d}:{total % 60:02d}"


def duree(secondes):
    """Durée lisible : « 0.8 s », « 1 min 12 s »."""
    secondes = float(secondes)
    if secondes < 60:
        return f"{secondes:.1f} s"
    return f"{int(secondes // 60)} min {int(secondes % 60):02d} s"


def _est_separateur(texte):
    sans_espaces = texte.strip()
    return not sans_espaces or set(sans_espaces) <= {"=", "-", "─", "━"}


def _print_horodate(*args, **kwargs):
    # Sorties vers un autre flux que stdout (stderr, fichier) : inchangées.
    flux = kwargs.get("file")
    if flux is not None and flux is not sys.stdout:
        return _PRINT_ORIGINAL(*args, **kwargs)

    separateur = kwargs.pop("sep", " ")
    fin = kwargs.pop("end", "\n")
    kwargs.pop("flush", None)
    kwargs.pop("file", None)

    texte = separateur.join(str(a) for a in args)
    prefixe = f"[{heure()}] "
    lignes = [
        ligne if _est_separateur(ligne) else prefixe + ligne
        for ligne in texte.split("\n")
    ]

    # Un seul appel et un verrou : les lignes des threads ne se mélangent pas.
    with _VERROU:
        _PRINT_ORIGINAL("\n".join(lignes), end=fin, flush=True)


def installer_horodatage():
    """Active l'horodatage de tous les print() du processus (idempotent)."""
    global _INSTALLE
    if _INSTALLE or os.getenv("LOG_HORODATAGE", "1") == "0":
        return
    builtins.print = _print_horodate
    _INSTALLE = True


# ------------------------------------------------------------
# Journal des requêtes HTTP (requests)
# ------------------------------------------------------------

_HTTP_INSTALLE = False


def _libelle_http(requete):
    """« GET hote/chemin?q=… » raccourci pour une ligne de journal."""
    from urllib.parse import urlparse

    p = urlparse(str(requete.url))
    chemin = p.path if len(p.path) <= 55 else p.path[:52] + "…"
    requete_q = ("?" + p.query[:30] + ("…" if len(p.query) > 30 else "")) if p.query else ""
    return f"{requete.method} {p.netloc}{chemin}{requete_q}"


def installer_journal_http():
    """
    Une ligne horodatée par requête HTTP sortante :
      « 🌐 GET exemple.fr/agenda → 200 en 0.8 s ».

    - Désactivation totale : LOG_HTTP=0.
    - Les recherches Google News RSS sont déjà détaillées une par une par la
      collecte ; elles sont masquées ici sauf si LOG_HTTP_RSS=1.
    """
    global _HTTP_INSTALLE
    if _HTTP_INSTALLE or os.getenv("LOG_HTTP", "1") == "0":
        return

    try:
        import requests
    except Exception:
        return

    afficher_rss = os.getenv("LOG_HTTP_RSS", "0") == "1"
    envoi_original = requests.sessions.Session.send

    def envoi_journalise(self, requete, **kwargs):
        debut = time.time()
        masquer = (not afficher_rss) and "news.google.com/rss/search" in str(requete.url)
        try:
            reponse = envoi_original(self, requete, **kwargs)
        except Exception as exc:
            if not masquer:
                print(f"🌐 {_libelle_http(requete)} → ✗ {type(exc).__name__} "
                      f"après {duree(time.time() - debut)}")
            raise
        if not masquer:
            print(f"🌐 {_libelle_http(requete)} → {reponse.status_code} "
                  f"en {duree(time.time() - debut)}")
        return reponse

    requests.sessions.Session.send = envoi_journalise
    _HTTP_INSTALLE = True
