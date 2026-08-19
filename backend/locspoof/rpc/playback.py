"""Lecture d'un trajet : avance dans un flux de positions préparé à l'avance.

Séparé du serveur pour rester testable sans socket. La lecture est pilotée par le même
battement que le maintien de position (§2.4) : à chaque tic, on choisit la position que le
trajet impose à cet instant et on la pose comme état désiré. Une rupture de lien est donc
réparée par le mécanisme existant, sans logique de reprise propre au trajet.

Le temps est injecté (`clock`) comme partout ailleurs : un trajet d'une heure se teste en
quelques millisecondes.
"""

from __future__ import annotations

import bisect
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum

from locspoof.motion.route import Sample


class PlaybackState(Enum):
    IDLE = "idle"
    PLAYING = "playing"
    PAUSED = "paused"
    FINISHED = "finished"


@dataclass
class Playback:
    """Curseur temporel sur un trajet déjà généré.

    Ne détient pas la position courante de la session : il répond « à cet instant, le
    trajet demande cette position ». C'est la session qui reste seule détentrice de l'état
    désiré (§2.4), pour qu'il n'y ait jamais deux sources de vérité concurrentes.
    """

    samples: list[Sample] = field(default_factory=list)
    clock: Callable[[], float] = time.monotonic

    state: PlaybackState = PlaybackState.IDLE
    speed_factor: float = 1.0
    """Accélération de la lecture (le « ×2 » de l'interface)."""

    _elapsed_s: float = 0.0
    """Position dans le trajet, en secondes de temps *simulé*."""
    _last_tick: float | None = None

    def load(self, samples: list[Sample]) -> None:
        self.samples = samples
        self.state = PlaybackState.IDLE
        self._elapsed_s = 0.0
        self._last_tick = None

    @property
    def duration_s(self) -> float:
        return self.samples[-1].t if self.samples else 0.0

    @property
    def elapsed_s(self) -> float:
        return min(self._elapsed_s, self.duration_s)

    @property
    def progress(self) -> float:
        return self._elapsed_s / self.duration_s if self.duration_s > 0 else 0.0

    def play(self, speed_factor: float | None = None) -> None:
        if not self.samples:
            raise ValueError("aucun trajet chargé")
        if speed_factor is not None:
            self.speed_factor = speed_factor
        if self.state is PlaybackState.FINISHED:
            self._elapsed_s = 0.0
        self.state = PlaybackState.PLAYING
        # Réinitialisé pour que le temps passé en pause ne soit pas rattrapé d'un bond au
        # premier tic suivant la reprise.
        self._last_tick = self.clock()

    def pause(self) -> None:
        if self.state is PlaybackState.PLAYING:
            self.state = PlaybackState.PAUSED
            self._last_tick = None

    def stop(self) -> None:
        self.state = PlaybackState.IDLE
        self._elapsed_s = 0.0
        self._last_tick = None

    def set_speed_factor(self, factor: float) -> None:
        """Change l'accélération sans interrompre la lecture ni sauter dans le trajet."""
        if factor <= 0:
            raise ValueError("le facteur de vitesse doit être strictement positif")
        self.speed_factor = factor

    def tick(self) -> Sample | None:
        """Avance du temps réel écoulé et retourne la position à jouer, ou `None`.

        `None` signifie « rien à imposer » : lecture arrêtée, en pause, ou terminée. La
        session conserve alors sa dernière position — un trajet qui se termine ne doit pas
        rendre la position réelle sans qu'on l'ait demandé.
        """
        if self.state is not PlaybackState.PLAYING or not self.samples:
            return None

        now = self.clock()
        if self._last_tick is not None:
            self._elapsed_s += (now - self._last_tick) * self.speed_factor
        self._last_tick = now

        if self._elapsed_s >= self.duration_s:
            self._elapsed_s = self.duration_s
            self.state = PlaybackState.FINISHED
            return self.samples[-1]
        return self._sample_at(self._elapsed_s)

    def _sample_at(self, t: float) -> Sample:
        """Échantillon en vigueur à l'instant `t`.

        Recherche dichotomique plutôt qu'un curseur incrémental : le facteur de vitesse
        peut faire sauter plusieurs échantillons d'un tic à l'autre, et un curseur qui
        n'avance que d'un cran prendrait du retard sur une lecture accélérée.
        """
        times = [s.t for s in self.samples]
        index = max(0, bisect.bisect_right(times, t) - 1)
        return self.samples[index]
