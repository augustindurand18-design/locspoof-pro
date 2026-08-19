"""Calibration du bruit contre des traces réelles (P4, §2.2).

Deux familles de tests :

- **synthétiques** : vérifient que les estimateurs retrouvent des paramètres connus, sur
  des données fabriquées. Déterministes, sans réseau, toujours exécutés.
- **corpus** (marqués `corpus`) : mesurent le modèle contre les vraies traces de
  `data/reference_traces/`. Ignorés si le corpus est absent — il n'est pas versionné
  (~12 Mo, ODbL), il se régénère avec `uv run python tools/fetch_osm_traces.py`.
"""

from __future__ import annotations

import math
import random
import statistics
from pathlib import Path

import pytest

from locspoof.motion.calibration import (
    Calibration,
    TracePoint,
    calibrate,
    estimate_sigma_m,
    estimate_tau_s,
    ks_two_sample,
    net_drift_m,
    parse_gpx_segments,
    residuals_m,
    stationary_segments,
)
from locspoof.motion.jitter import PRESETS, OrnsteinUhlenbeck

CORPUS = Path(__file__).resolve().parents[2] / "data" / "reference_traces"
METERS_PER_DEGREE_LAT = 111_320.0

MAX_ACCEPTABLE_KS_D = 0.15
"""Seuil P4 reformulé — voir `test_model_matches_real_noise_within_effect_size`."""


# -- estimateurs, sur données synthétiques ---------------------------------------------


def _static_trace(n: int, sigma: float, tau: float, seed: int = 3, dt_s: float = 5.0) -> list[TracePoint]:
    """Trace d'un appareil immobile bruité par un OU de paramètres connus.

    `dt_s` vaut 5 s par défaut, la cadence typique des traces réelles, et non 1 s. Ce
    n'est pas un détail : la détection d'immobilité compare un déplacement à un seuil de
    vitesse, or le bruit lui-même produit des « vitesses » apparentes de l'ordre de
    σ·√(2·dt/τ)/dt — d'autant plus grandes que l'échantillonnage est *rapide*. À 1 Hz avec
    σ=2 m, le bruit seul dépasse le seuil de 0,5 m/s et hache les segments immobiles en
    morceaux trop courts pour être exploitables. Le corpus réel échantillonne plus
    lentement, ce qui rend la détection stable.
    """
    ou = OrnsteinUhlenbeck(sigma, tau, random.Random(seed))
    return [
        TracePoint(lat=48.0 + ou.step(dt_s) / METERS_PER_DEGREE_LAT, lon=2.0, t=i * dt_s)
        for i in range(n)
    ]


def test_sigma_estimator_recovers_a_known_value() -> None:
    points = _static_trace(20_000, sigma=4.0, tau=30.0)
    north, _ = residuals_m(points)
    assert estimate_sigma_m(north) == pytest.approx(4.0, rel=0.2)


def test_tau_estimator_recovers_a_known_value() -> None:
    points = _static_trace(20_000, sigma=4.0, tau=30.0)
    north, _ = residuals_m(points)
    tau = estimate_tau_s(north, [p.t for p in points])
    assert tau is not None
    assert tau == pytest.approx(30.0, rel=0.3)


def test_tau_is_none_rather_than_invented_when_unmeasurable() -> None:
    """Retourner un chiffre inventé serait pire que de dire « je ne sais pas »."""
    assert estimate_tau_s([1.0] * 50, [float(i) for i in range(50)]) is None  # variance nulle
    assert estimate_tau_s([1.0, 2.0], [0.0, 1.0]) is None  # trop peu de points


def test_drift_test_separates_creeping_motion_from_noise() -> None:
    """LE filtre qui compte : un seuil de vitesse instantanée ne suffit pas.

    Un mobile qui rampe sous le seuil pendant des heures parcourt des kilomètres sans
    jamais le déclencher — mesuré sur le corpus, cette erreur produisait des σ de 60 à
    95 m, absurdes pour un récepteur GNSS.
    """
    still = _static_trace(200, sigma=2.0, tau=30.0)
    creeping = [
        TracePoint(lat=p.lat + (p.t * 0.3) / METERS_PER_DEGREE_LAT, lon=p.lon, t=p.t)
        for p in still
    ]  # 0,3 m/s : sous le seuil de 0,5 m/s, mais 300 m parcourus

    assert net_drift_m(still) < 5.0
    assert net_drift_m(creeping) > 50.0
    assert stationary_segments(creeping) == []
    assert stationary_segments(still)


def test_deduplicated_traces_are_rejected_not_averaged_in() -> None:
    """Un enregistreur qui déduplique les positions tirerait σ vers zéro."""
    frozen = [TracePoint(lat=48.0, lon=2.0, t=float(i)) for i in range(600)]
    result = calibrate([frozen])

    assert result.rejected_deduplicated == 1
    assert result.segments == 0


def test_calibrate_reports_what_it_measured() -> None:
    result = calibrate([_static_trace(2000, sigma=3.0, tau=25.0)])
    assert isinstance(result, Calibration)
    assert result.sigma_m == pytest.approx(3.0, rel=0.3)
    assert "σ=" in str(result)


# -- parsing GPX -----------------------------------------------------------------------


def test_parse_gpx_ignores_points_without_a_timestamp() -> None:
    """Sans horodatage, τ est inestimable : ces points n'ont aucune valeur de calibration."""
    gpx = """<?xml version="1.0"?>
    <gpx xmlns="http://www.topografix.com/GPX/1/0"><trk><trkseg>
      <trkpt lat="48.0" lon="2.0"><time>2026-01-01T00:00:00Z</time></trkpt>
      <trkpt lat="48.1" lon="2.1"/>
      <trkpt lat="48.2" lon="2.2"><time>2026-01-01T00:00:02Z</time></trkpt>
    </trkseg></trk></gpx>"""
    segments = parse_gpx_segments(gpx)
    assert len(segments) == 1
    assert len(segments[0]) == 2


def test_parse_gpx_rejects_malformed_xml() -> None:
    with pytest.raises(ValueError):
        parse_gpx_segments("<gpx><trk>")


# -- test de Kolmogorov–Smirnov --------------------------------------------------------


def test_ks_accepts_two_samples_from_the_same_law() -> None:
    rng = random.Random(1)
    a = [rng.gauss(0, 1) for _ in range(400)]
    b = [rng.gauss(0, 1) for _ in range(400)]
    _, p = ks_two_sample(a, b)
    assert p > 0.05


def test_ks_detects_a_shifted_distribution() -> None:
    rng = random.Random(1)
    a = [rng.gauss(0, 1) for _ in range(400)]
    b = [rng.gauss(2, 1) for _ in range(400)]
    d, p = ks_two_sample(a, b)
    assert d > 0.5
    assert p < 0.01


def test_ks_rejects_empty_samples() -> None:
    with pytest.raises(ValueError):
        ks_two_sample([], [1.0])


# -- P4, contre le corpus réel ---------------------------------------------------------


def _corpus_residuals() -> tuple[list[float], list[int]]:
    if not CORPUS.exists() or not any(CORPUS.glob("*.gpx")):
        pytest.skip("corpus absent — `uv run python tools/fetch_osm_traces.py`")

    segments = []
    for path in sorted(CORPUS.glob("*.gpx")):
        for segment in parse_gpx_segments(path.read_text(encoding="utf-8")):
            segments.extend(stationary_segments(segment))

    residuals: list[float] = []
    lengths: list[int] = []
    for segment in segments:
        north, east = residuals_m(segment)
        values = north + east
        sigma = estimate_sigma_m(values)
        if sigma >= 0.3 and len(values) >= 60:
            residuals.extend(x / sigma for x in values)
            lengths.append(len(segment))
    if not residuals:
        pytest.skip("aucun segment immobile exploitable dans le corpus")
    return residuals, lengths


def _model_residuals(lengths: list[int], seed: int = 11) -> list[float]:
    """Reproduit la *structure de mélange* du corpus : des segments de longueurs
    comparables, chacun standardisé par son propre σ. Comparer un mélange à un
    non-mélange ferait échouer le test pour une raison qui n'est pas la bonne."""
    rng = random.Random(seed)
    preset = PRESETS["urban"]
    out: list[float] = []
    for length in lengths:
        ou = OrnsteinUhlenbeck(
            preset.sigma_m,
            preset.tau_s,
            rng,
            multipath_rate_per_s=preset.multipath_rate_per_s,
            multipath_sigma_m=preset.multipath_sigma_m,
            multipath_mean_duration_s=preset.multipath_mean_duration_s,
        )
        values = [ou.step(1.0) for _ in range(2 * length)]
        sigma = statistics.pstdev(values)
        if sigma > 0:
            out.extend(x / sigma for x in values)
    return out


@pytest.mark.corpus
def test_measured_sigma_and_tau_are_physically_plausible() -> None:
    """Garde-fou méthodologique : une erreur de détection d'immobilité se voit ici.

    L'erreur d'un récepteur GNSS se compte en mètres. Un σ de plusieurs dizaines de mètres
    ne signalerait pas un récepteur médiocre mais un bug de filtrage — c'est exactement ce
    qu'avait produit l'absence de test de dérive.
    """
    segments = []
    for path in sorted(CORPUS.glob("*.gpx")) if CORPUS.exists() else []:
        for segment in parse_gpx_segments(path.read_text(encoding="utf-8")):
            segments.extend(stationary_segments(segment))
    if not segments:
        pytest.skip("corpus absent — `uv run python tools/fetch_osm_traces.py`")

    result = calibrate(segments)
    assert 0.3 <= result.sigma_m <= 15.0, f"σ implausible : {result}"
    assert result.tau_s is None or 2.0 <= result.tau_s <= 120.0, f"τ implausible : {result}"


@pytest.mark.corpus
def test_model_matches_real_noise_within_effect_size() -> None:
    """P4, **reformulé en taille d'effet** — voir docs/PHASE1_DESIGN.md.

    Le cahier des charges demande « KS, p > 0.05 ». Ce critère est inatteignable pour tout
    modèle paramétrique dès que le corpus est grand : mesuré ici, D reste stable autour de
    0,09 pendant que p passe de 0,05 (n=100) à 1e-33 (n=10 000). La p-valeur mesure alors
    la taille du corpus, pas la qualité du modèle — et « réussir » en réduisant
    l'échantillon jusqu'à ce que p dépasse 0,05 serait du p-hacking.

    On teste donc la **statistique D** (écart maximal entre fonctions de répartition), qui
    est une taille d'effet interprétable et stable.
    """
    corpus, lengths = _corpus_residuals()
    model = _model_residuals(lengths)

    d, _ = ks_two_sample(corpus, model)
    assert d <= MAX_ACCEPTABLE_KS_D, (
        f"écart de distribution D={d:.3f} au-delà du seuil {MAX_ACCEPTABLE_KS_D} — "
        "le bruit simulé s'écarte trop du bruit réel mesuré"
    )


@pytest.mark.corpus
def test_model_reproduces_the_heavy_tails_of_real_noise() -> None:
    """Le fond gaussien seul donne un aplatissement de 3,0 ; le réel est plus lourd.

    C'est ce que les épisodes de multipath corrigent. Sans eux, le bruit simulé serait
    statistiquement distinguable d'un vrai récepteur — précisément le genre de signature
    que le §2.2 cherche à éliminer.
    """
    corpus, lengths = _corpus_residuals()
    model = _model_residuals(lengths)

    def kurtosis(values: list[float]) -> float:
        mean = statistics.fmean(values)
        sigma = statistics.pstdev(values)
        return statistics.fmean([((x - mean) / sigma) ** 4 for x in values])

    assert kurtosis(corpus) > 3.5, "corpus étonnamment gaussien — filtrage côté appareil ?"

    # Comparaison avec/sans multipath plutôt qu'un seuil absolu : c'est le *mécanisme*
    # qu'on veut tester, et un seuil absolu se contenterait d'encoder le réglage du jour.
    rng = random.Random(11)
    gaussian_only = []
    for length in lengths:
        ou = OrnsteinUhlenbeck(PRESETS["urban"].sigma_m, PRESETS["urban"].tau_s, rng)
        values = [ou.step(1.0) for _ in range(2 * length)]
        sigma = statistics.pstdev(values)
        if sigma > 0:
            gaussian_only.extend(x / sigma for x in values)

    assert kurtosis(model) > kurtosis(gaussian_only) + 0.2, (
        f"les épisodes de multipath n'alourdissent pas les queues : "
        f"{kurtosis(model):.2f} contre {kurtosis(gaussian_only):.2f} sans eux"
    )
    assert not math.isnan(kurtosis(model))

    # L'écart résiduel est assumé et documenté (docs/PHASE1_DESIGN.md) : le corpus reste
    # plus « à queues lourdes » que le modèle. Le combler davantage reviendrait à ajuster
    # le modèle sur un corpus lui-même contaminé par le lissage embarqué des appareils.
