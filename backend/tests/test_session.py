"""La logique de maintien : l'état désiré survit-il à tout ?

C'est ici que se joue la promesse produit. Chaque test correspond à une cause listée en
§2.4 ou à une des métriques P1/P2.
"""

from __future__ import annotations

import pytest

from locspoof.backend import DeviceNotFoundError
from locspoof.fakes import FAKE_DEVICE, FakeBackend
from locspoof.session import BACKOFF_MAX_S, HEARTBEAT_S, HoldSession, State

PARIS = (48.8584, 2.2945)


def test_start_connects_and_asserts_immediately(backend, session_factory) -> None:
    session = session_factory(backend)
    info = session.start(*PARIS)

    assert info == FAKE_DEVICE
    assert session.state is State.SIMULATING
    assert backend.last_sample.lat == pytest.approx(PARIS[0])
    assert backend.last_sample.lon == pytest.approx(PARIS[1])


def test_unknown_udid_fails_loudly(backend, clock) -> None:
    """Un UDID inconnu est une erreur d'utilisateur, pas quelque chose à réparer en boucle."""
    session = HoldSession(backend=backend, udid="pas-le-bon", sleep=clock.sleep, clock=clock)
    with pytest.raises(DeviceNotFoundError):
        session.start(*PARIS)


def test_position_is_reasserted_every_heartbeat(backend, session_factory) -> None:
    """Réaffirmer en continu est ce qui empêche la position de « revenir » (C1)."""
    session = session_factory(backend)
    session.start(*PARIS)
    session.hold(10 * HEARTBEAT_S)

    assert session.asserts == 11  # 1 au démarrage + 10 battements
    assert all(s.lat == pytest.approx(PARIS[0]) for s in backend.samples)


def test_eight_hour_hold_never_drops_the_position(clock, session_factory) -> None:
    """P1 : 8 h de maintien, 0 retour à la position réelle."""
    backend = FakeBackend(clock=clock)
    session = session_factory(backend)
    session.start(*PARIS)
    session.hold(8 * 3600)

    assert session.state is State.SIMULATING
    assert session.asserts == 8 * 3600 + 1
    assert session.outages == []


def test_link_break_is_repaired_and_position_restored(clock, session_factory) -> None:
    """C4 : rupture USB en cours de route — la position revient sans intervention."""
    backend = FakeBackend(clock=clock, fail_after=30, dead_for=2)
    session = session_factory(backend)
    session.start(*PARIS)
    session.hold(60 * HEARTBEAT_S)

    assert len(session.outages) == 1
    assert session.state is State.SIMULATING
    assert backend.connect_calls == 4  # 1 initial + 2 tentatives échouées + 1 réussie
    assert backend.last_sample.lat == pytest.approx(PARIS[0])


def test_recovery_stays_under_the_three_second_promise(clock, session_factory) -> None:
    """P2 : une rupture ordinaire est rétablie en moins de 3 s.

    « Ordinaire » = le lien revient en quelques centaines de millisecondes, ce qui est le
    cas d'une réénumération USB. Le cas d'un lien mort plus longtemps est couvert par
    `test_backoff_can_exceed_p2_when_the_link_stays_down` ci-dessous.
    """
    backend = FakeBackend(clock=clock, fail_after=10, dead_for=3)
    session = session_factory(backend)
    session.start(*PARIS)
    session.hold(120 * HEARTBEAT_S)

    assert session.outages
    assert session.worst_outage_s < 3.0


def test_backoff_can_exceed_p2_when_the_link_stays_down(clock, session_factory) -> None:
    """Tension documentée entre deux paramètres du cahier des charges.

    Le backoff spécifié (100 ms, doublement, plafond 2 s — §2.4) dépasse mécaniquement le
    budget P2 de 3 s dès la 5ᵉ tentative : 0,1 + 0,2 + 0,4 + 0,8 + 1,6 = 3,1 s. Les deux
    chiffres viennent du cahier des charges et ne sont pas conciliables tels quels.

    Ce test fige le comportement réel plutôt que de le maquiller. Trancher la tension est
    une décision produit (abaisser le plafond à ~0,5 s, ou reformuler P2 comme « < 3 s de
    surcoût logiciel au-delà du rétablissement physique du lien ») — à porter au cahier des
    charges avant la Phase 1bis, où P1/P2 deviennent le jalon de sortie.
    """
    backend = FakeBackend(clock=clock, fail_after=10, dead_for=5)
    session = session_factory(backend)
    session.start(*PARIS)
    session.hold(120 * HEARTBEAT_S)

    assert session.worst_outage_s == pytest.approx(3.1)


def test_backoff_grows_then_plateaus(clock, session_factory) -> None:
    """Backoff 100 ms → 2 s : assez agressif pour P2, assez plafonné pour ne pas marteler."""
    backend = FakeBackend(clock=clock, fail_after=1, dead_for=8)
    session = session_factory(backend)
    session.start(*PARIS)
    session.tick()

    waits = [s for s in clock.slept if s < HEARTBEAT_S]
    assert waits[:4] == [0.1, 0.2, 0.4, 0.8]
    assert max(waits) <= BACKOFF_MAX_S


def test_recovery_never_gives_up(clock, session_factory) -> None:
    """Abandonner rendrait la position réelle — exactement ce que le produit évite.

    Le lien reste mort 500 tentatives : la session doit toujours être en train d'essayer,
    pas retombée dans un état terminal.
    """
    backend = FakeBackend(clock=clock, fail_after=1, dead_for=500)
    session = session_factory(backend)
    session.start(*PARIS)
    session.tick()

    assert session.state is State.SIMULATING
    assert backend.connect_calls == 502


def test_stop_clears_then_closes(backend, session_factory) -> None:
    session = session_factory(backend)
    session.start(*PARIS)
    session.stop()

    assert backend.clear_calls == 1
    assert backend.close_calls == 1
    assert session.state is State.STOPPED
    assert session.desired is None


def test_stop_is_idempotent_and_survives_a_dead_link(clock, session_factory) -> None:
    """Ctrl-C sur un câble déjà arraché ne doit pas exploser au visage de l'utilisateur."""
    backend = FakeBackend(clock=clock)
    session = session_factory(backend)
    session.start(*PARIS)
    backend.break_link()

    session.stop()
    session.stop()

    assert backend.clear_calls == 0  # lien mort : rien à libérer, on ferme juste
    assert session.state is State.STOPPED


def test_tick_after_stop_does_nothing(backend, session_factory) -> None:
    session = session_factory(backend)
    session.start(*PARIS)
    session.stop()
    before = session.asserts

    session.tick()

    assert session.asserts == before
