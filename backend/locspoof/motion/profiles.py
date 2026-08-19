"""Chargement et validation des profils cinématiques (§2.1, `data/profiles.yaml`).

Pur : aucune I/O réseau, aucun import de `locspoof.protocol`. La seule I/O est la lecture
d'un fichier local, déjà présente sur disque (livré avec l'app, ou remplacé par le canal de
mise à jour des règles décrit en §3.3).
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

def _default_profiles_path() -> Path:
    """Emplacement de `profiles.yaml`, en dépôt comme en application empaquetée.

    PyInstaller extrait les données dans un dossier temporaire signalé par `sys._MEIPASS`,
    où l'arborescence du dépôt n'existe plus : un chemin calculé depuis `__file__` y pointe
    dans le vide. Le défaut a échoué exactement ainsi dans l'application livrée, alors que
    tout fonctionnait depuis les sources — d'où cette résolution explicite plutôt qu'un
    chemin relatif unique.
    """
    bundled = getattr(sys, "_MEIPASS", None)
    if bundled:
        return Path(bundled) / "data" / "profiles.yaml"
    return Path(__file__).resolve().parents[3] / "data" / "profiles.yaml"


DEFAULT_PROFILES_PATH = _default_profiles_path()

REQUIRED_KEYS = {
    "v_cruise_mps",
    "v_max_mps",
    "a_max_mps2",
    "decel_max_mps2",
    "jerk_max_mps3",
    "turn_radius_min_m",
    "a_lat_max_mps2",
    "micro_pauses",
    "road_snapping",
}


class ProfileError(Exception):
    """Un profil est absent, mal formé, ou viole une contrainte physique évidente."""


@dataclass(frozen=True)
class Profile:
    """Bornes cinématiques d'un profil de mouvement (§2.1)."""

    name: str
    v_cruise_mps: float
    v_max_mps: float
    a_max_mps2: float
    decel_max_mps2: float
    jerk_max_mps3: float
    turn_radius_min_m: float
    a_lat_max_mps2: float
    micro_pauses: bool
    road_snapping: bool

    def __post_init__(self) -> None:
        if not (0 < self.v_cruise_mps <= self.v_max_mps):
            raise ProfileError(f"{self.name} : v_cruise_mps doit être dans ]0, v_max_mps]")
        for field in ("a_max_mps2", "decel_max_mps2", "jerk_max_mps3", "turn_radius_min_m", "a_lat_max_mps2"):
            if getattr(self, field) <= 0:
                raise ProfileError(f"{self.name} : {field} doit être strictement positif")

    def turn_speed_limit_mps(self, radius_m: float) -> float:
        """v_max locale en virage = √(a_lat_max · R) (§2.1).

        Borné par `v_max_mps` : un grand rayon ne doit pas autoriser une vitesse
        supérieure au plafond du profil.
        """
        return min(self.v_max_mps, (self.a_lat_max_mps2 * max(radius_m, 0.0)) ** 0.5)


def load_profiles(path: Path = DEFAULT_PROFILES_PATH) -> dict[str, Profile]:
    """Charge et valide tous les profils de `path`. Lève `ProfileError` sur tout défaut."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ProfileError(f"fichier de profils introuvable : {path}") from exc
    except yaml.YAMLError as exc:
        raise ProfileError(f"YAML invalide dans {path} : {exc}") from exc

    if not isinstance(raw, dict) or not raw:
        raise ProfileError(f"{path} ne contient aucun profil")

    profiles: dict[str, Profile] = {}
    for name, fields in raw.items():
        profiles[name] = _build_profile(name, fields)
    return profiles


def _build_profile(name: str, fields: Any) -> Profile:
    if not isinstance(fields, dict):
        raise ProfileError(f"{name} : entrée de profil invalide")
    missing = REQUIRED_KEYS - fields.keys()
    if missing:
        raise ProfileError(f"{name} : clés manquantes {sorted(missing)}")
    try:
        return Profile(name=name, **{k: fields[k] for k in REQUIRED_KEYS})
    except (TypeError, ValueError) as exc:
        raise ProfileError(f"{name} : {exc}") from exc
