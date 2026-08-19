"""Calibration du bruit capteur contre des traces GNSS réelles (P4, §2.2).

**Le problème central** : pour mesurer une *erreur* GPS, il faut la séparer du mouvement
réel. Sur une trace en mouvement, ça demande une vérité terrain qu'on n'a pas.

**La solution retenue** : ne mesurer que sur les segments où l'appareil est **immobile**.
Toute variation observée y est alors, par construction, de l'erreur pure — aucune vérité
terrain nécessaire. Les traces réelles en regorgent (feux rouges, stationnement, pauses) :
sur un échantillon de 16 traces publiques OpenStreetMap, 99 segments immobiles totalisant
près de 7 heures. C'est ce qui permet de calibrer sans campagne de collecte dédiée.

Limites à garder en tête pour l'interprétation :

- les arrêts urbains sont surreprésentés (feux rouges), donc le corpus penche vers un
  environnement type `urban` plutôt que `open_sky` ;
- certains enregistreurs dédupliquent les positions identiques à l'arrêt, ce qui *supprime*
  le bruit — ces traces sont détectées et écartées, sans quoi elles tireraient σ vers zéro ;
- τ ne peut être estimé que jusqu'à des décalages inférieurs à la durée des arrêts.

Module pur : aucune I/O réseau, aucun import de `locspoof.protocol`.
"""

from __future__ import annotations

import math
import statistics
import xml.etree.ElementTree as ET
from dataclasses import dataclass

METERS_PER_DEGREE_LAT = 111_320.0

STATIONARY_MAX_SPEED_MPS = 0.5
"""En dessous, on considère l'appareil immobile : c'est du bruit, pas de la marche."""

STATIONARY_MIN_DURATION_S = 60.0
"""Un arrêt plus court ne permet d'estimer τ que sur des décalages trop faibles."""

MAX_NET_DRIFT_M = 5.0
"""Seuil du test de dérive — le filtre qui compte, et le piège de cette méthode.

Un critère de vitesse instantanée ne suffit **pas** à établir l'immobilité : un mobile qui
rampe sous le seuil (embouteillage, marche très lente, bateau à la dérive) parcourt des
kilomètres sans jamais le déclencher, et son déplacement réel est alors compté comme du
bruit. Mesuré sur le corpus OSM, cette erreur produisait des σ de 60 à 95 m — absurdes pour
un récepteur GNSS, dont l'erreur se compte en mètres.

Le bruit étant de moyenne nulle, les barycentres des deux moitiés d'un segment réellement
immobile doivent coïncider à peu de chose près. Un écart systématique entre les deux trahit
un déplacement lent. Ce test est indépendant de l'amplitude du bruit, donc il n'écarte pas
les segments légitimement bruités."""

DEDUPLICATED_TRACE_SIGMA_M = 0.3
"""En dessous de cet écart-type, l'enregistreur a manifestement dédupliqué ou lissé les
positions : le « bruit » mesuré serait un artefact de l'application, pas du récepteur."""


@dataclass(frozen=True)
class TracePoint:
    lat: float
    lon: float
    t: float
    """Secondes depuis l'époque — un flottant suffit, on ne fait que des différences."""


def parse_gpx_segments(text: str) -> list[list[TracePoint]]:
    """Extrait les segments horodatés d'un GPX.

    Les points sans horodatage sont ignorés : sans eux, τ (temps de corrélation) est
    inestimable, et une trace muette sur ce point n'a aucune valeur de calibration.
    Le namespace variant selon le producteur, on filtre sur le nom local des balises.
    """
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ValueError(f"GPX illisible : {exc}") from exc

    segments: list[list[TracePoint]] = []
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] != "trkseg":
            continue
        points: list[TracePoint] = []
        for child in element:
            if child.tag.rsplit("}", 1)[-1] != "trkpt":
                continue
            timestamp = _child_text(child, "time")
            if timestamp is None or "lat" not in child.attrib or "lon" not in child.attrib:
                continue
            try:
                points.append(
                    TracePoint(
                        lat=float(child.attrib["lat"]),
                        lon=float(child.attrib["lon"]),
                        t=_parse_iso8601(timestamp),
                    )
                )
            except ValueError:
                continue
        if len(points) >= 2:
            segments.append(points)
    return segments


def _child_text(element: ET.Element, local_name: str) -> str | None:
    for child in element:
        if child.tag.rsplit("}", 1)[-1] == local_name and child.text:
            return child.text.strip()
    return None


def _parse_iso8601(value: str) -> float:
    from datetime import datetime

    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def haversine_m(a: TracePoint, b: TracePoint) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a.lat, a.lon, b.lat, b.lon))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6_371_000.0 * math.asin(min(1.0, math.sqrt(h)))


def net_drift_m(segment: list[TracePoint]) -> float:
    """Écart entre les barycentres des deux moitiés du segment.

    Proche de zéro pour du bruit pur (de moyenne nulle) ; croît avec tout déplacement
    systématique, même trop lent pour déclencher un seuil de vitesse.
    """
    if len(segment) < 4:
        return math.inf
    middle = len(segment) // 2
    first, second = segment[:middle], segment[middle:]

    def centroid(points: list[TracePoint]) -> TracePoint:
        return TracePoint(
            lat=statistics.fmean(p.lat for p in points),
            lon=statistics.fmean(p.lon for p in points),
            t=0.0,
        )

    return haversine_m(centroid(first), centroid(second))


def stationary_segments(
    points: list[TracePoint],
    max_speed_mps: float = STATIONARY_MAX_SPEED_MPS,
    min_duration_s: float = STATIONARY_MIN_DURATION_S,
    max_net_drift_m: float = MAX_NET_DRIFT_M,
) -> list[list[TracePoint]]:
    """Isole les passages où l'appareil ne bougeait pas — les seuls exploitables pour P4.

    Deux filtres complémentaires : un seuil de vitesse instantanée pour découper les
    candidats, puis un test de dérive pour écarter ceux qui rampent (cf. `MAX_NET_DRIFT_M`,
    sans lequel les σ mesurés sont absurdes).
    """
    found: list[list[TracePoint]] = []
    current: list[TracePoint] = []

    def flush() -> None:
        if (
            current
            and current[-1].t - current[0].t >= min_duration_s
            and net_drift_m(current) <= max_net_drift_m
        ):
            found.append(list(current))

    for a, b in zip(points, points[1:]):
        dt = b.t - a.t
        moving = dt <= 0 or haversine_m(a, b) / dt >= max_speed_mps
        if moving:
            flush()
            current = []
        else:
            if not current:
                current.append(a)
            current.append(b)

    flush()
    return found


def residuals_m(segment: list[TracePoint]) -> tuple[list[float], list[float]]:
    """Écarts nord/est (en mètres) à la position moyenne du segment.

    L'appareil étant immobile, la position moyenne est la meilleure estimation disponible
    de sa position vraie, et chaque écart est un échantillon de l'erreur du récepteur.
    """
    mean_lat = statistics.fmean(p.lat for p in segment)
    mean_lon = statistics.fmean(p.lon for p in segment)
    cos_lat = max(1e-6, math.cos(math.radians(mean_lat)))

    north = [(p.lat - mean_lat) * METERS_PER_DEGREE_LAT for p in segment]
    east = [(p.lon - mean_lon) * METERS_PER_DEGREE_LAT * cos_lat for p in segment]
    return north, east


def estimate_sigma_m(residuals: list[float]) -> float:
    """Écart-type de l'erreur — le paramètre σ du modèle d'Ornstein-Uhlenbeck."""
    return statistics.pstdev(residuals) if len(residuals) > 1 else 0.0


def estimate_tau_s(residuals: list[float], timestamps: list[float]) -> float | None:
    """Temps de corrélation τ, estimé par l'autocorrélation à un pas.

    Pour un processus OU, l'autocorrélation au décalage `dt` vaut `exp(-dt/τ)`, d'où
    `τ = -dt / ln(ρ)`. Retourne `None` quand la mesure n'est pas exploitable : trop peu de
    points, variance nulle (trace dédupliquée), ou autocorrélation négative — cas où le
    signal n'est pas un OU, et où forcer une valeur produirait un chiffre inventé.
    """
    if len(residuals) < 10:
        return None

    mean = statistics.fmean(residuals)
    centered = [x - mean for x in residuals]
    variance = sum(x * x for x in centered) / len(centered)
    if variance <= 0:
        return None

    lag1 = sum(a * b for a, b in zip(centered, centered[1:])) / len(centered)
    rho = lag1 / variance
    if not (0 < rho < 1):
        return None

    intervals = [b - a for a, b in zip(timestamps, timestamps[1:]) if b > a]
    if not intervals:
        return None
    dt = statistics.median(intervals)
    return -dt / math.log(rho)


@dataclass(frozen=True)
class Calibration:
    """Résultat d'une calibration sur un corpus."""

    sigma_m: float
    tau_s: float | None
    samples: int
    segments: int
    rejected_deduplicated: int

    def __str__(self) -> str:
        tau = f"{self.tau_s:.0f} s" if self.tau_s is not None else "non estimable"
        return (
            f"σ={self.sigma_m:.2f} m, τ={tau} "
            f"({self.samples} échantillons, {self.segments} segments immobiles, "
            f"{self.rejected_deduplicated} écartés pour déduplication)"
        )


def calibrate(segments: list[list[TracePoint]]) -> Calibration:
    """Estime σ et τ sur l'ensemble des segments immobiles d'un corpus."""
    all_residuals: list[float] = []
    taus: list[float] = []
    used = rejected = 0

    for segment in segments:
        north, east = residuals_m(segment)
        sigma = estimate_sigma_m(north + east)
        if sigma < DEDUPLICATED_TRACE_SIGMA_M:
            rejected += 1
            continue
        used += 1
        all_residuals.extend(north + east)
        timestamps = [p.t for p in segment]
        for axis in (north, east):
            tau = estimate_tau_s(axis, timestamps)
            if tau is not None:
                taus.append(tau)

    return Calibration(
        sigma_m=estimate_sigma_m(all_residuals),
        tau_s=statistics.median(taus) if taus else None,
        samples=len(all_residuals),
        segments=used,
        rejected_deduplicated=rejected,
    )


def ks_two_sample(a: list[float], b: list[float]) -> tuple[float, float]:
    """Test de Kolmogorov–Smirnov à deux échantillons : statistique D et p-valeur.

    Implémenté ici plutôt qu'importé de SciPy : SciPy pèse une centaine de mégaoctets pour
    trente lignes de mathématiques, et le cahier des charges (§4) demande de peser toute
    dépendance nouvelle. La p-valeur utilise l'approximation asymptotique, valide dès
    quelques dizaines d'échantillons de chaque côté — largement le cas ici.
    """
    if not a or not b:
        raise ValueError("les deux échantillons doivent être non vides")

    sa, sb = sorted(a), sorted(b)
    na, nb = len(sa), len(sb)
    i = j = 0
    d = 0.0
    while i < na and j < nb:
        if sa[i] <= sb[j]:
            i += 1
        else:
            j += 1
        d = max(d, abs(i / na - j / nb))

    effective_n = math.sqrt(na * nb / (na + nb))
    return d, _kolmogorov_survival((effective_n + 0.12 + 0.11 / effective_n) * d)


def _kolmogorov_survival(lam: float) -> float:
    """Q_KS(λ) = 2·Σ (-1)^(k-1)·exp(-2k²λ²) — probabilité de dépasser λ par hasard."""
    if lam <= 0:
        return 1.0
    total = 0.0
    for k in range(1, 101):
        term = 2 * (-1) ** (k - 1) * math.exp(-2 * k * k * lam * lam)
        total += term
        if abs(term) < 1e-12:
            break
    return max(0.0, min(1.0, total))
