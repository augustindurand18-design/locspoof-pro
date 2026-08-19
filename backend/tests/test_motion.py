"""P3 : 100 % des trajets générés respectent les bornes physiques du profil (§1.1).

Aucun appareil requis — c'est tout l'intérêt de garder `motion/` pur (§3.1).
"""

from __future__ import annotations

import math
import random

import pytest

from locspoof.motion.profiles import Profile, ProfileError, load_profiles
from locspoof.motion.route import (
    TeleportRejected,
    TELEPORT_THRESHOLD_M,
    generate_route,
    haversine_m,
)

PROFILES = load_profiles()

# Un segment nord-sud assez long pour laisser chaque profil atteindre sa vitesse de
# croisière, dense pour rester sous le seuil anti-téléportation.
STRAIGHT_LINE = [(48.8500 + i * 0.00003, 2.3000) for i in range(400)]


def test_all_profiles_load_and_validate() -> None:
    assert set(PROFILES) == {"walk", "bike", "car", "boat"}


def test_profile_rejects_non_positive_bounds() -> None:
    with pytest.raises(ProfileError):
        Profile(
            name="broken",
            v_cruise_mps=1.0,
            v_max_mps=2.0,
            a_max_mps2=0.0,  # invalide
            decel_max_mps2=1.0,
            jerk_max_mps3=1.0,
            turn_radius_min_m=1.0,
            a_lat_max_mps2=1.0,
            micro_pauses=False,
            road_snapping=True,
        )


@pytest.mark.parametrize("name", ["walk", "bike", "car", "boat"])
def test_speed_never_exceeds_profile_ceiling(name: str) -> None:
    """P3 : v ≤ v_max, sur un trajet qui laisse le temps d'atteindre la croisière."""
    profile = PROFILES[name]
    samples = list(generate_route(STRAIGHT_LINE, profile, rng=random.Random(1)))

    speeds = [
        haversine_m((a.lat, a.lon), (b.lat, b.lon)) / (b.t - a.t)
        for a, b in zip(samples, samples[1:])
        if b.t > a.t
    ]
    assert speeds, "aucune vitesse mesurable"
    assert max(speeds) <= profile.v_max_mps * 1.01  # tolérance d'arrondi de discrétisation


@pytest.mark.parametrize("name", ["walk", "bike", "car", "boat"])
@pytest.mark.parametrize("seed", [0, 7, 42, 133, 256])
def test_acceleration_never_exceeds_profile_ceiling(name: str, seed: int) -> None:
    """P3 : a ≤ a_max (accélération) et décélération ≤ decel_max.

    Plusieurs graines fixées, et non une exécution non semée. Sans graine, les micro-pauses
    tombaient à des endroits différents à chaque exécution : le test passait la plupart du
    temps et échouait par intermittence, ce qui a masqué une violation réelle de 72 % —
    une décélération sous zéro renvoyait la vitesse *sur la cible* au lieu du repos. La
    graine 133 est celle qui l'avait révélée, gardée à ce titre.
    """
    profile = PROFILES[name]
    samples = list(generate_route(STRAIGHT_LINE, profile, rng=random.Random(seed)))

    speeds = [
        haversine_m((a.lat, a.lon), (b.lat, b.lon)) / (b.t - a.t)
        for a, b in zip(samples, samples[1:])
        if b.t > a.t
    ]
    accels = [(v2 - v1) for v1, v2 in zip(speeds, speeds[1:])]
    assert max(accels, default=0.0) <= profile.a_max_mps2 * 1.05
    assert min(accels, default=0.0) >= -profile.decel_max_mps2 * 1.05


def test_no_speed_step_at_departure() -> None:
    """§2.1 : profil en S, jamais un échelon de vitesse au démarrage."""
    profile = PROFILES["car"]
    samples = list(generate_route(STRAIGHT_LINE, profile))

    v0 = haversine_m((samples[0].lat, samples[0].lon), (samples[1].lat, samples[1].lon))
    assert v0 < profile.a_max_mps2 * 1.5  # premier pas : vitesse quasi nulle, pas v_cruise


def test_realistic_mode_rejects_teleport() -> None:
    profile = PROFILES["walk"]
    waypoints = [(48.8584, 2.2945), (48.9000, 2.3500)]  # très loin, un seul saut

    with pytest.raises(TeleportRejected) as excinfo:
        list(generate_route(waypoints, profile, mode="realistic"))
    assert excinfo.value.distance_m > TELEPORT_THRESHOLD_M
    assert excinfo.value.estimated_duration_s > 0


def test_instant_mode_allows_teleport() -> None:
    profile = PROFILES["walk"]
    waypoints = [(48.8584, 2.2945), (48.9000, 2.3500)]

    samples = list(generate_route(waypoints, profile, mode="instant"))
    assert len(samples) == 2
    assert (samples[0].lat, samples[0].lon) == waypoints[0]
    assert (samples[1].lat, samples[1].lon) == waypoints[1]


def test_short_hop_never_exceeds_bounds() -> None:
    """Trajet trop court pour atteindre v_cruise : la dichotomie ne doit pas dépasser les bornes."""
    profile = PROFILES["car"]
    short = [(48.8584 + i * 0.000005, 2.2945) for i in range(6)]  # quelques mètres

    samples = list(generate_route(short, profile))
    speeds = [
        haversine_m((a.lat, a.lon), (b.lat, b.lon)) / (b.t - a.t)
        for a, b in zip(samples, samples[1:])
        if b.t > a.t
    ]
    assert max(speeds, default=0.0) <= profile.v_max_mps * 1.01


def test_turn_speed_limit_matches_spec_formula() -> None:
    """§2.1 : v_max locale = √(a_lat_max · R)."""
    profile = PROFILES["car"]
    assert profile.turn_speed_limit_mps(10.0) == pytest.approx(math.sqrt(3.0 * 10.0))
    assert profile.turn_speed_limit_mps(1e6) == profile.v_max_mps  # borné par v_max


def test_generate_route_requires_two_waypoints() -> None:
    with pytest.raises(ValueError):
        list(generate_route([(0.0, 0.0)], PROFILES["walk"]))


# -- micro-pauses (§2.1) --------------------------------------------------------------

# Assez long pour que plusieurs micro-pauses tombent statistiquement dedans.
LONG_WALK = [(48.8500 + i * 0.00002, 2.3000) for i in range(1500)]


def _speeds(samples: list) -> list[float]:
    return [
        haversine_m((a.lat, a.lon), (b.lat, b.lon)) / (b.t - a.t)
        for a, b in zip(samples, samples[1:])
        if b.t > a.t
    ]


def test_micro_pauses_occur_for_walk() -> None:
    """§2.1 : arrêts courts (feux, respiration), activés par défaut pour walk/bike."""
    samples = list(generate_route(LONG_WALK, PROFILES["walk"], rng=random.Random(7)))
    speeds = _speeds(samples)

    stopped = [v for v in speeds if v < 0.05]
    assert stopped, "aucune micro-pause sur un long trajet à pied"


def test_micro_pauses_are_disabled_for_car() -> None:
    """`micro_pauses: false` dans le profil doit être respecté."""
    samples = list(generate_route(LONG_WALK, PROFILES["car"], rng=random.Random(7)))
    speeds = _speeds(samples)

    # Seuls le départ et l'arrivée sont à l'arrêt ; aucun arrêt au milieu du trajet.
    middle = speeds[10:-10]
    assert all(v > 0.05 for v in middle)


def test_micro_pauses_are_deterministic_with_a_seed() -> None:
    a = list(generate_route(LONG_WALK, PROFILES["walk"], rng=random.Random(11)))
    b = list(generate_route(LONG_WALK, PROFILES["walk"], rng=random.Random(11)))
    assert a == b


def test_micro_pauses_never_break_the_kinematic_bounds() -> None:
    """Un arrêt doit se faire en freinant, pas en coupant la vitesse d'un coup."""
    profile = PROFILES["walk"]
    samples = list(generate_route(LONG_WALK, profile, rng=random.Random(3)))
    speeds = _speeds(samples)
    accels = [v2 - v1 for v1, v2 in zip(speeds, speeds[1:])]

    assert max(speeds) <= profile.v_max_mps * 1.01
    assert max(accels, default=0.0) <= profile.a_max_mps2 * 1.05
    assert min(accels, default=0.0) >= -profile.decel_max_mps2 * 1.05


def test_profiles_file_is_found_where_the_code_expects_it() -> None:
    """Le chemin par défaut doit pointer sur un fichier réel.

    Ce test existe parce que le contraire est arrivé : le chemin était calculé depuis
    `__file__`, ce qui marche depuis les sources mais pointe dans le vide une fois
    l'application empaquetée (PyInstaller extrait les données ailleurs). L'application
    livrée démarrait, puis échouait au premier trajet — le seul chemin où ce fichier est lu.
    """
    from locspoof.motion.profiles import DEFAULT_PROFILES_PATH

    assert DEFAULT_PROFILES_PATH.is_file(), f"profils introuvables : {DEFAULT_PROFILES_PATH}"
    assert set(load_profiles(DEFAULT_PROFILES_PATH)) == {"walk", "bike", "car", "boat"}


def test_deceleration_below_zero_settles_at_rest_not_at_the_target() -> None:
    """Régression : une décélération bornée peut faire passer la vitesse sous zéro en un
    pas. Le repli doit être le repos, pas la vitesse cible.

    Ramener à `max(0, cible)` envoyait la vitesse directement sur une cible élevée — un
    bond de plusieurs m/s en un pas, mesuré à +2,07 m/s² sur un profil borné à 1,2.
    """
    from locspoof.motion.kinematics import KinematicState, step_toward

    profile = PROFILES["bike"]
    # Vitesse faible, forte décélération en cours, mais cible élevée : la configuration
    # exacte d'une sortie de micro-pause.
    state = KinematicState(v_mps=0.4, a_mps2=-profile.decel_max_mps2)
    result = step_toward(state, v_target_mps=5.5, profile=profile, dt_s=1.0)

    assert result.v_mps == 0.0
    assert abs(result.a_mps2) <= profile.decel_max_mps2 + 1e-9
