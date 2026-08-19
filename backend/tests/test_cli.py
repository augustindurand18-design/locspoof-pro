"""La CLI Phase 0, testée sans appareil."""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from locspoof.cli import main, parse_duration


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("30s", 30), ("30m", 1800), ("8h", 28800), ("45", 45), ("1.5h", 5400), (" 2 m ", 120)],
)
def test_parse_duration(text: str, seconds: float) -> None:
    assert parse_duration(text) == seconds


@pytest.mark.parametrize("text", ["", "30j", "abc", "-5m"])
def test_parse_duration_rejects_garbage(text: str) -> None:
    with pytest.raises(ValueError):
        parse_duration(text)


def test_selftest_passes_a_simulated_eight_hour_hold() -> None:
    """Le POC se vérifie lui-même sur une machine sans iPhone — donc en CI."""
    result = CliRunner().invoke(main, ["selftest", "--hold", "8h"])

    assert result.exit_code == 0, result.output
    assert "OK" in result.output
    assert "28801 positions injectées" in result.output


def test_help_lists_the_phase0_commands() -> None:
    result = CliRunner().invoke(main, ["--help"])

    assert result.exit_code == 0
    for command in ("devices", "mount-ddi", "set", "clear", "selftest"):
        assert command in result.output


# -- commande `play` (Phase 1) ---------------------------------------------------------

GPX_TEMPLATE = """<?xml version="1.0"?>
<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">
  <trk><trkseg>
{points}
  </trkseg></trk>
</gpx>
"""


def _write_gpx(tmp_path, count: int, step: float = 0.00002):
    points = "\n".join(
        f'      <trkpt lat="{48.8584 + i * step:.6f}" lon="2.294500"/>' for i in range(count)
    )
    path = tmp_path / "trip.gpx"
    path.write_text(GPX_TEMPLATE.format(points=points), encoding="utf-8")
    return path


def test_play_dry_run_needs_no_device(tmp_path) -> None:
    """Le trajet complet se génère et se valide sans iPhone — donc en CI."""
    gpx = _write_gpx(tmp_path, 400)
    result = CliRunner().invoke(main, ["play", "--gpx", str(gpx), "--profile", "walk", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "positions générées" in result.output
    assert "aucun appareil sollicité" in result.output


def test_play_is_reproducible_with_a_seed(tmp_path) -> None:
    """Persona A (§1.2) : des trajets déterministes, rejouables à l'identique en CI."""
    gpx = _write_gpx(tmp_path, 400)
    args = ["play", "--gpx", str(gpx), "--profile", "walk", "--seed", "99", "--dry-run"]
    first = CliRunner().invoke(main, args)
    second = CliRunner().invoke(main, args)

    assert first.output == second.output


def test_play_rejects_a_sparse_gpx(tmp_path) -> None:
    """Points trop espacés : refus explicite et actionnable, pas une téléportation muette."""
    gpx = _write_gpx(tmp_path, 5, step=0.01)  # ~1 km entre deux points
    result = CliRunner().invoke(main, ["play", "--gpx", str(gpx), "--dry-run"])

    assert result.exit_code == 2
    assert "refusé" in result.output
    assert "25 m" in result.output


def test_play_rejects_a_gpx_with_a_single_point(tmp_path) -> None:
    gpx = _write_gpx(tmp_path, 1)
    result = CliRunner().invoke(main, ["play", "--gpx", str(gpx), "--dry-run"])

    assert result.exit_code == 2
    assert "moins de deux points" in result.output


def test_faster_profile_yields_a_shorter_trip(tmp_path) -> None:
    """Vérification de bon sens : la voiture met moins longtemps que la marche."""
    gpx = _write_gpx(tmp_path, 400)
    runner = CliRunner()
    walk = runner.invoke(main, ["play", "--gpx", str(gpx), "--profile", "walk", "--seed", "1", "--dry-run"])
    car = runner.invoke(main, ["play", "--gpx", str(gpx), "--profile", "car", "--seed", "1", "--dry-run"])

    walk_samples = int(walk.output.split()[0])
    car_samples = int(car.output.split()[0])
    assert car_samples < walk_samples


# -- commande `trip` (itinéraire adresse -> adresse) -----------------------------------


def _fake_router_module(monkeypatch, polyline=None, error=None):
    """Remplace `Router` par un `FakeRouter` — la CLI se teste sans Valhalla ni réseau."""
    import locspoof.routing as routing
    from locspoof.routing import GeocodeResult
    from locspoof.routing.fakes import FakeRouter

    router = FakeRouter(
        addresses={
            "tour eiffel": GeocodeResult(lat=48.8584, lon=2.2945, label="Tour Eiffel, Paris"),
            "louvre": GeocodeResult(lat=48.8606, lon=2.3376, label="Musée du Louvre, Paris"),
        },
        polyline=polyline,
        fail_route=error is not None,
    )
    monkeypatch.setattr(routing, "Router", lambda **kwargs: router)
    return router


def test_trip_resolves_addresses_and_builds_a_route(monkeypatch) -> None:
    _fake_router_module(monkeypatch)
    result = CliRunner().invoke(
        main, ["trip", "--from", "tour eiffel", "--to", "louvre", "--profile", "walk", "--dry-run"]
    )

    assert result.exit_code == 0, result.output
    assert "Tour Eiffel" in result.output
    assert "Musée du Louvre" in result.output
    assert "positions" in result.output


def test_trip_accepts_raw_coordinates_without_geocoding(monkeypatch) -> None:
    """Un point sans adresse (milieu d'un parc) doit rester utilisable."""
    router = _fake_router_module(monkeypatch)
    result = CliRunner().invoke(
        main, ["trip", "--from", "48.8584,2.2945", "--to", "48.8606,2.3376", "--dry-run"]
    )

    assert result.exit_code == 0, result.output
    assert router.geocode_calls == []


def test_trip_reports_an_unknown_address(monkeypatch) -> None:
    _fake_router_module(monkeypatch)
    result = CliRunner().invoke(main, ["trip", "--from", "zzz inconnue", "--to", "louvre", "--dry-run"])

    assert result.exit_code == 2
    assert "introuvable" in result.output


def test_trip_exports_a_replayable_gpx(monkeypatch, tmp_path) -> None:
    """Le pont entre l'usage interactif et le déterminisme exigé par le persona A."""
    _fake_router_module(monkeypatch)
    gpx = tmp_path / "itineraire.gpx"
    trip_result = CliRunner().invoke(
        main,
        ["trip", "--from", "tour eiffel", "--to", "louvre", "--export-gpx", str(gpx), "--dry-run"],
    )
    assert trip_result.exit_code == 0, trip_result.output
    assert gpx.exists()

    replay = CliRunner().invoke(main, ["play", "--gpx", str(gpx), "--profile", "walk", "--dry-run"])
    assert replay.exit_code == 0, replay.output


# -- garde-fou sur l'interface ---------------------------------------------------------


def _frontend(name: str) -> str:
    from pathlib import Path

    return (Path(__file__).resolve().parents[2] / "frontend" / "src" / name).read_text(encoding="utf-8")


def test_every_ui_entry_point_is_defined() -> None:
    """Vérifie que les fonctions câblées à l'interface existent réellement.

    Ce test existe parce que le contraire est arrivé : un bloc entier (tracé, joystick,
    favoris, historique, GPX) n'a pas été inséré, l'édition ayant échoué en silence. Le
    JavaScript restait syntaxiquement valide — `node --check` passait — mais la première
    référence levait une ReferenceError au démarrage, interrompant l'installation de tous
    les gestionnaires : plus un bouton, plus un geste, interface figée.

    Liste explicite plutôt qu'analyse automatique : une heuristique sur « tout ce qui
    ressemble à un appel » confond le texte des messages et le CSS des gabarits avec des
    fonctions, et un test qui crie au loup finit ignoré.
    """
    import re

    source = _frontend("app.js")
    required = [
        "initMap", "installTrackpadGestures", "setBasemap",
        "ensureRouteLayer", "applyRoute", "drawRoute", "fitRoute",
        "planRoute", "togglePlay", "setSpeedFactor",
        "installJoystick", "nudge", "startJoystick", "stopJoystick", "moveJoystick", "loadProfiles",
        "refreshFavorites", "addFavorite",
        "refreshHistory", "clearHistory",
        "showWelcomeIfFirstRun", "maybeDiagnoseWireless", "connectDevice", "apply", "primaryAction", "release", "search", "showSimulationState",
        "refreshDevices", "refreshStatus", "applyDeviceState",
        "toggleFollow", "setFollow", "recentre", "followIfNeeded", "setTransport", "prepareWireless", "diagnoseWireless", "setTheme",
    ]
    missing = [
        name
        for name in required
        if not re.search(rf"(?:async\s+)?function\s+{name}\b|const\s+{name}\s*=", source)
    ]
    assert not missing, f"fonctions câblées mais non définies : {missing}"


def test_every_ui_function_is_actually_wired() -> None:
    """Une fonction définie mais jamais appelée est du code mort — ou, bien pire, une
    fonctionnalité silencieusement absente.

    Ce test complète le précédent, et existe pour la même raison : `drawRoute` et
    `fitRoute` ont été écrites, testées côté serveur, documentées… et jamais appelées,
    l'édition censée les brancher ayant échoué sans bruit. L'interface ne montrait aucune
    erreur : simplement, l'itinéraire ne s'affichait pas.
    """
    import re

    source = _frontend("app.js")
    source = re.sub(r"//[^\n]*", "", source)

    unwired = []
    for name in re.findall(r"(?:async\s+)?function\s+(\w+)\s*\(", source):
        # Une définition, puis au moins une référence ailleurs : appel direct, ou passage
        # en gestionnaire d'événement.
        uses = len(re.findall(rf"\b{name}\b", source))
        if uses < 2:
            unwired.append(name)
    assert not unwired, f"fonctions définies mais jamais utilisées : {unwired}"


def test_every_element_id_used_by_the_ui_exists_in_the_markup() -> None:
    """Un `el("...")` sur un identifiant absent renvoie null, et le `.addEventListener`
    qui suit interrompt tout le démarrage — même classe de panne que ci-dessus."""
    import re

    ids_in_html = set(re.findall(r'id="([^"]+)"', _frontend("index.html")))
    ids_in_js = set(re.findall(r'el\("([^"]+)"\)', _frontend("app.js")))

    assert not (ids_in_js - ids_in_html), f"identifiants absents du HTML : {sorted(ids_in_js - ids_in_html)}"
