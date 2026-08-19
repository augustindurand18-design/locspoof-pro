"""COUCHE FRAGILE. Tout ce qui connaît iOS, lockdown, le DDI et le canal DVT.

Règle d'or du projet : `locspoof.motion`, `locspoof.risk` et `locspoof.session` ne doivent
**jamais** importer ce paquet. Le lien passe par `locspoof.backend.LocationBackend`.
C'est ce qui permet de réparer une rupture de protocole sans toucher au reste.

L'import est volontairement paresseux : `pymobiledevice3` tire une grosse arborescence de
dépendances, et rien de tout ça ne doit être chargé par la CI qui teste la logique métier.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from locspoof.protocol.pmd3 import (
        Pmd3Backend,
        set_transport,
        enable_developer_mode,
        list_devices,
        reveal_developer_mode,
        transport,
        present_udids,
        prepare_wireless,
        diagnose_wireless,
    )

__all__ = [
    "Pmd3Backend",
    "list_devices",
    "reveal_developer_mode",
    "enable_developer_mode",
    "transport",
    "set_transport",
    "present_udids",
    "prepare_wireless",
    "diagnose_wireless",
]


def __getattr__(name: str) -> Any:
    if name in __all__:
        from locspoof.protocol import pmd3

        return getattr(pmd3, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
