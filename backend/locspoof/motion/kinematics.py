"""Suivi de vitesse à jerk borné, pas à pas dans le temps (§2.1).

Note de conception : une première version calculait un profil de vitesse "à l'avance" par
segment (waypoint à waypoint), en redémarrant une rampe d'accélération à chaque waypoint.
Les tests de plausibilité (P3) ont révélé que ça produit de faux pics d'accélération dès que
deux waypoints consécutifs sont très rapprochés (le cas normal d'une polyligne dense, requise
par le seuil anti-téléportation de 25 m) : le redémarrage de rampe à chaque waypoint n'a
aucun sens physique. Cette version suit la vitesse en continu le long de tout le trajet,
vers une cible qui varie dans l'espace (limitation en virage) — voir `route.py`.
"""

from __future__ import annotations

from dataclasses import dataclass

from locspoof.motion.profiles import Profile


@dataclass(frozen=True)
class KinematicState:
    """Vitesse et accélération courantes, portées d'un pas de temps à l'autre."""

    v_mps: float
    a_mps2: float


def step_toward(state: KinematicState, v_target_mps: float, profile: Profile, dt_s: float) -> KinematicState:
    """Un pas de temps vers `v_target_mps`, bornes a_max/decel_max/jerk_max respectées.

    Jamais d'échelon de vitesse (§2.1) : l'accélération elle-même est bornée en variation
    (jerk), pas seulement en amplitude — c'est ce qui produit le profil "en S" au lieu d'un
    passage brutal d'une vitesse à l'autre.
    """
    if v_target_mps >= state.v_mps:
        desired_accel = min(profile.a_max_mps2, (v_target_mps - state.v_mps) / dt_s)
    else:
        desired_accel = max(-profile.decel_max_mps2, (v_target_mps - state.v_mps) / dt_s)

    max_delta = profile.jerk_max_mps3 * dt_s
    accel = state.a_mps2 + max(-max_delta, min(max_delta, desired_accel - state.a_mps2))
    v = state.v_mps + accel * dt_s

    if v < 0:
        # Une décélération bornée peut faire passer la vitesse sous zéro en un pas : on
        # s'arrête, on ne repart pas en marche arrière.
        #
        # **Le piège** : ramener à `max(0, cible)` — ce que faisait ce code — envoyait la
        # vitesse directement *sur la cible* quand celle-ci était élevée, soit un bond de
        # la vitesse négative à plusieurs m/s en un pas. Mesuré : +2,07 m/s² sur un profil
        # borné à 1,2, en sortie de micro-pause. Le repli correct est le repos, pas la
        # cible.
        v = 0.0
        accel = (v - state.v_mps) / dt_s
    elif (v_target_mps - state.v_mps) * (v_target_mps - v) < 0:
        # L'inertie du jerk borné fait dépasser la cible sur le dernier pas avant de
        # l'atteindre : on s'arrête pile dessus plutôt que d'osciller autour. Ici
        # l'accélération requise est bien *plus petite* que celle déjà bornée, la cible
        # étant comprise entre l'ancienne et la nouvelle vitesse.
        v = v_target_mps
        accel = (v - state.v_mps) / dt_s
    return KinematicState(v_mps=v, a_mps2=accel)
