"""Propriétés statistiques du bruit capteur (§2.2).

Ces tests vérifient ce qui *distingue* un bruit GNSS crédible d'un bruit naïf : la
corrélation temporelle. Un bruit blanc passerait les tests d'amplitude sans problème et
échouerait au test d'autocorrélation — c'est précisément le piège que le cahier des charges
signale.

P4 (test de Kolmogorov–Smirnov contre un corpus de traces réelles) n'est pas ici : il
demande `data/reference_traces/`, qui n'existe pas encore. Ces tests couvrent les
propriétés vérifiables sans corpus.
"""

from __future__ import annotations

import math
import random
import statistics

import pytest

from locspoof.motion.jitter import (
    METERS_PER_DEGREE_LAT,
    PRESETS,
    JitterPreset,
    OrnsteinUhlenbeck,
    apply_jitter,
)
from locspoof.motion.route import Sample

SEED = 20260818
NAMED_PRESETS = ["urban", "canyon", "open_sky"]


def _static_track(n: int, lat: float = 48.8584, lon: float = 2.2945) -> list[Sample]:
    """Position fixe : isole le bruit de tout mouvement réel."""
    return [Sample(lat=lat, lon=lon, t=float(i)) for i in range(n)]


def _offsets_m(original: list[Sample], noisy: list[Sample]) -> list[float]:
    return [(b.lat - a.lat) * METERS_PER_DEGREE_LAT for a, b in zip(original, noisy)]


def test_spec_presets_match_the_documented_values() -> None:
    """§2.2 : urban σ=4/τ=30, canyon σ=12/τ=45, open_sky σ=2/τ=60."""
    assert (PRESETS["urban"].sigma_m, PRESETS["urban"].tau_s) == (4.0, 30.0)
    assert (PRESETS["canyon"].sigma_m, PRESETS["canyon"].tau_s) == (12.0, 45.0)
    assert (PRESETS["open_sky"].sigma_m, PRESETS["open_sky"].tau_s) == (2.0, 60.0)


def test_off_preset_is_a_passthrough() -> None:
    track = _static_track(50)
    out = list(apply_jitter(track, PRESETS["off"], rng=random.Random(SEED)))
    assert out == track


def test_jitter_is_deterministic_for_a_given_seed() -> None:
    """Sans ça, un test statistique qui échoue une fois sur cent est indébogable."""
    track = _static_track(200)
    a = list(apply_jitter(track, PRESETS["urban"], rng=random.Random(SEED)))
    b = list(apply_jitter(track, PRESETS["urban"], rng=random.Random(SEED)))
    assert a == b


@pytest.mark.parametrize("name", NAMED_PRESETS)
def test_stationary_spread_matches_sigma(name: str) -> None:
    """L'écart-type observé doit valoir σ — la forme discrète exacte du processus OU le
    garantit quel que soit le pas de temps, contrairement à un schéma d'Euler."""
    preset = PRESETS[name]
    track = _static_track(20_000)
    noisy = list(apply_jitter(track, preset, rng=random.Random(SEED)))

    observed = statistics.pstdev(_offsets_m(track, noisy))
    assert observed == pytest.approx(preset.sigma_m, rel=0.15)


@pytest.mark.parametrize("name", NAMED_PRESETS)
def test_noise_is_time_correlated_not_white(name: str) -> None:
    """LE test qui distingue ce module d'une implémentation naïve.

    Sur un processus OU, l'autocorrélation à un pas vaut exp(-dt/τ) — proche de 1 pour nos
    valeurs de τ. Un bruit blanc donnerait ~0.
    """
    preset = PRESETS[name]
    track = _static_track(20_000)
    offsets = _offsets_m(track, list(apply_jitter(track, preset, rng=random.Random(SEED))))

    mean = statistics.fmean(offsets)
    centered = [x - mean for x in offsets]
    variance = sum(x * x for x in centered) / len(centered)
    lag1 = sum(a * b for a, b in zip(centered, centered[1:])) / len(centered)
    autocorrelation = lag1 / variance

    expected = math.exp(-1.0 / preset.tau_s)
    assert autocorrelation == pytest.approx(expected, abs=0.08)
    assert autocorrelation > 0.9, "bruit quasi indépendant d'un pas à l'autre : signature d'un bruit blanc"


@pytest.mark.parametrize("name", NAMED_PRESETS)
def test_hard_bound_is_never_exceeded(name: str) -> None:
    """Une valeur aberrante trahirait la simulation autant qu'une position parfaitement fixe."""
    preset = PRESETS[name]
    track = _static_track(20_000)
    noisy = list(apply_jitter(track, preset, rng=random.Random(SEED)))

    assert max(abs(x) for x in _offsets_m(track, noisy)) <= preset.hard_bound_m + 1e-9


def test_first_sample_is_not_systematically_unbiased() -> None:
    """Le processus démarre sur un tirage stationnaire, pas à zéro : une trace qui commence
    toujours pile sur la position vraie est elle-même une signature."""
    track = _static_track(1)
    firsts = [
        _offsets_m(track, list(apply_jitter(track, PRESETS["urban"], rng=random.Random(seed))))[0]
        for seed in range(400)
    ]
    assert statistics.pstdev(firsts) > PRESETS["urban"].sigma_m * 0.5


def test_sampling_cadence_is_jittered() -> None:
    """§2.2 : un tick parfaitement périodique est une signature."""
    track = _static_track(300)
    noisy = list(apply_jitter(track, PRESETS["urban"], rng=random.Random(SEED)))

    intervals = [b.t - a.t for a, b in zip(noisy, noisy[1:])]
    assert statistics.pstdev(intervals) > 0
    assert all(abs(dt - 1.0) < 0.5 for dt in intervals), "gigue de cadence hors de proportion"


def test_longitude_offset_accounts_for_latitude() -> None:
    """Un mètre vers l'est ne vaut pas le même nombre de degrés à Paris qu'à l'équateur."""
    preset = PRESETS["canyon"]
    equator = list(apply_jitter(_static_track(500, lat=0.0), preset, rng=random.Random(SEED)))
    nordic = list(apply_jitter(_static_track(500, lat=70.0), preset, rng=random.Random(SEED)))

    spread_equator = statistics.pstdev([s.lon for s in equator])
    spread_nordic = statistics.pstdev([s.lon for s in nordic])
    assert spread_nordic > spread_equator * 2  # 1/cos(70°) ≈ 2.9


def test_invalid_preset_is_rejected() -> None:
    with pytest.raises(ValueError):
        JitterPreset(sigma_m=4.0, tau_s=0.0, hard_bound_m=10.0)


def test_ou_process_is_usable_standalone_for_calibration() -> None:
    """P4 aura besoin de longues séries de bruit seul, sans trajectoire."""
    ou = OrnsteinUhlenbeck(sigma_m=4.0, tau_s=30.0, rng=random.Random(SEED), initial=0.0)
    series = [ou.step(1.0) for _ in range(10_000)]
    assert statistics.pstdev(series) == pytest.approx(4.0, rel=0.2)
