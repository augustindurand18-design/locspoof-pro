#!/usr/bin/env python3
"""Constitue le corpus de traces GNSS de référence depuis l'archive publique OpenStreetMap.

    uv run python tools/fetch_osm_traces.py

Pourquoi cette source (cf. docs/PHASE1_DESIGN.md) : elle évite une campagne de collecte
terrain dédiée. Les traces sont réelles, horodatées, et couvrent des environnements variés.

**Licence — à traiter avant toute distribution commerciale** : les traces GPS publiques
d'OpenStreetMap sont sous ODbL. Le corpus lui-même ne doit donc pas être redistribué avec
le binaire sans vérification ; les constantes σ/τ qui en sont dérivées relèvent a priori
d'une « œuvre produite » plutôt que d'une base dérivée, mais cette distinction doit être
confirmée par l'audit de licence déjà exigé par R7.

Le corpus n'est pas versionné dans git (volumineux, et regénérable) : ce script est la
source de vérité de sa composition.
"""

from __future__ import annotations

import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

TRACKPOINTS_API = "https://api.openstreetmap.org/api/0.6/trackpoints"
DESTINATION = Path(__file__).resolve().parents[1] / "data" / "reference_traces"

# Zones choisies pour couvrir les trois environnements des presets du §2.2, et non pour
# leur intérêt géographique : centres denses (canyon urbain), tissu urbain courant, et
# zones dégagées (open sky).
AREAS: dict[str, tuple[float, float, float, float]] = {
    "paris_dense": (2.32, 48.85, 2.36, 48.87),
    "manhattan_canyon": (-74.01, 40.70, -73.98, 40.72),
    "london_city": (-0.10, 51.51, -0.07, 51.53),
    "berlin_urban": (13.38, 52.50, 13.42, 52.52),
    "rural_normandie": (-0.40, 49.15, -0.30, 49.25),
    "alpes_open_sky": (6.85, 45.90, 6.95, 45.95),
}

PAGES_PER_AREA = 4
"""L'API pagine par 5 000 points. Quatre pages par zone suffisent largement : ce qui
compte est le nombre de segments *immobiles*, pas le volume brut."""

POLITE_DELAY_S = 1.0
"""L'API OSM est un service bénévole : on l'interroge lentement, sans parallélisme."""


def fetch(bbox: tuple[float, float, float, float], page: int) -> bytes | None:
    url = f"{TRACKPOINTS_API}?bbox={','.join(str(v) for v in bbox)}&page={page}"
    request = urllib.request.Request(url, headers={"User-Agent": "locspoof-calibration/0.0.1"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"  page {page} : échec ({exc})", file=sys.stderr)
        return None


def main() -> int:
    DESTINATION.mkdir(parents=True, exist_ok=True)
    total_bytes = 0

    for name, bbox in AREAS.items():
        for page in range(PAGES_PER_AREA):
            target = DESTINATION / f"{name}_p{page}.gpx"
            if target.exists():
                print(f"{target.name} : déjà présent")
                continue
            payload = fetch(bbox, page)
            time.sleep(POLITE_DELAY_S)
            if payload is None or b"<trkpt" not in payload:
                print(f"{target.name} : aucune trace, zone épuisée")
                break
            target.write_bytes(payload)
            total_bytes += len(payload)
            print(f"{target.name} : {len(payload) // 1024} Kio")

    print(f"\nCorpus dans {DESTINATION} ({total_bytes // 1024} Kio téléchargés)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
