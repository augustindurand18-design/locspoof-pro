"""Empêche la machine de s'endormir pendant qu'une session est ouverte (§2.4, cause C2).

La mise en veille de l'hôte coupe le lien avec l'appareil : le canal DVT tombe, et la
position revient au réel. C'est la cause C2 du cahier des charges, et elle est d'autant
plus pénible qu'elle survient précisément quand l'utilisateur ne regarde pas.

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

    @property
    def active(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def start(self) -> None:
        if self.active or sys.platform != "darwin":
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

    def stop(self) -> None:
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
