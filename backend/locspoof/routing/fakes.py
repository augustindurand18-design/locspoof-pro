"""Routage sans réseau, pour la CI et le développement hors ligne.

Pendant de `FakeBackend` (Phase 0) : la chaîne complète adresse → trajet → injection se
teste sans Valhalla, sans Nominatim et sans iPhone.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from locspoof.routing.contract import (
    AddressNotFoundError,
    GeocodeResult,
    NoRouteFoundError,
)


@dataclass
class FakeRouter:
    """Géocodeur et routeur déterministes, pilotés par les tests.

    `addresses` mappe une adresse à un résultat ; toute autre adresse lève
    `AddressNotFoundError`. `polyline` est retournée telle quelle par `route` — les tests
    la fixent pour contrôler exactement ce que `motion/` reçoit en entrée.
    """

    addresses: dict[str, GeocodeResult] = field(default_factory=dict)
    polyline: list[tuple[float, float]] | None = None
    fail_route: bool = False

    geocode_calls: list[str] = field(default_factory=list)
    route_calls: list[tuple[tuple[float, float], tuple[float, float], str]] = field(default_factory=list)

    def geocode(self, address: str) -> GeocodeResult:
        self.geocode_calls.append(address)
        try:
            return self.addresses[address]
        except KeyError as exc:
            raise AddressNotFoundError(f"adresse introuvable : {address}") from exc

    def route(
        self, origin: tuple[float, float], destination: tuple[float, float], profile: str
    ) -> list[tuple[float, float]]:
        self.route_calls.append((origin, destination, profile))
        if self.fail_route:
            raise NoRouteFoundError(f"aucun itinéraire {profile} entre {origin} et {destination}")
        if self.polyline is not None:
            return list(self.polyline)
        # Par défaut : une ligne droite dense entre les deux points, suffisante pour que
        # `motion/` accepte l'entrée sans que le test ait à fabriquer une géométrie.
        steps = 50
        return [
            (
                origin[0] + (destination[0] - origin[0]) * i / steps,
                origin[1] + (destination[1] - origin[1]) * i / steps,
            )
            for i in range(steps + 1)
        ]
