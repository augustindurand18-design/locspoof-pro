"""Couche routage — testée intégralement sans réseau ni Valhalla.

Même principe qu'en Phase 0 avec `FakeBackend` : le transport HTTP est injecté, donc la
CI n'a besoin ni d'un Valhalla démarré, ni d'un Nominatim, ni d'Internet.
"""

from __future__ import annotations

import json

import pytest

from locspoof.motion.route import TELEPORT_THRESHOLD_M, generate_route, haversine_m
from locspoof.motion.profiles import load_profiles
from locspoof.routing import (
    AddressNotFoundError,
    FakeRouter,
    GeocodeResult,
    NoRouteFoundError,
    Router,
    RoutingUnavailableError,
    decode_polyline6,
    densify,
)

PARIS = (48.8584, 2.2945)
PROFILES = load_profiles()


def _transport(responses: dict[str, object]):
    """Transport factice : associe un fragment d'URL à une réponse JSON."""

    def transport(url: str, body: bytes | None, headers: dict[str, str]) -> bytes:
        for fragment, payload in responses.items():
            if fragment in url:
                if isinstance(payload, Exception):
                    raise payload
                return json.dumps(payload).encode()
        raise AssertionError(f"URL inattendue : {url}")

    return transport


# -- décodage de polyligne -------------------------------------------------------------


def test_polyline6_roundtrip_is_plausible() -> None:
    points = decode_polyline6("gis~|Aeu~aBiB_@")
    assert len(points) == 2
    assert 49.0 < points[0][0] < 50.0
    assert 1.0 < points[0][1] < 2.0


def test_truncated_polyline_is_rejected() -> None:
    with pytest.raises(ValueError):
        decode_polyline6("gis~|A\x7f")


# -- densification ---------------------------------------------------------------------


def test_densify_satisfies_the_teleport_threshold() -> None:
    """Le point d'intégration : Valhalla renvoie des points espacés, `motion` les refuse."""
    sparse = [(48.8584, 2.2945), (48.8684, 2.2945)]  # ~1,1 km en deux points
    dense = densify(sparse)

    gaps = [haversine_m(a, b) for a, b in zip(dense, dense[1:])]
    assert max(gaps) < TELEPORT_THRESHOLD_M


def test_densify_preserves_the_shape() -> None:
    """La densification insère des points, elle ne lisse pas et ne coupe pas les virages."""
    corner = [(48.8584, 2.2945), (48.8600, 2.2945), (48.8600, 2.3000)]
    dense = densify(corner)

    for point in corner:
        assert any(
            abs(point[0] - d[0]) < 1e-9 and abs(point[1] - d[1]) < 1e-9 for d in dense
        ), f"le sommet {point} a disparu du tracé"


def test_densify_drops_duplicate_points() -> None:
    """Valhalla en produit aux jonctions ; ils créeraient des segments sans direction."""
    dense = densify([(48.8584, 2.2945), (48.8584, 2.2945), (48.8590, 2.2945)])
    assert all(a != b for a, b in zip(dense, dense[1:]))


def test_densify_passes_through_short_polylines() -> None:
    assert densify([]) == []
    assert densify([PARIS]) == [PARIS]


# -- géocodage -------------------------------------------------------------------------


def test_geocode_returns_normalised_label() -> None:
    router = Router(transport=_transport({
        "/search": [{"lat": "48.8584", "lon": "2.2945", "display_name": "Tour Eiffel, Paris"}]
    }))
    result = router.geocode("tour eiffel")

    assert (result.lat, result.lon) == PARIS
    assert result.label == "Tour Eiffel, Paris"


def test_geocode_reports_unknown_address() -> None:
    router = Router(transport=_transport({"/search": []}))
    with pytest.raises(AddressNotFoundError):
        router.geocode("zzzz introuvable")


def test_geocode_rejects_empty_address_without_a_network_call() -> None:
    def exploding(url, body, headers):
        raise AssertionError("aucun appel réseau ne doit être fait pour une adresse vide")

    with pytest.raises(AddressNotFoundError):
        Router(transport=exploding).geocode("   ")


def test_unreachable_service_is_distinct_from_unknown_address() -> None:
    """« Ton adresse n'existe pas » et « notre serveur est tombé » demandent des actions
    opposées de l'utilisateur — les confondre serait un mauvais message d'erreur."""
    router = Router(transport=_transport({"/search": RoutingUnavailableError("connexion refusée")}))
    with pytest.raises(RoutingUnavailableError):
        router.geocode("tour eiffel")


# -- itinéraire ------------------------------------------------------------------------


def _valhalla_response(shape: str) -> dict:
    return {"trip": {"legs": [{"shape": shape}]}}


def test_route_decodes_valhalla_shape() -> None:
    router = Router(transport=_transport({"/route": _valhalla_response("gis~|Aeu~aBiB_@")}))
    shape = router.route(PARIS, (48.87, 2.30), "car")

    assert len(shape) >= 2


def test_route_maps_profiles_to_valhalla_costings() -> None:
    seen: dict = {}

    def transport(url, body, headers):
        seen["costing"] = json.loads(body)["costing"]
        return json.dumps(_valhalla_response("gis~|Aeu~aBiB_@")).encode()

    for profile, costing in [("walk", "pedestrian"), ("bike", "bicycle"), ("car", "auto")]:
        Router(transport=transport).route(PARIS, (48.87, 2.30), profile)
        assert seen["costing"] == costing


def test_boat_profile_is_rejected_for_routing() -> None:
    """§2.1 : `boat` n'a pas de contrainte de voirie — le router serait un contresens."""
    router = Router(transport=_transport({"/route": _valhalla_response("gis~|Aeu~aBiB_@")}))
    with pytest.raises(ValueError, match="boat"):
        router.route(PARIS, (48.87, 2.30), "boat")


def test_no_route_found_is_not_treated_as_an_outage() -> None:
    """Valhalla répond 200 avec un corps d'erreur : île sans pont, point dans un lac…"""
    router = Router(transport=_transport({"/route": {"error": "No path could be found"}}))
    with pytest.raises(NoRouteFoundError):
        router.route(PARIS, (48.87, 2.30), "car")


def test_malformed_valhalla_payload_is_reported_as_unavailable() -> None:
    router = Router(transport=_transport({"/route": {"unexpected": True}}))
    with pytest.raises(RoutingUnavailableError):
        router.route(PARIS, (48.87, 2.30), "car")


# -- intégration routing -> motion -----------------------------------------------------


def test_routed_polyline_feeds_motion_without_teleport_rejection() -> None:
    """Le test qui compte : la sortie de `routing` est acceptée par `motion`."""
    router = FakeRouter(
        addresses={
            "A": GeocodeResult(lat=48.8584, lon=2.2945, label="A"),
            "B": GeocodeResult(lat=48.8684, lon=2.2945, label="B"),
        }
    )
    a, b = router.geocode("A"), router.geocode("B")
    polyline = densify(router.route((a.lat, a.lon), (b.lat, b.lon), "walk"))

    samples = list(generate_route(polyline, PROFILES["walk"]))
    assert len(samples) > 60  # ~1,1 km à pied : plusieurs centaines de secondes


def test_fake_router_reports_unknown_address() -> None:
    with pytest.raises(AddressNotFoundError):
        FakeRouter().geocode("inconnue")


def test_fake_router_can_simulate_a_routing_failure() -> None:
    with pytest.raises(NoRouteFoundError):
        FakeRouter(fail_route=True).route(PARIS, (48.87, 2.30), "car")
