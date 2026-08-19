"""Polyligne géographique -> flux `(lat, lon, t)` à 1 Hz (§2.1).

Pur : aucune I/O, aucun import de `locspoof.protocol`. Consomme une liste de waypoints
`(lat, lon)` déjà connue — import GPX, tracé manuel, ou sortie de `locspoof.routing`
(itinéraire réel, cf. docs/PHASE1_DESIGN.md) — ce module ne sait pas d'où elle vient.

Algorithme : limitation de vitesse spatiale (lissage avant/arrière classique — la vitesse
en un point est bornée par ce qu'on peut atteindre depuis le départ avec a_max, et par ce
qu'il faut pour s'arrêter/ralentir à temps avec decel_max), puis suivi temporel jerk-borné
de cette cible (`kinematics.step_toward`). Ce découplage évite de redémarrer une rampe
d'accélération à chaque waypoint — cf. note de `kinematics.py`.
"""

from __future__ import annotations

import bisect
import math
import random
from dataclasses import dataclass
from typing import Iterator, Literal

from locspoof.motion.kinematics import KinematicState, step_toward
from locspoof.motion.profiles import Profile

EARTH_RADIUS_M = 6_371_000.0
TELEPORT_THRESHOLD_M = 25.0
"""Tout saut au-delà de ce seuil est refusé en mode `realistic` (§2.1)."""

MICRO_PAUSE_MEAN_INTERVAL_S = 120.0
"""Intervalle moyen entre deux micro-pauses (§2.1 : feux rouges, respiration).

Processus de Poisson : à chaque pas, la probabilité de déclencher une pause vaut
`dt / MICRO_PAUSE_MEAN_INTERVAL_S`, ce qui donne des intervalles distribués
exponentiellement — un piéton ne s'arrête pas toutes les deux minutes pile.
"""

MICRO_PAUSE_MIN_S = 3.0
MICRO_PAUSE_MAX_S = 25.0
"""Bornes de durée d'une micro-pause : de la brève hésitation au feu rouge complet."""


@dataclass(frozen=True)
class Sample:
    """Un point du flux de sortie, prêt à être injecté via `LocationBackend.set_location`."""

    lat: float
    lon: float
    t: float


class TeleportRejected(Exception):
    """Levée en mode `realistic` sur un saut > `TELEPORT_THRESHOLD_M` (§2.1).

    Porte la distance refusée et une estimation de la durée qu'un trajet interpolé
    prendrait à ce profil, pour que l'appelant (CLI/UI) affiche l'avertissement prévu par
    le cahier des charges plutôt qu'un simple refus opaque.
    """

    def __init__(self, distance_m: float, estimated_duration_s: float) -> None:
        self.distance_m = distance_m
        self.estimated_duration_s = estimated_duration_s
        super().__init__(
            f"saut de {distance_m:.0f} m refusé en mode realistic (seuil {TELEPORT_THRESHOLD_M:.0f} m) — "
            f"trajet interpolé estimé à {estimated_duration_s:.0f} s"
        )


def haversine_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Distance grand cercle entre deux points `(lat, lon)` en degrés, en mètres."""
    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(h)))


def _bearing_change_rad(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
    """Angle de déviation (en radians) au point `b`, entre le segment a→b et b→c."""

    def bearing(p: tuple[float, float], q: tuple[float, float]) -> float:
        lat1, lon1 = map(math.radians, p)
        lat2, lon2 = map(math.radians, q)
        dlon = lon2 - lon1
        x = math.sin(dlon) * math.cos(lat2)
        y = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon)
        return math.atan2(x, y)

    delta = bearing(a, b) - bearing(b, c)
    return abs(math.atan2(math.sin(delta), math.cos(delta)))


def _turn_radius_m(deviation_rad: float, min_radius_m: float) -> float:
    """Rayon de virage approximatif à partir de l'angle de déviation.

    Approximation volontairement simple (pas de géométrie de virage exacte) : plus la
    déviation est marquée, plus le rayon effectif est petit, borné par le rayon minimal du
    profil (un vrai véhicule ne prend pas un virage plus serré que son rayon de braquage).
    """
    if deviation_rad < 1e-6:
        return math.inf
    return max(min_radius_m, min_radius_m / max(deviation_rad, 1e-6))


def _cumulative_distances(waypoints: list[tuple[float, float]]) -> list[float]:
    cum = [0.0]
    for a, b in zip(waypoints, waypoints[1:]):
        cum.append(cum[-1] + haversine_m(a, b))
    return cum


def _speed_limits(waypoints: list[tuple[float, float]], profile: Profile) -> list[float]:
    """Vitesse maximale "libre" en chaque waypoint : v_cruise, réduite en virage (§2.1)."""
    n = len(waypoints)
    limits = [profile.v_cruise_mps] * n
    for i in range(1, n - 1):
        deviation = _bearing_change_rad(waypoints[i - 1], waypoints[i], waypoints[i + 1])
        radius = _turn_radius_m(deviation, profile.turn_radius_min_m)
        limits[i] = min(profile.v_cruise_mps, profile.turn_speed_limit_mps(radius))
    return limits


def _smooth_speed_profile(cum: list[float], v_limit: list[float], profile: Profile) -> list[float]:
    """Lissage avant/arrière : la vitesse cible ne demande jamais plus que a_max/decel_max
    entre deux waypoints consécutifs (§1.1). Le respect du jerk est assuré séparément par
    `step_toward`, au moment du suivi temporel."""
    n = len(cum)
    v_fwd = [0.0] * n
    for i in range(1, n):
        ds = cum[i] - cum[i - 1]
        v_fwd[i] = min(v_limit[i], math.sqrt(v_fwd[i - 1] ** 2 + 2 * profile.a_max_mps2 * ds))

    v_bwd = [0.0] * n
    for i in range(n - 2, -1, -1):
        ds = cum[i + 1] - cum[i]
        v_bwd[i] = min(v_limit[i], math.sqrt(v_bwd[i + 1] ** 2 + 2 * profile.decel_max_mps2 * ds))

    return [min(f, b) for f, b in zip(v_fwd, v_bwd)]


def _starts_micro_pause(
    profile: Profile, s: float, total: float, v_mps: float, dt_s: float, rng: random.Random
) -> bool:
    """Tirage de Poisson : cette seconde déclenche-t-elle une micro-pause ? (§2.1)

    Écarté aux deux extrémités du trajet : le mobile y est déjà en train d'accélérer depuis
    l'arrêt ou de freiner vers l'arrêt, et y insérer une pause supplémentaire produirait un
    départ ou une arrivée hachés plutôt que réalistes. Écarté aussi à l'arrêt (`v` quasi
    nul), pour ne pas enchaîner deux pauses bout à bout.
    """
    if not profile.micro_pauses or v_mps < 0.5:
        return False
    edge_margin_m = max(profile.turn_radius_min_m, 10.0)
    if s < edge_margin_m or total - s < edge_margin_m:
        return False
    return rng.random() < dt_s / MICRO_PAUSE_MEAN_INTERVAL_S


def _point_at_distance(
    waypoints: list[tuple[float, float]], cum: list[float], s: float
) -> tuple[float, float]:
    s = max(0.0, min(s, cum[-1]))
    i = bisect.bisect_right(cum, s) - 1
    i = max(0, min(i, len(waypoints) - 2))
    segment_len = cum[i + 1] - cum[i]
    fraction = (s - cum[i]) / segment_len if segment_len > 0 else 0.0
    a, b = waypoints[i], waypoints[i + 1]
    return (a[0] + (b[0] - a[0]) * fraction, a[1] + (b[1] - a[1]) * fraction)


def generate_route(
    waypoints: list[tuple[float, float]],
    profile: Profile,
    *,
    mode: Literal["realistic", "instant"] = "realistic",
    dt_s: float = 1.0,
    rng: random.Random | None = None,
) -> Iterator[Sample]:
    """Génère le flux `(lat, lon, t)` correspondant au trajet `waypoints` selon `profile`.

    Un seul appel représente un trajet complet à l'arrêt à ses deux extrémités (départ et
    arrivée à vitesse nulle) — chaîner plusieurs trajets est laissé à l'appelant.

    `mode="instant"` téléporte directement à chaque waypoint sans vérification de saut —
    disponible mais à étiqueter comme non réaliste côté UI (§2.1). `mode="realistic"` lève
    `TeleportRejected` sur tout segment > 25 m entre deux waypoints consécutifs : c'est à
    l'appelant de fournir une polyligne déjà dense (import GPX, sortie de `routing/`), pas
    à ce module de deviner un chemin.

    `rng` est injecté (comme `clock`/`sleep` en Phase 0) pour que les micro-pauses soient
    reproductibles à graine fixée : sans ça, un test statistique qui échoue une fois sur
    cent serait indébogable.
    """
    if len(waypoints) < 2:
        raise ValueError("il faut au moins deux waypoints")

    rng = rng or random.Random()

    if mode == "instant":
        t = 0.0
        for lat, lon in waypoints:
            yield Sample(lat=lat, lon=lon, t=t)
            t += dt_s
        return

    for a, b in zip(waypoints, waypoints[1:]):
        distance = haversine_m(a, b)
        if distance > TELEPORT_THRESHOLD_M:
            estimated_s = distance / max(profile.v_cruise_mps, 0.1)
            raise TeleportRejected(distance, estimated_s)

    cum = _cumulative_distances(waypoints)
    total = cum[-1]

    if total == 0:
        yield Sample(lat=waypoints[0][0], lon=waypoints[0][1], t=0.0)
        return

    v_limit = _speed_limits(waypoints, profile)
    v_target = _smooth_speed_profile(cum, v_limit, profile)
    target_positions = cum

    def target_speed_at(s: float) -> float:
        i = bisect.bisect_right(target_positions, s) - 1
        i = max(0, min(i, len(target_positions) - 2))
        span = target_positions[i + 1] - target_positions[i]
        fraction = (s - target_positions[i]) / span if span > 0 else 0.0
        return v_target[i] + (v_target[i + 1] - v_target[i]) * fraction

    # Anticipation minimale : évaluer la cible exactement à la position courante crée un
    # point fixe au départ (position 0, vitesse cible 0, donc jamais d'accélération, donc
    # position toujours à 0). Regarder un peu devant — la distance qui serait parcourue à
    # la vitesse courante, avec un plancher pour le tout premier pas — brise ce blocage
    # sans changer le résultat une fois en mouvement (la cible réelle est de toute façon
    # interpolée, donc lisse).
    LOOKAHEAD_FLOOR_M = 0.5

    # Garde-fou : à vitesse nulle, `total / v_min_physically_plausible` plafonne le nombre
    # de pas légitimes. Un multiple confortable protège contre un bug de convergence futur
    # sans jamais couper un trajet réel — mieux qu'une boucle qui pend silencieusement.
    # Les micro-pauses immobilisent le mobile sans le faire avancer : leur budget de temps
    # est ajouté, sinon un trajet long et légitimement entrecoupé finirait par déclencher
    # une fausse alerte de non-convergence.
    expected_pauses = total / max(profile.v_cruise_mps, 0.1) / MICRO_PAUSE_MEAN_INTERVAL_S
    pause_budget_ticks = int(expected_pauses * MICRO_PAUSE_MAX_S * 10 / dt_s) if profile.micro_pauses else 0
    max_ticks = max(3600, int(total / max(profile.v_cruise_mps * 0.01, 1e-3))) + pause_budget_ticks + 100

    # Tolérance d'arrivée : le lissage avant/arrière opère sur la grille des waypoints,
    # la simulation temporelle avance par pas de `v * dt_s` — les deux grilles ne
    # s'alignent pas exactement, et l'approche finale peut immobiliser le mobile (v=0) à
    # quelques dizaines de cm à quelques mètres de la dernière coordonnée, sans jamais
    # l'atteindre pile (constaté : blocage net avec une tolérance de 0,2 m). Doit rester
    # strictement supérieure à `LOOKAHEAD_FLOOR_M` : en dessous, une zone morte existe où
    # la vitesse peut retomber à 0 avant d'être rentrée dans la tolérance, et plus aucune
    # règle ne fait avancer le mobile. Le choix (2 m) reste très en dessous de la précision
    # d'un GPS grand public réel (3-5 m) : aucun impact perceptible pour l'utilisateur.
    ARRIVAL_TOLERANCE_M = 2.0

    state = KinematicState(v_mps=0.0, a_mps2=0.0)
    s = 0.0
    t = 0.0
    pause_remaining_s = 0.0
    for _ in range(max_ticks):
        lat, lon = _point_at_distance(waypoints, cum, s)
        yield Sample(lat=lat, lon=lon, t=t)
        if total - s <= ARRIVAL_TOLERANCE_M:
            # Dernier pas : la distance restante est plus courte qu'un pas complet, donc
            # l'horodater d'une seconde pleine ferait chuter la vitesse apparente sur ce
            # seul intervalle — et remonter sur le précédent. Mesuré : jusqu'à 2,07 m/s²
            # d'accélération apparente sur un profil borné à 1,2, soit une violation de P3
            # entièrement due à la discrétisation, pas au mouvement.
            #
            # On émet donc le point d'arrivée avec sa durée *réelle* de parcours, ce qui
            # laisse la vitesse continue jusqu'au bout.
            remaining = total - s
            if remaining > 1e-6 and state.v_mps > 1e-6:
                t += remaining / state.v_mps
                lat, lon = _point_at_distance(waypoints, cum, total)
                yield Sample(lat=lat, lon=lon, t=t)
            return

        if pause_remaining_s > 0:
            pause_remaining_s -= dt_s
            target = 0.0
        elif _starts_micro_pause(profile, s, total, state.v_mps, dt_s, rng):
            pause_remaining_s = rng.uniform(MICRO_PAUSE_MIN_S, MICRO_PAUSE_MAX_S)
            target = 0.0
        else:
            lookahead = max(LOOKAHEAD_FLOOR_M, state.v_mps * dt_s)
            target = target_speed_at(min(total, s + lookahead))

        state = step_toward(state, target, profile, dt_s)
        s = min(total, s + state.v_mps * dt_s)
        t += dt_s
    raise RuntimeError(
        f"generate_route n'a pas convergé après {max_ticks} pas (total={total:.1f} m, "
        f"s={s:.1f} m, v={state.v_mps:.3f} m/s) — bug de convergence de la cible de vitesse"
    )
