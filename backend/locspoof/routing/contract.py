"""Types et erreurs partagés par la couche routage.

Même philosophie qu'en Phase 0 : toute erreur d'une dépendance externe (HTTP, JSON,
Valhalla, Nominatim) est traduite en une erreur du domaine avec un message actionnable.
L'appelant ne voit jamais une `URLError` brute — il voit « adresse introuvable » ou
« service de routage injoignable », avec quoi faire.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


class RoutingError(Exception):
    """Échec d'une opération de géocodage ou de calcul d'itinéraire."""


class AddressNotFoundError(RoutingError):
    """Aucun résultat de géocodage pour cette adresse."""


class NoRouteFoundError(RoutingError):
    """Aucun itinéraire routier entre ces deux points pour ce profil.

    Cas légitimes, pas des bugs : une île sans pont pour `car`, deux continents, ou un
    point tombé au milieu d'un lac.
    """


class RoutingUnavailableError(RoutingError):
    """Le service (Valhalla/Nominatim) est injoignable ou en erreur.

    Distingué des deux précédents à dessein : « ton adresse n'existe pas » et « notre
    serveur est tombé » demandent des actions opposées de l'utilisateur.
    """


@dataclass(frozen=True)
class GeocodeResult:
    """Une adresse résolue en coordonnées."""

    lat: float
    lon: float
    label: str
    """Adresse normalisée telle que renvoyée par le géocodeur — à afficher pour
    confirmation : « Paris » peut désigner plusieurs endroits, l'utilisateur doit voir
    lequel a été retenu avant qu'on simule un trajet de 40 minutes vers le mauvais."""


class RoutingBackend(Protocol):
    """Contrat minimal du routage, sur le modèle de `LocationBackend` (§3.1).

    Deux méthodes : la surface à réimplémenter le jour où l'on change de moteur (ou où
    Valhalla casse) reste minuscule, et `FakeRouter` permet de tout tester sans réseau.
    """

    def geocode(self, address: str) -> GeocodeResult: ...

    def route(
        self, origin: tuple[float, float], destination: tuple[float, float], profile: str
    ) -> list[tuple[float, float]]: ...
