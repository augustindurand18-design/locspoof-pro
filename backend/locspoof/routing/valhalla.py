"""Client Valhalla (itinéraire) et Nominatim (géocodage), auto-hébergés.

Choix Valhalla plutôt qu'OSRM : ses profils de coût natifs (`auto`, `bicycle`,
`pedestrian`) correspondent directement aux profils de mouvement `car`/`bike`/`walk` du
§2.1, sans avoir à reconstruire cette distinction nous-mêmes.

Aucune nouvelle dépendance : `urllib` de la bibliothèque standard suffit pour deux appels
HTTP. Le transport est injectable, donc tout se teste sans réseau.

Rappel de la contrainte §4 : ces deux services sont **auto-hébergés**, pas des API tierces
facturées à la requête. Les URL par défaut pointent sur localhost, ce qui rend une
mauvaise configuration bruyante immédiatement plutôt que silencieusement facturée.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from locspoof.routing.contract import (
    AddressNotFoundError,
    GeocodeResult,
    NoRouteFoundError,
    RoutingUnavailableError,
)

logger = logging.getLogger(__name__)

DEFAULT_VALHALLA_URL = "http://localhost:8002"
DEFAULT_NOMINATIM_URL = "http://localhost:8080"
DEFAULT_TIMEOUT_S = 20.0

PROFILE_TO_COSTING = {
    "walk": "pedestrian",
    "bike": "bicycle",
    "car": "auto",
}
"""`boat` est absent volontairement : le §2.1 dit qu'il n'a pas de contrainte de voirie,
donc aucun graphe routier ne s'y applique. Demander un itinéraire routier pour un bateau
est une erreur d'usage, pas un cas à faire tomber sur un profil par défaut."""

Transport = Callable[[str, bytes | None, dict[str, str]], bytes]
"""Signature d'un transport HTTP : (url, corps ou None, en-têtes) -> corps de réponse."""


def _urllib_transport(url: str, body: bytes | None, headers: dict[str, str]) -> bytes:
    request = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=DEFAULT_TIMEOUT_S) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        raise RoutingUnavailableError(f"{url} a répondu {exc.code} : {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RoutingUnavailableError(
            f"{url} injoignable ({exc}) — vérifier que le service auto-hébergé est démarré."
        ) from exc


def decode_polyline6(encoded: str) -> list[tuple[float, float]]:
    """Décode une polyligne encodée Google, précision 6 (celle de Valhalla).

    Valhalla utilise 6 décimales là où l'algorithme Google original en utilise 5 : décoder
    avec la mauvaise précision produit une trajectoire dix fois trop petite, centrée près
    de (0, 0) — silencieusement plausible, donc à ne pas se tromper.
    """
    coordinates: list[tuple[float, float]] = []
    index = lat = lon = 0

    while index < len(encoded):
        for axis in ("lat", "lon"):
            shift = result = 0
            while True:
                if index >= len(encoded):
                    raise ValueError("polyligne tronquée")
                byte = ord(encoded[index]) - 63
                index += 1
                result |= (byte & 0x1F) << shift
                shift += 5
                if byte < 0x20:
                    break
            delta = ~(result >> 1) if result & 1 else (result >> 1)
            if axis == "lat":
                lat += delta
            else:
                lon += delta
        coordinates.append((lat / 1e6, lon / 1e6))
    return coordinates


class Router:
    """Géocodage Nominatim + itinéraire Valhalla, tous deux auto-hébergés."""

    def __init__(
        self,
        valhalla_url: str = DEFAULT_VALHALLA_URL,
        nominatim_url: str = DEFAULT_NOMINATIM_URL,
        transport: Transport | None = None,
    ) -> None:
        self.valhalla_url = valhalla_url.rstrip("/")
        self.nominatim_url = nominatim_url.rstrip("/")
        self._transport = transport or _urllib_transport

    def geocode(self, address: str) -> GeocodeResult:
        """Résout une adresse en coordonnées. Lève `AddressNotFoundError` si aucun résultat."""
        if not address.strip():
            raise AddressNotFoundError("adresse vide")

        query = urllib.parse.urlencode({"q": address, "format": "jsonv2", "limit": 1})
        payload = self._get_json(f"{self.nominatim_url}/search?{query}")

        if not payload:
            raise AddressNotFoundError(f"adresse introuvable : {address}")
        first = payload[0]
        try:
            return GeocodeResult(
                lat=float(first["lat"]),
                lon=float(first["lon"]),
                label=first.get("display_name", address),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise RoutingUnavailableError(f"réponse de géocodage inexploitable : {first!r}") from exc

    def route(
        self, origin: tuple[float, float], destination: tuple[float, float], profile: str
    ) -> list[tuple[float, float]]:
        """Itinéraire routier réel entre deux points, pour un profil de mouvement.

        Retourne la polyligne **brute** de Valhalla : ses points marquent les changements
        de direction, pas une cadence régulière. Passer par `densify()` avant de la donner
        à `motion.generate_route`, qui refuse les segments de plus de 25 m.
        """
        try:
            costing = PROFILE_TO_COSTING[profile]
        except KeyError as exc:
            raise ValueError(
                f"profil {profile!r} sans équivalent routier — attendu {sorted(PROFILE_TO_COSTING)}. "
                "Le profil 'boat' n'a pas de contrainte de voirie (§2.1) et ne se route pas."
            ) from exc

        body = json.dumps(
            {
                "locations": [
                    {"lat": origin[0], "lon": origin[1]},
                    {"lat": destination[0], "lon": destination[1]},
                ],
                "costing": costing,
                "directions_options": {"units": "kilometers"},
            }
        ).encode()

        payload = self._post_json(f"{self.valhalla_url}/route", body)
        return _shape_from_valhalla(payload, origin, destination, profile)

    # -- transport ---------------------------------------------------------------------

    def _get_json(self, url: str) -> Any:
        raw = self._transport(url, None, {"User-Agent": "locspoof/0.0.1"})
        return _parse_json(raw, url)

    def _post_json(self, url: str, body: bytes) -> Any:
        raw = self._transport(
            url, body, {"Content-Type": "application/json", "User-Agent": "locspoof/0.0.1"}
        )
        return _parse_json(raw, url)


def _parse_json(raw: bytes, url: str) -> Any:
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise RoutingUnavailableError(f"réponse non-JSON de {url}") from exc


def _shape_from_valhalla(
    payload: Any, origin: tuple[float, float], destination: tuple[float, float], profile: str
) -> list[tuple[float, float]]:
    """Extrait et concatène la géométrie des étapes de la réponse Valhalla."""
    if isinstance(payload, dict) and "error" in payload:
        # Valhalla répond 200 avec un corps d'erreur pour « pas d'itinéraire » : c'est une
        # situation légitime (île sans pont, point dans un lac), pas une panne de service.
        raise NoRouteFoundError(
            f"aucun itinéraire {profile} entre {origin} et {destination} : {payload['error']}"
        )

    try:
        legs = payload["trip"]["legs"]
    except (KeyError, TypeError) as exc:
        raise RoutingUnavailableError(f"réponse Valhalla inexploitable : {payload!r}") from exc

    shape: list[tuple[float, float]] = []
    for leg in legs:
        try:
            points = decode_polyline6(leg["shape"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RoutingUnavailableError(f"géométrie d'étape illisible : {exc}") from exc
        # Le dernier point d'une étape est le premier de la suivante : on évite le doublon,
        # qui créerait un segment de longueur nulle sans direction pour la cinématique.
        shape.extend(points[1:] if shape and points and points[0] == shape[-1] else points)

    if len(shape) < 2:
        raise NoRouteFoundError(f"itinéraire {profile} vide entre {origin} et {destination}")
    return shape
