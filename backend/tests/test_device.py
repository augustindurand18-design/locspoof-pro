"""Tests sur matériel réel — le critère de sortie de la Phase 0.

    uv run pytest backend/tests -m device

Exclus de la CI (`-m "not device"`) : ils demandent un iPhone iOS 17.4+ branché en USB,
déverrouillé et appairé. Ce sont eux, et pas la suite CI, qui valident que la Phase 0 est
franchie — la CI ne prouve que la logique métier.
"""

from __future__ import annotations

import pytest

from locspoof.backend import DeviceInfo, LocationBackendError
from locspoof.session import HoldSession, State

pytestmark = pytest.mark.device

PARIS = (48.8584, 2.2945)
LIBERTY = (40.689247, -74.044502)


@pytest.fixture(scope="module")
def attached_device() -> DeviceInfo:
    from locspoof.protocol import list_devices

    found = list_devices()
    if not found:
        pytest.skip("aucun iPhone branché en USB")
    return found[0]


@pytest.fixture
def live_backend(attached_device: DeviceInfo):
    from locspoof.protocol import Pmd3Backend

    backend = Pmd3Backend()
    try:
        yield backend
    finally:
        backend.close()


def test_connect_mounts_ddi_and_opens_the_dvt_channel(live_backend, attached_device) -> None:
    info = live_backend.connect(attached_device.udid)

    assert info.udid == attached_device.udid
    assert live_backend.is_alive()


def test_set_and_clear_round_trip(live_backend, attached_device) -> None:
    """Vérification manuelle attendue : ouvrir Plans sur l'appareil entre les deux étapes."""
    live_backend.connect(attached_device.udid)
    live_backend.set_location(*PARIS)
    live_backend.set_location(*LIBERTY)
    live_backend.clear()

    assert live_backend.is_alive()


def test_close_releases_the_simulation(live_backend, attached_device) -> None:
    live_backend.connect(attached_device.udid)
    live_backend.set_location(*PARIS)
    live_backend.close()

    assert not live_backend.is_alive()


@pytest.mark.slow
def test_thirty_minute_hold(live_backend, attached_device) -> None:
    """LE critère de sortie de la Phase 0 : position tenue 30 min sans dérive.

    Dure réellement 30 minutes — d'où le marqueur `slow`, hors de la boucle de dev :

        uv run pytest backend/tests -m "device and slow"
    """
    session = HoldSession(backend=live_backend, udid=attached_device.udid)
    session.start(*PARIS)
    try:
        session.hold(30 * 60)
        assert session.state is State.SIMULATING
        # Tolérance de 5 % : contrairement à FakeBackend (instantané), chaque
        # `set_location` sur un vrai appareil coûte un aller-retour réseau. Sur 1800
        # battements attendus, cette latence en retranche quelques dizaines sans que ce
        # soit un signe de problème — ce que P1/P2 mesurent, c'est l'absence de retour à
        # la position réelle et la vitesse de reprise, pas un métronome parfait.
        assert session.asserts >= 30 * 60 * 0.95, (
            f"seulement {session.asserts} réaffirmations sur ~1800 attendues — "
            "trop loin de la cadence 1 Hz pour être de la simple latence réseau"
        )
        assert session.worst_outage_s < 3.0, f"ruptures : {session.outages}"
    finally:
        session.stop()


def test_unknown_udid_is_reported_clearly() -> None:
    """C3 : jamais un échec silencieux — l'erreur doit être lisible par l'utilisateur."""
    from locspoof.protocol import Pmd3Backend

    backend = Pmd3Backend()
    try:
        with pytest.raises(LocationBackendError) as excinfo:
            backend.connect("00000000-DEADBEEFDEADBEEF")
        assert str(excinfo.value)
    finally:
        backend.close()
