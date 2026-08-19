"""Contrat de découplage entre la logique métier et la couche protocole.

CONTRAT GELÉ (cahier des charges §3.1). Ces cinq méthodes sont la seule chose que
`motion/`, `risk/` et la session voient d'un appareil iOS. Toute rupture de protocole
(nouvelle version d'iOS, changement dans pymobiledevice3) se répare en écrivant une
nouvelle implémentation de cette interface, sans toucher au reste du code.

Ne pas élargir cette interface sans une décision explicite au cahier des charges : chaque
méthode ajoutée est une méthode de plus à réimplémenter le jour de la rupture.

Note d'implémentation (ADR docs/adr/0001) : l'interface est **synchrone** alors que
`pymobiledevice3` est asynchrone. C'est délibéré — l'asyncio reste confiné dans
`protocol/`, et la logique métier (FSM de session, motion, risk) reste du code séquentiel
ordinaire, testable sans boucle d'événements.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


class LocationBackendError(Exception):
    """Échec d'une opération de la couche protocole.

    Toute exception propre à `pymobiledevice3` est traduite en `LocationBackendError` (ou
    une de ses sous-classes) à la frontière : la logique métier ne connaît pas les types
    d'exceptions de la couche fragile.
    """


class DeviceNotFoundError(LocationBackendError):
    """Aucun appareil ne correspond à l'UDID demandé (ou aucun appareil branché)."""


class DeviceNotTrustedError(LocationBackendError):
    """L'appareil est branché mais le pairing lockdown n'est pas établi (cause C3).

    Cas typiques : appareil verrouillé, « Faire confiance à cet ordinateur » pas encore
    accepté, record de pairing expiré. Jamais un échec silencieux — cf. §2.4 C3.
    """


class DeveloperDiskImageError(LocationBackendError):
    """Le DDI n'est pas monté et n'a pas pu l'être (cause C5).

    Inclut le cas « mode développeur désactivé sur l'appareil », qui demande une action
    manuelle de l'utilisateur (Réglages → Confidentialité et sécurité → Mode développeur).
    """


class SimulationLostError(LocationBackendError):
    """Le canal DVT a été perdu en cours de simulation (causes C1/C2/C4).

    Signal attendu par la boucle de maintien : elle réapplique l'état désiré après
    reconnexion, elle ne remonte pas l'erreur à l'utilisateur.
    """


@dataclass(frozen=True)
class DeviceInfo:
    """Identité de l'appareil connecté, telle que vue par la logique métier."""

    udid: str
    name: str
    product_type: str
    product_version: str
    transport: str = "USB"
    """Lien effectivement emprunté : « USB » ou « Wi-Fi ».

    Rapporté plutôt que déduit : un même appareil peut être joignable des deux façons, et
    l'utilisateur doit voir par lequel il est réellement connecté — pas ce qui était
    autorisé.
    """

    @property
    def is_wireless(self) -> bool:
        return self.transport != "USB"

    def __str__(self) -> str:
        return f"{self.name} ({self.product_type}, iOS {self.product_version}, {self.transport}) — {self.udid}"


@runtime_checkable
class LocationBackend(Protocol):
    """Les 5 méthodes que la logique métier connaît d'un appareil."""

    def connect(self, udid: str | None = None) -> DeviceInfo:
        """Ouvre une session de simulation et la maintient ouverte.

        Inclut tout ce qui est nécessaire pour que `set_location` fonctionne juste après :
        pairing lockdown, montage du DDI, tunnel, ouverture du canal DVT. `udid=None`
        sélectionne le premier appareil USB disponible.

        La session doit rester ouverte : la simulation est liée à la connexion qui l'a
        ouverte, pas à l'appareil (§2.4, cause C1).
        """
        ...

    def set_location(self, lat: float, lon: float) -> None:
        """Impose la position rapportée par l'appareil. Idempotent, appelable à 1 Hz."""
        ...

    def clear(self) -> None:
        """Rend la position réelle à l'appareil, session toujours ouverte."""
        ...

    def is_alive(self) -> bool:
        """Vrai tant que le canal de simulation est utilisable. Ne lève jamais."""
        ...

    def close(self) -> None:
        """Ferme tout proprement. Idempotent, ne lève jamais."""
        ...
