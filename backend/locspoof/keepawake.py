"""Empêche la machine de s'endormir pendant qu'une session est ouverte (§2.4, cause C2).

La mise en veille de l'hôte coupe le lien avec l'appareil : le canal DVT tombe, et la
position revient au réel. C'est la cause C2 du cahier des charges, et elle est d'autant
plus pénible qu'elle survient précisément quand l'utilisateur ne regarde pas.

Deux implémentations, une par système : `caffeinate` sur macOS, `SetThreadExecutionState`
sur Windows. Ailleurs, l'objet est inerte — sans veille suspendue une simulation reste
possible, elle est seulement exposée à une coupure à l'endormissement.

**Pourquoi `caffeinate` plutôt qu'une assertion IOKit directe** : c'est l'outil du système,
présent partout, sans dépendance ni appel de bibliothèque native depuis un binaire
empaqueté — un `ctypes` sur IOKit fonctionnerait, mais ajouterait un point de rupture pour
un gain nul. `caffeinate` pose exactement la même assertion (`PreventUserIdleSystemSleep`),
vérifiable avec `pmset -g assertions`.

L'assertion vaut pour la **session**, pas seulement pour l'injection de position : un lien
ouvert coûte cher à rétablir (lockdown, DDI, tunnel), et le laisser tomber parce que l'écran
s'est éteint reviendrait à défaire ce que l'utilisateur vient de demander.
"""

from __future__ import annotations

import logging
import subprocess
import sys

logger = logging.getLogger(__name__)

REASON = "LocSpoof — session de simulation"


class KeepAwake:
    """Maintient la machine éveillée tant qu'il est actif. Idempotent, ne lève jamais.

    Ne jamais lever est délibéré : garder la machine éveillée est un confort, pas une
    condition de fonctionnement. Un échec ici ne doit en aucun cas empêcher une simulation
    de démarrer.
    """

    def __init__(self, reason: str = REASON) -> None:
        self._reason = reason
        self._process: subprocess.Popen[bytes] | None = None
        self._windows_active = False

    @property
    def active(self) -> bool:
        if sys.platform == "win32":
            return self._windows_active
        return self._process is not None and self._process.poll() is None

    def start(self) -> None:
        if self.active:
            return
        if sys.platform == "win32":
            self._start_windows()
            return
        if sys.platform != "darwin":
            return
        try:
            # `-i` : empêche la veille par inactivité. Pas `-d` : garder l'écran allumé
            # n'est pas nécessaire et userait la dalle pour rien.
            # `-w <pid>` : l'assertion meurt avec nous. Sans ça, un arrêt brutal du serveur
            # laisserait la machine éveillée indéfiniment, sans que personne ne sache
            # pourquoi.
            import os

            self._process = subprocess.Popen(
                ["caffeinate", "-i", "-w", str(os.getpid())],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            logger.info("veille de la machine suspendue pendant la session")
        except (FileNotFoundError, OSError) as exc:
            logger.warning("impossible de suspendre la veille (%s) — la session continue", exc)
            self._process = None

    def _start_windows(self) -> None:
        """Windows : `SetThreadExecutionState`, l'équivalent de l'assertion macOS.

        Pas de sous-processus ici — l'API est un appel direct, et son effet persiste tant
        que l'indicateur `ES_CONTINUOUS` n'est pas relâché. `ES_SYSTEM_REQUIRED` empêche la
        mise en veille du système ; on n'ajoute pas `ES_DISPLAY_REQUIRED`, garder l'écran
        allumé n'apportant rien.

        **Non vérifié sur une machine Windows** : le portage a été écrit depuis macOS.
        L'échec est encaissé comme ailleurs — sans veille suspendue, une simulation reste
        possible, elle est seulement exposée à une coupure de lien à l'endormissement.
        """
        import ctypes

        ES_CONTINUOUS = 0x80000000
        ES_SYSTEM_REQUIRED = 0x00000001
        try:
            if ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED):
                self._windows_active = True
                logger.info("veille de la machine suspendue pendant la session")
            else:
                logger.warning("SetThreadExecutionState a échoué — la session continue")
        except (AttributeError, OSError) as exc:
            logger.warning("impossible de suspendre la veille (%s) — la session continue", exc)

    def _stop_windows(self) -> None:
        import ctypes

        ES_CONTINUOUS = 0x80000000
        self._windows_active = False
        try:
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
            logger.info("veille de la machine rétablie")
        except (AttributeError, OSError):
            pass

    def stop(self) -> None:
        if sys.platform == "win32":
            self._stop_windows()
            return
        process, self._process = self._process, None
        if process is None:
            return
        try:
            process.terminate()
            process.wait(timeout=2.0)
        except Exception:  # noqa: BLE001
            try:
                process.kill()
            except Exception:  # noqa: BLE001
                pass
        logger.info("veille de la machine rétablie")

    def __enter__(self) -> KeepAwake:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()
