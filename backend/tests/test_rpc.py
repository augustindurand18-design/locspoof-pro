"""Serveur JSON-RPC — testé de bout en bout via un vrai socket, avec `FakeBackend`.

Aucun iPhone requis : c'est tout l'intérêt du contrat `LocationBackend` (§3.1).
"""

from __future__ import annotations

import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from locspoof.fakes import FAKE_DEVICE, FakeBackend
from locspoof.rpc.protocol import (
    DEVICE_ERROR,
    INVALID_PARAMS,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    PROTOCOL_VERSION,
    ProtocolError,
    decode_request,
)
from locspoof.rpc import transport
from locspoof.rpc.server import RpcServer
from locspoof.session import State


class Client:
    """Client JSON-RPC minimal, pour piloter le serveur depuis les tests."""

    def __init__(self, path: Path) -> None:
        # Passe par le transport plutôt que d'ouvrir un socket Unix en dur : c'est lui qui
        # sait quel type de canal ouvrir, et qui présente le jeton là où il est exigé.
        self._socket = transport.connect(path, timeout=10.0)
        self._stream = self._socket.makefile("rwb")
        self._next_id = 0

    def call(self, method: str, **params: object) -> dict:
        self._next_id += 1
        self._stream.write(
            json.dumps({"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}).encode()
            + b"\n"
        )
        self._stream.flush()
        return json.loads(self._stream.readline())

    def send_raw(self, payload: bytes) -> dict:
        self._stream.write(payload + b"\n")
        self._stream.flush()
        return json.loads(self._stream.readline())

    def close(self) -> None:
        self._stream.close()
        self._socket.close()


@pytest.fixture
def short_socket_dir():
    """Répertoire au chemin court.

    Le `tmp_path` de pytest dépasse largement la limite de `sockaddr_un` (~104 octets),
    donc il ne peut pas héberger un socket Unix. Ce n'est pas propre aux tests : c'est la
    même limite système que celle vérifiée par `RpcServer.start`.

    Sous Windows, le transport est un port TCP : la contrainte de longueur disparaît, et
    `/tmp` n'existe pas. On y prend donc le dossier temporaire du système.
    """
    import shutil
    import sys
    import tempfile

    base = None if sys.platform == "win32" else "/tmp"
    path = Path(tempfile.mkdtemp(prefix="lsp", dir=base))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend()


@pytest.fixture
def server(short_socket_dir: Path, backend: FakeBackend, store):
    # Battement rapide : les tests de maintien ne doivent pas attendre des secondes.
    server = RpcServer(
        backend_factory=lambda: backend,
        socket_path=short_socket_dir / "t.sock",
        heartbeat_s=0.05,
        store=store,
    )
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.stop()
        thread.join(timeout=3.0)


@pytest.fixture
def client(server: RpcServer):
    client = Client(server.socket_path)
    try:
        yield client
    finally:
        client.close()


# -- cadre protocole -------------------------------------------------------------------


def test_ping_announces_the_protocol_version(client: Client) -> None:
    """L'UI doit pouvoir refuser une version majeure inconnue *avant* de simuler."""
    response = client.call("ping")
    assert response["result"]["protocol_version"] == PROTOCOL_VERSION


def test_malformed_json_is_reported_not_fatal(client: Client) -> None:
    assert client.send_raw(b"{pas du json")["error"]["code"] == PARSE_ERROR
    assert client.call("ping")["result"]["pong"] is True  # le serveur survit


def test_unknown_method_is_rejected(client: Client) -> None:
    assert client.call("methode_inexistante")["error"]["code"] == METHOD_NOT_FOUND


def test_request_without_method_is_rejected() -> None:
    with pytest.raises(ProtocolError):
        decode_request(b'{"jsonrpc":"2.0","id":1}')


@pytest.mark.parametrize(
    "params",
    [
        {"lat": 91.0, "lon": 0.0},
        {"lat": 0.0, "lon": 181.0},
        {"lat": "pas un nombre", "lon": 0.0},
        {"lon": 2.0},  # une seule des deux : faute de frappe, pas « sans position »
    ],
)
def test_invalid_coordinates_are_rejected(client: Client, params: dict) -> None:
    """Une coordonnée hors bornes doit être refusée ici, pas transmise à l'appareil."""
    assert client.call("connect", **params)["error"]["code"] == INVALID_PARAMS


# -- cycle de vie d'une session ---------------------------------------------------------


def test_status_is_idle_before_any_connection(client: Client) -> None:
    result = client.call("status")["result"]
    assert result["state"] == State.IDLE.value
    assert result["device"] is None


def test_connect_then_status_reports_the_device(client: Client, backend: FakeBackend) -> None:
    connected = client.call("connect", lat=48.8584, lon=2.2945)["result"]
    assert connected["udid"] == FAKE_DEVICE.udid

    status = client.call("status")["result"]
    assert status["state"] == State.SIMULATING.value
    assert status["desired"] == {"lat": 48.8584, "lon": 2.2945}
    assert backend.last_sample.lat == pytest.approx(48.8584)


def test_set_location_applies_immediately(client: Client, backend: FakeBackend) -> None:
    """Sans application immédiate, un clic dans l'UI aurait jusqu'à 1 s de latence."""
    client.call("connect", lat=48.0, lon=2.0)
    before = len(backend.samples)

    client.call("set_location", lat=40.689, lon=-74.044)

    assert len(backend.samples) > before
    assert backend.last_sample.lat == pytest.approx(40.689)


def test_set_location_without_a_session_is_a_device_error(client: Client) -> None:
    error = client.call("set_location", lat=48.0, lon=2.0)["error"]
    assert error["code"] == DEVICE_ERROR
    assert "connect" in error["message"]


def test_heartbeat_keeps_reasserting_the_desired_position(client: Client, backend: FakeBackend) -> None:
    """LE comportement qui justifie l'existence de ce serveur (cause C1)."""
    client.call("connect", lat=48.8584, lon=2.2945)
    count = len(backend.samples)

    time.sleep(0.4)  # plusieurs battements à 0,05 s

    assert len(backend.samples) > count
    assert all(s.lat == pytest.approx(48.8584) for s in backend.samples)


def test_clear_stops_asserting_but_keeps_the_session(client: Client, backend: FakeBackend) -> None:
    client.call("connect", lat=48.0, lon=2.0)
    assert client.call("clear")["result"]["cleared"] is True
    count = len(backend.samples)

    time.sleep(0.3)

    assert backend.clear_calls == 1
    assert len(backend.samples) == count, "la position ne doit plus être réaffirmée après clear"
    assert client.call("status")["result"]["device"] is not None


def test_disconnect_releases_the_device(client: Client, backend: FakeBackend) -> None:
    client.call("connect", lat=48.0, lon=2.0)
    assert client.call("disconnect")["result"]["disconnected"] is True

    assert backend.close_calls >= 1
    assert client.call("status")["result"]["state"] == State.IDLE.value


def test_reconnecting_replaces_the_previous_session(client: Client, backend: FakeBackend) -> None:
    client.call("connect", lat=48.0, lon=2.0)
    client.call("connect", lat=40.0, lon=-74.0)

    assert backend.close_calls >= 1
    assert client.call("status")["result"]["desired"] == {"lat": 40.0, "lon": -74.0}


def test_device_errors_are_distinguishable_from_internal_errors(short_socket_dir: Path, store) -> None:
    """L'UI doit dire « déverrouillez l'iPhone », pas « erreur interne »."""
    from locspoof.backend import DeviceNotTrustedError

    class Refusing(FakeBackend):
        def connect(self, udid=None):
            raise DeviceNotTrustedError("appareil verrouillé")

    server = RpcServer(
        backend_factory=Refusing, socket_path=short_socket_dir / "e.sock", heartbeat_s=0.05, store=store
    )
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = Client(server.socket_path)
        error = client.call("connect", lat=48.0, lon=2.0)["error"]
        assert error["code"] == DEVICE_ERROR
        assert "verrouillé" in error["message"]
        client.close()
    finally:
        server.stop()
        thread.join(timeout=3.0)


# -- transport -------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="permissions POSIX ; Windows utilise un jeton")
def test_socket_is_private_to_the_current_user(server: RpcServer) -> None:
    """Ce socket pilote la position d'un appareil : personne d'autre n'y touche.

    Sur Windows, la même frontière est assurée par un jeton lu depuis le profil
    utilisateur — cf. `rpc/transport.py`.
    """
    assert (server.socket_path.stat().st_mode & 0o777) == 0o600


def test_several_clients_are_served_concurrently(server: RpcServer) -> None:
    """L'UI ouvrira plusieurs connexions (statut périodique + actions)."""
    a, b = Client(server.socket_path), Client(server.socket_path)
    try:
        assert a.call("ping")["result"]["pong"] is True
        assert b.call("ping")["result"]["pong"] is True
    finally:
        a.close()
        b.close()


def test_stop_removes_the_socket_file(short_socket_dir: Path, backend: FakeBackend, store) -> None:
    path = short_socket_dir / "cleanup.sock"
    server = RpcServer(backend_factory=lambda: backend, socket_path=path, store=store)
    server.start()
    assert path.exists()
    server.stop()
    assert not path.exists()


def test_a_stale_socket_file_does_not_block_startup(short_socket_dir: Path, backend: FakeBackend, store) -> None:
    """Après un arrêt brutal, le socket orphelin ne doit pas empêcher de redémarrer."""
    path = short_socket_dir / "stale.sock"
    path.write_text("reliquat")

    server = RpcServer(backend_factory=lambda: backend, socket_path=path, store=store)
    server.start()
    try:
        assert path.exists(), "le point d'entrée doit être recréé"
    finally:
        server.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="limite propre à sockaddr_un")
def test_an_overlong_socket_path_is_explained_not_crashed(backend: FakeBackend, store) -> None:
    """La limite de sockaddr_un frappe aussi les vrais utilisateurs (dossier profond)."""
    server = RpcServer(backend_factory=lambda: backend, socket_path=Path("/tmp") / ("x" * 120) / "s.sock", store=store)
    with pytest.raises(ValueError, match="trop long"):
        server.start()


def test_a_live_instance_is_not_evicted(short_socket_dir: Path, backend: FakeBackend, store) -> None:
    """Supprimer un socket vivant couperait une instance en pleine simulation."""
    path = short_socket_dir / "live.sock"
    first = RpcServer(backend_factory=lambda: backend, socket_path=path, store=store)
    first.start()
    try:
        second = RpcServer(backend_factory=lambda: backend, socket_path=path, store=store)
        with pytest.raises(RuntimeError, match="écoute déjà"):
            second.start()
    finally:
        first.stop()


def test_unknown_method_names_the_likely_cause(client: Client) -> None:
    """Le cas fréquent n'est pas la faute de frappe mais la divergence de versions.

    Constaté en usage : une interface reconstruite avec une méthode nouvelle, face à un
    serveur encore lancé dans sa version d'avant. « Méthode inconnue » seul ne dit pas
    quoi faire ; le message doit nommer le redémarrage.
    """
    message = client.call("geocode_v2")["error"]["message"]

    assert "geocode_v2" in message
    assert "redémarrer" in message.lower()
    assert "status" in message, "la liste des méthodes servies doit aider au diagnostic"


def test_status_does_not_block_behind_a_slow_operation(short_socket_dir: Path, store) -> None:
    """LE bug « l'application plante » : une lecture d'état ne doit faire patienter personne.

    `connect` garde le verrou plusieurs secondes sur un vrai appareil (lockdown, montage du
    DDI, tunnel). L'interface interroge `status` chaque seconde ; si cette lecture attendait
    le même verrou, elle se figerait pendant toute la connexion en empilant une connexion
    bloquée par seconde.
    """
    import threading
    import time

    started = threading.Event()

    class SlowBackend(FakeBackend):
        def connect(self, udid=None):
            started.set()
            time.sleep(2.0)
            return super().connect(udid)

    server = RpcServer(backend_factory=SlowBackend, socket_path=short_socket_dir / "b.sock", heartbeat_s=0.05, store=store)
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        slow = Client(server.socket_path)
        threading.Thread(target=lambda: slow.call("connect", lat=48.0, lon=2.0), daemon=True).start()
        assert started.wait(3.0)

        probe = Client(server.socket_path)
        began = time.monotonic()
        result = probe.call("status")["result"]
        elapsed = time.monotonic() - began

        assert elapsed < 1.0, f"status a attendu {elapsed:.2f}s derrière connect"
        assert result["busy"] is True
        assert result["state"] == "busy"
        probe.close()
    finally:
        server.stop()
        thread.join(timeout=5.0)


def test_connect_without_coordinates_opens_the_link_only(client: Client, backend: FakeBackend) -> None:
    """Établir le lien est l'opération lente et faillible ; choisir un point est instantané.

    Les enchaîner de force obligerait l'utilisateur à désigner une position avant même de
    savoir si l'appareil répond.
    """
    connected = client.call("connect")["result"]
    assert connected["udid"] == FAKE_DEVICE.udid

    status = client.call("status")["result"]
    assert status["device"] is not None
    assert status["desired"] is None, "aucune position ne doit être imposée"
    assert backend.samples == [], "le lien seul ne doit rien injecter"


def test_status_reports_watched_devices(client: Client) -> None:
    """L'interface lit un statut qui se met à jour tout seul, elle n'interroge rien."""
    assert "devices" in client.call("status")["result"]


# -- favoris, historique, joystick (Phase 2) -------------------------------------------


def test_favorites_roundtrip_over_rpc(client: Client) -> None:
    created = client.call("add_favorite", name="Tour Eiffel", lat=48.8584, lon=2.2945)["result"]
    assert [f["name"] for f in client.call("list_favorites")["result"]] == ["Tour Eiffel"]

    assert client.call("delete_favorite", id=created["id"])["result"]["deleted"] is True
    assert client.call("list_favorites")["result"] == []


def test_connecting_records_history(client: Client) -> None:
    client.call("connect", lat=48.8584, lon=2.2945)
    client.call("disconnect")

    history = client.call("list_history")["result"]
    assert len(history) == 1
    assert history[0]["ended_at"] is not None
    assert history[0]["asserts"] >= 1


def test_history_can_be_cleared(client: Client) -> None:
    client.call("connect", lat=48.0, lon=2.0)
    client.call("disconnect")

    assert client.call("clear_history")["result"]["deleted"] >= 1
    assert client.call("list_history")["result"] == []


def test_nudge_moves_the_desired_position(client: Client, backend: FakeBackend) -> None:
    """Le joystick agit sur l'état désiré, pas sur une position absolue : la source de
    vérité reste unique et une rupture pendant le déplacement est réparée normalement."""
    client.call("connect", lat=48.0, lon=2.0)
    moved = client.call("nudge", heading=0, distance_m=111.32)["result"]

    assert moved["lat"] == pytest.approx(48.001, abs=1e-4)  # ~111 m plein nord
    assert moved["lon"] == pytest.approx(2.0, abs=1e-6)
    assert backend.last_sample.lat == pytest.approx(moved["lat"])


def test_nudge_east_changes_longitude(client: Client) -> None:
    client.call("connect", lat=0.0, lon=0.0)
    moved = client.call("nudge", heading=90, distance_m=111.32)["result"]

    assert moved["lon"] == pytest.approx(0.001, abs=1e-4)
    assert moved["lat"] == pytest.approx(0.0, abs=1e-6)


@pytest.mark.parametrize("distance", [0, -5, 5000])
def test_nudge_refuses_implausible_steps(client: Client, distance: float) -> None:
    """Un pas trop grand serait une téléportation, que le §2.1 refuse dès 25 m."""
    client.call("connect", lat=48.0, lon=2.0)
    assert client.call("nudge", heading=0, distance_m=distance)["error"]["code"] == INVALID_PARAMS


def test_nudge_without_a_position_is_refused(client: Client) -> None:
    client.call("connect")  # session ouverte, aucune position imposée
    assert client.call("nudge", heading=0)["error"]["code"] == DEVICE_ERROR


# -- tracé manuel (Phase 2) ------------------------------------------------------------


def test_plan_waypoints_builds_a_route_without_any_network(client: Client) -> None:
    """Le tracé manuel n'appelle ni géocodeur ni moteur de routage : il fonctionne hors ligne."""
    path = [[48.8584, 2.2945], [48.8600, 2.2960], [48.8620, 2.2980]]
    plan = client.call("plan_waypoints", waypoints=path, profile="walk")["result"]

    assert plan["samples"] > 0
    assert plan["duration_s"] > 0
    assert plan["waypoints"] > len(path), "les sommets doivent être densifiés"


def test_plan_waypoints_densifies_enough_for_motion(client: Client) -> None:
    """Un tracé cliqué a des sommets très espacés, que le seuil anti-téléportation du
    §2.1 refuserait sans densification."""
    plan = client.call(
        "plan_waypoints", waypoints=[[48.85, 2.29], [48.87, 2.31]], profile="car"
    )["result"]
    assert plan["samples"] > 10


@pytest.mark.parametrize(
    "waypoints",
    [[], [[48.0, 2.0]], [[48.0, 2.0], [91.0, 2.0]], [[48.0, 2.0], ["x", "y"]]],
)
def test_plan_waypoints_rejects_bad_input(client: Client, waypoints: list) -> None:
    assert client.call("plan_waypoints", waypoints=waypoints)["error"]["code"] == INVALID_PARAMS


def test_plan_waypoints_caps_the_number_of_points(client: Client) -> None:
    too_many = [[48.0 + i * 1e-5, 2.0] for i in range(2500)]
    assert client.call("plan_waypoints", waypoints=too_many)["error"]["code"] == INVALID_PARAMS


def test_planned_route_returns_a_drawable_polyline(client: Client) -> None:
    """L'interface doit pouvoir tracer l'itinéraire réel : c'est la seule preuve visible
    qu'il suit les routes plutôt qu'une ligne droite."""
    plan = client.call(
        "plan_waypoints", waypoints=[[48.85, 2.29], [48.87, 2.31]], profile="walk"
    )["result"]

    assert len(plan["polyline"]) >= 2
    assert all(len(point) == 2 for point in plan["polyline"])


def test_display_polyline_is_decimated_but_keeps_its_end(client: Client) -> None:
    """Décimée pour l'affichage, sans jamais s'arrêter avant l'arrivée."""
    from locspoof.rpc.server import RpcServer

    dense = [(48.0 + i * 1e-5, 2.0) for i in range(9000)]
    display = RpcServer._display_polyline(dense)

    assert len(display) <= RpcServer.DISPLAY_POLYLINE_MAX + 1
    assert display[-1] == [dense[-1][0], dense[-1][1]]


def test_connecting_alone_does_not_simulate(client: Client, backend: FakeBackend) -> None:
    """Ouvrir le lien n'impose aucune position — et ne doit pas s'annoncer comme simulant.

    Les deux états étaient confondus : `open()` marquait la session « simulating » alors que
    rien n'était injecté, et l'interface annonçait une simulation en cours dès la connexion.
    """
    client.call("connect")
    status = client.call("status")["result"]

    assert status["state"] == "connected"
    assert status["desired"] is None
    assert backend.samples == []


def test_simulating_starts_only_once_a_position_is_set(client: Client) -> None:
    client.call("connect")
    client.call("set_location", lat=48.8584, lon=2.2945)

    assert client.call("status")["result"]["state"] == "simulating"


def test_clear_returns_to_connected_not_idle(client: Client) -> None:
    """Le lien reste ouvert après `clear` : l'état redevient « connecté », pas « inactif »."""
    client.call("connect", lat=48.0, lon=2.0)
    client.call("clear")

    status = client.call("status")["result"]
    assert status["state"] == "connected"
    assert status["device"] is not None


@pytest.mark.skipif(
    sys.platform not in ("darwin", "win32"),
    reason="veille suspendue implémentée sur macOS et Windows uniquement",
)
def test_connecting_suspends_system_sleep(client: Client, server: RpcServer) -> None:
    """La veille de l'hôte coupe le lien (cause C2) : elle est suspendue tant que la
    session vit, et rétablie dès qu'elle se ferme.

    Vaut pour macOS et Windows, chacun avec son mécanisme — `caffeinate` d'un côté,
    `SetThreadExecutionState` de l'autre. Le test observe le résultat, pas le moyen.
    """
    assert client.call("status")["result"]["keep_awake"] is False

    client.call("connect")
    assert client.call("status")["result"]["keep_awake"] is True

    client.call("disconnect")
    assert client.call("status")["result"]["keep_awake"] is False


def test_keep_awake_failure_never_blocks_a_session(short_socket_dir: Path, store) -> None:
    """Garder la machine éveillée est un confort, pas une condition : un échec ne doit
    jamais empêcher une simulation de démarrer."""
    import threading

    from locspoof.keepawake import KeepAwake

    class Broken(KeepAwake):
        def start(self) -> None:
            raise OSError("caffeinate introuvable")

    server = RpcServer(
        backend_factory=FakeBackend, socket_path=short_socket_dir / "k.sock", heartbeat_s=0.05, store=store
    )
    server._keep_awake = Broken()
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = Client(server.socket_path)
        # L'échec est encaissé par le serveur : la connexion aboutit malgré tout.
        result = client.call("connect", lat=48.0, lon=2.0)
        assert "error" not in result, result
        client.close()
    finally:
        server.stop()
        thread.join(timeout=3.0)
