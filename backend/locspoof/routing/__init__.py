"""Géocodage et calcul d'itinéraire routier réel (extension Phase 1).

Cette couche a le droit de faire du réseau — contrairement à `motion/`, qui reste pur.
Elle ne connaît **ni iOS ni `locspoof.protocol`** : elle produit une polyligne, que
`motion/` consomme ensuite sans savoir d'où elle vient.

    adresse ─(geocode)→ (lat, lon) ─(route)→ polyligne routière ─(motion)→ (lat, lon, t)

Trois couches indépendantes : un incident OSM/Valhalla ne peut pas casser le canal iOS, et
une rupture de protocole iOS ne touche pas au routage.
"""

from __future__ import annotations

from locspoof.routing.contract import (
    AddressNotFoundError,
    GeocodeResult,
    NoRouteFoundError,
    RoutingError,
    RoutingUnavailableError,
)
from locspoof.routing.densify import densify
from locspoof.routing.fakes import FakeRouter
from locspoof.routing.valhalla import Router, decode_polyline6

__all__ = [
    "AddressNotFoundError",
    "FakeRouter",
    "GeocodeResult",
    "NoRouteFoundError",
    "Router",
    "RoutingError",
    "RoutingUnavailableError",
    "decode_polyline6",
    "densify",
]
