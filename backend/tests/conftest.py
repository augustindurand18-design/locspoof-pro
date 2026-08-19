"""Fixtures communes. Tout ce qui est ici tourne sans iPhone."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from locspoof.fakes import FakeBackend
from locspoof.session import HoldSession


class VirtualClock:
    """Horloge que les tests font avancer eux-mêmes.

    Sans elle, vérifier P1 (8 h de maintien) prendrait 8 h. Avec elle, `sleep` avance
    l'horloge au lieu d'attendre — la boucle de session exécute exactement le même nombre
    de battements qu'en vrai.
    """

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture
def clock() -> VirtualClock:
    return VirtualClock()


@pytest.fixture
def backend(clock: VirtualClock) -> FakeBackend:
    return FakeBackend(clock=clock)


@pytest.fixture
def session_factory(clock: VirtualClock) -> Callable[[FakeBackend], HoldSession]:
    def make(backend: FakeBackend) -> HoldSession:
        return HoldSession(backend=backend, sleep=clock.sleep, clock=clock)

    return make


@pytest.fixture
def store(tmp_path):
    """Base isolée par test : l'historique de positions est la donnée la plus sensible du
    produit, hors de question qu'un test écrive dans la vraie base de l'utilisateur."""
    from locspoof.store import Store

    store = Store(tmp_path / "test.db")
    try:
        yield store
    finally:
        store.close()
