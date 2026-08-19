"""Implémentations de `LocationBackend` sans appareil, pour la CI et le débogage.

Ce module n'importe **rien** de `locspoof.protocol` ni de `pymobiledevice3` : c'est ce qui
permet de faire tourner toute la logique métier en CI, sur une machine sans iPhone.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from locspoof.backend import (
    DeviceInfo,
    DeviceNotFoundError,
    LocationBackendError,
    SimulationLostError,
)

FAKE_DEVICE = DeviceInfo(
    udid="00000000-FAKEFAKEFAKEFAKE",
    name="Fake iPhone",
    product_type="iPhone14,7",
    product_version="17.5",
)


@dataclass(frozen=True)
class Sample:
    """Une position effectivement injectée, telle qu'un appareil l'aurait reçue."""

    t: float
    lat: float
    lon: float


@dataclass
class FakeBackend:
    """Enregistre tout ce qui est injecté, et sait tomber en panne sur commande.

    Deux usages :

    - **assertion** : `samples` est la trace exacte de ce qui a été envoyé à l'appareil,
      donc ce sur quoi `motion`/`jitter` seront validés (P3/P4) sans matériel ;
    - **injection de panne** : `fail_after` / `dead_for` reproduisent une rupture de canal
      (C1/C2/C4) pour tester la reprise de session sans débrancher un vrai câble.

    `clock` est injectable pour que les tests de maintien longue durée ne dorment pas
    réellement 8 heures.
    """

    device: DeviceInfo = FAKE_DEVICE
    clock: Callable[[], float] = time.monotonic
    fail_after: int | None = None
    """Nombre de `set_location` réussis avant de simuler une rupture de canal."""
    dead_for: int = 0
    """Nombre de tentatives de reconnexion qui échouent avant que le lien revienne."""

    samples: list[Sample] = field(default_factory=list)
    connect_calls: int = 0
    clear_calls: int = 0
    close_calls: int = 0
    connected: bool = False
    _alive: bool = True
    _failures_left: int = 0

    def connect(self, udid: str | None = None) -> DeviceInfo:
        self.connect_calls += 1
        if udid is not None and udid != self.device.udid:
            raise DeviceNotFoundError(f"aucun appareil avec l'UDID {udid}")
        if self._failures_left > 0:
            self._failures_left -= 1
            raise LocationBackendError("lien indisponible (panne simulée)")
        self.connected = True
        self._alive = True
        return self.device

    def set_location(self, lat: float, lon: float) -> None:
        if not self.connected or not self._alive:
            raise SimulationLostError("canal DVT fermé")
        if self.fail_after is not None and len(self.samples) >= self.fail_after:
            self.break_link()
            raise SimulationLostError("canal DVT fermé (panne simulée)")
        self.samples.append(Sample(t=self.clock(), lat=lat, lon=lon))

    def clear(self) -> None:
        if not self.connected:
            raise SimulationLostError("session fermée")
        self.clear_calls += 1

    def is_alive(self) -> bool:
        return self.connected and self._alive

    def close(self) -> None:
        self.close_calls += 1
        self.connected = False
        self._alive = False

    # -- pilotage des pannes, réservé aux tests -------------------------------------

    def break_link(self) -> None:
        """Coupe le lien comme le ferait une rupture USB, et arme la reconnexion."""
        self._alive = False
        self.connected = False
        self.fail_after = None
        self._failures_left = self.dead_for

    @property
    def last_sample(self) -> Sample | None:
        return self.samples[-1] if self.samples else None


@dataclass
class ReplayBackend(FakeBackend):
    """Rejoue une trace capturée, pour reproduire un bug hors de sa machine d'origine.

    Squelette Phase 0 : la trace est portée telle quelle et comparée à ce que la logique
    métier réinjecte. L'exploitation complète (diff automatique, rapport) est câblée
    quand `motion` existera, en Phase 1.
    """

    trace: list[Sample] = field(default_factory=list)

    def expected(self, index: int) -> Sample:
        return self.trace[index]
