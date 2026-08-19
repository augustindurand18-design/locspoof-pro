"""Densification d'une polyligne routière.

Pièce d'intégration entre `routing/` et `motion/`. Valhalla renvoie une polyligne
*géométrique* : ses points marquent les changements de direction, pas une cadence
régulière. Une ligne droite d'autoroute de 800 m peut donc n'avoir que deux points — ce
que `motion.generate_route` refuse à raison (seuil anti-téléportation de 25 m, §2.1).

Ce module insère les points intermédiaires manquants **sans changer la forme du tracé** :
il subdivise les segments trop longs, il ne lisse rien et ne coupe aucun virage. La
cinématique reste entièrement le travail de `motion/`.
"""

from __future__ import annotations

import math

from locspoof.motion.route import TELEPORT_THRESHOLD_M, haversine_m

DEFAULT_MAX_SPACING_M = TELEPORT_THRESHOLD_M / 2
"""Moitié du seuil, pas le seuil lui-même : viser 25 m pile laisserait des segments à la
limite exacte, qu'une imprécision d'arrondi suffirait à faire basculer en refus."""


def densify(
    polyline: list[tuple[float, float]], max_spacing_m: float = DEFAULT_MAX_SPACING_M
) -> list[tuple[float, float]]:
    """Insère des points pour qu'aucun segment ne dépasse `max_spacing_m`.

    Interpolation linéaire en degrés : sur des segments de quelques dizaines de mètres,
    l'écart avec une interpolation en grand cercle est de l'ordre du micromètre —
    négligeable devant la précision d'un GPS réel, et bien plus simple à vérifier.

    Les points strictement dupliqués sont éliminés au passage : Valhalla en produit aux
    jonctions de manœuvres, et ils créeraient des segments de longueur nulle où la
    cinématique n'a aucune direction à suivre.
    """
    if max_spacing_m <= 0:
        raise ValueError("max_spacing_m doit être strictement positif")
    if len(polyline) < 2:
        return list(polyline)

    dense: list[tuple[float, float]] = [polyline[0]]
    for a, b in zip(polyline, polyline[1:]):
        if a == b:
            continue
        distance = haversine_m(a, b)
        subdivisions = max(1, math.ceil(distance / max_spacing_m))
        for step in range(1, subdivisions + 1):
            fraction = step / subdivisions
            dense.append((a[0] + (b[0] - a[0]) * fraction, a[1] + (b[1] - a[1]) * fraction))
    return dense
