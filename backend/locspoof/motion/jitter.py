"""Bruit capteur GNSS réaliste (§2.2).

Le point que les implémentations naïves ratent : **un vrai GPS dérive de façon corrélée
dans le temps**, il ne tire pas une erreur indépendante à chaque seconde. Une erreur de
+4 m au nord a de fortes chances d'être encore d'environ +3,5 m une seconde plus tard —
c'est ce qui distingue une trace réelle d'un nuage de points qui tremble.

D'où un processus d'**Ornstein–Uhlenbeck** (marche aléatoire à rappel vers zéro) plutôt
qu'un bruit blanc :

    dx = -(x/τ)·dt + σ·√(2/τ)·dW

- `τ` (temps de corrélation) fixe la *mémoire* de l'erreur : à τ=30 s, l'erreur met une
  trentaine de secondes à « oublier » sa valeur précédente ;
- `σ` fixe l'écart-type stationnaire, c'est-à-dire l'amplitude typique de l'erreur.

La forme discrète exacte (et non une approximation d'Euler) est utilisée ci-dessous, ce
qui garantit que la variance stationnaire vaut exactement σ² quel que soit le pas de temps.

Pur : aucune I/O, aucun import de `locspoof.protocol`.
"""

from __future__ import annotations

import math
import random
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from locspoof.motion.route import Sample

METERS_PER_DEGREE_LAT = 111_320.0
"""Approximation sphérique suffisante ici : le bruit se compte en mètres, pas en km."""


@dataclass(frozen=True)
class JitterPreset:
    """Un régime de bruit GNSS (§2.2).

    :param sigma_m: écart-type stationnaire de l'erreur horizontale, en mètres.
    :param tau_s: temps de corrélation — durée sur laquelle l'erreur « se souvient » d'elle-même.
    :param hard_bound_m: borne dure. Un vrai récepteur ne part jamais à 200 m en ville ;
        sans borne, une longue trajectoire finit statistiquement par produire une valeur
        aberrante qui trahirait la simulation autant qu'un point parfaitement fixe.
    :param cadence_jitter_s: gigue sur l'horodatage (§2.2 : « un tick parfaitement
        périodique est une signature »). 0 = cadence parfaite.
    """

    sigma_m: float
    tau_s: float
    hard_bound_m: float
    cadence_jitter_s: float = 0.0
    multipath_rate_per_s: float = 0.0
    """Probabilité par seconde de déclencher un épisode de multipath (voir `OrnsteinUhlenbeck`)."""
    multipath_sigma_m: float = 0.0
    """Amplitude typique du biais ajouté pendant un épisode."""
    multipath_mean_duration_s: float = 8.0
    """Durée moyenne d'un épisode — un reflet persiste quelques secondes, pas un instant."""

    def __post_init__(self) -> None:
        if self.sigma_m < 0 or self.tau_s <= 0 or self.hard_bound_m <= 0:
            raise ValueError("sigma_m ≥ 0, tau_s > 0 et hard_bound_m > 0 sont requis")
        if self.multipath_rate_per_s < 0 or self.multipath_sigma_m < 0:
            raise ValueError("les paramètres de multipath doivent être positifs ou nuls")


PRESETS: dict[str, JitterPreset] = {
    # σ=0 : aucun bruit. Les autres champs n'ont alors aucun effet, mais restent valides
    # pour que `off` reste un `JitterPreset` comme les autres (pas de cas particulier à
    # traiter chez l'appelant).
    "off": JitterPreset(sigma_m=0.0, tau_s=1.0, hard_bound_m=1.0, cadence_jitter_s=0.0),
    # Valeurs σ/τ du §2.2. Les bornes dures sont fixées à 3σ : au-delà, un récepteur réel
    # aurait basculé sur une autre solution de navigation plutôt que de continuer à dériver.
    # Les paramètres de multipath sont calibrés sur le corpus de traces réelles
    # (data/reference_traces/, cf. calibration.py) : un bruit purement gaussien est
    # nettement moins « à queues lourdes » que la réalité mesurée, ce qui est une
    # signature exploitable. Plus l'environnement est encaissé, plus les épisodes sont
    # fréquents et amples — c'est la définition même du multipath.
    # Taux et amplitudes ajustés pour reproduire l'aplatissement mesuré sur le corpus
    # (médiane de 3,73 par segment). Le réglage retenu privilégie des épisodes **rares et
    # amples** plutôt que fréquents et faibles : à queues lourdes équivalentes, les
    # premiers gonflent beaucoup moins la variance, donc σ reste proche de la consigne.
    "urban": JitterPreset(
        sigma_m=4.0, tau_s=30.0, hard_bound_m=12.0, cadence_jitter_s=0.08,
        multipath_rate_per_s=0.003, multipath_sigma_m=8.0,
    ),
    "canyon": JitterPreset(
        sigma_m=12.0, tau_s=45.0, hard_bound_m=36.0, cadence_jitter_s=0.15,
        multipath_rate_per_s=0.004, multipath_sigma_m=24.0,
    ),
    "open_sky": JitterPreset(
        sigma_m=2.0, tau_s=60.0, hard_bound_m=6.0, cadence_jitter_s=0.05,
        multipath_rate_per_s=0.004, multipath_sigma_m=4.0,
    ),
}


class OrnsteinUhlenbeck:
    """Une composante scalaire du bruit corrélé. Deux instances = nord + est.

    Exposée publiquement parce que la calibration (P4) a besoin de générer de longues
    séries de bruit seul, sans passer par une trajectoire complète.
    """

    def __init__(
        self,
        sigma_m: float,
        tau_s: float,
        rng: random.Random,
        initial: float | None = None,
        multipath_rate_per_s: float = 0.0,
        multipath_sigma_m: float = 0.0,
        multipath_mean_duration_s: float = 8.0,
    ) -> None:
        self.sigma_m = sigma_m
        self.tau_s = tau_s
        self._rng = rng
        # Démarrer à un tirage de la loi stationnaire, et non à 0 : une trace qui commence
        # systématiquement avec une erreur nulle est elle-même une signature.
        self.value = self._rng.gauss(0.0, sigma_m) if initial is None else initial

        self.multipath_rate_per_s = multipath_rate_per_s
        self.multipath_sigma_m = multipath_sigma_m
        self.multipath_mean_duration_s = multipath_mean_duration_s
        self._episode_bias = 0.0
        self._episode_remaining_s = 0.0

    def step(self, dt_s: float) -> float:
        """Avance le processus de `dt_s` et retourne la nouvelle valeur.

        Deux composantes superposées :

        1. **Le fond gaussien corrélé** (OU), sous sa forme discrète exacte : la variance
           stationnaire vaut exactement σ² quel que soit `dt_s`, contrairement à un schéma
           d'Euler qui la biaise dès que `dt_s` n'est plus petit devant `τ`.
        2. **Les épisodes de multipath** : un signal réfléchi par un bâtiment décale la
           solution de navigation pendant *plusieurs secondes*, puis disparaît. Mesuré sur
           le corpus réel, c'est ce qui donne au bruit GNSS ses queues lourdes
           (aplatissement médian de 3,7 par segment contre 3,0 pour une gaussienne, et
           45 % des segments nettement au-delà). Un OU seul produit une loi gaussienne,
           donc statistiquement distinguable d'un vrai récepteur.

        Modéliser ça comme un épisode *soutenu* et non comme une valeur aberrante isolée
        est le point important : un vrai multipath ne dure jamais un seul échantillon.
        """
        decay = math.exp(-dt_s / self.tau_s)
        stationary_kick = self.sigma_m * math.sqrt(max(0.0, 1.0 - decay * decay))
        self.value = self.value * decay + stationary_kick * self._rng.gauss(0.0, 1.0)

        if self._episode_remaining_s > 0:
            self._episode_remaining_s -= dt_s
            if self._episode_remaining_s <= 0:
                self._episode_bias = 0.0
        elif self.multipath_sigma_m > 0 and self._rng.random() < self.multipath_rate_per_s * dt_s:
            self._episode_bias = self._rng.gauss(0.0, self.multipath_sigma_m)
            self._episode_remaining_s = self._rng.expovariate(1.0 / self.multipath_mean_duration_s)

        return self.value + self._episode_bias


def apply_jitter(
    samples: Iterable[Sample],
    preset: JitterPreset,
    *,
    rng: random.Random | None = None,
) -> Iterator[Sample]:
    """Bruite un flux de positions déjà cinématiquement plausible.

    S'applique **après** `generate_route` : on bruite une trajectoire réaliste, on ne
    fabrique pas du réalisme avec du bruit. Le bruit décale la position rapportée, il ne
    change pas la trajectoire sous-jacente.

    `rng` injecté pour que les tests statistiques (P4) soient reproductibles à graine fixée.
    """
    rng = rng or random.Random()
    multipath = {
        "multipath_rate_per_s": preset.multipath_rate_per_s,
        "multipath_sigma_m": preset.multipath_sigma_m,
        "multipath_mean_duration_s": preset.multipath_mean_duration_s,
    }
    north = OrnsteinUhlenbeck(preset.sigma_m, preset.tau_s, rng, **multipath)
    east = OrnsteinUhlenbeck(preset.sigma_m, preset.tau_s, rng, **multipath)

    previous_t: float | None = None
    for sample in samples:
        dt = 1.0 if previous_t is None else max(1e-6, sample.t - previous_t)
        previous_t = sample.t

        if preset.sigma_m == 0.0:
            yield sample
            continue

        dn = _clamp(north.step(dt), preset.hard_bound_m)
        de = _clamp(east.step(dt), preset.hard_bound_m)

        # Le méridien se resserre avec la latitude : un mètre vers l'est ne vaut pas le
        # même nombre de degrés à Paris et à l'équateur.
        lat = sample.lat + dn / METERS_PER_DEGREE_LAT
        cos_lat = max(1e-6, math.cos(math.radians(sample.lat)))
        lon = sample.lon + de / (METERS_PER_DEGREE_LAT * cos_lat)

        t = sample.t
        if preset.cadence_jitter_s > 0:
            t += rng.uniform(-preset.cadence_jitter_s, preset.cadence_jitter_s)

        yield Sample(lat=lat, lon=lon, t=t)


def _clamp(value: float, bound: float) -> float:
    return max(-bound, min(bound, value))
