#!/usr/bin/env python3
"""Génère l'icône de l'application (`frontend/src-tauri/icons/`).

    uv run python tools/make_icon.py

Dessinée par code plutôt qu'exportée d'un outil graphique : elle se régénère à
l'identique, se versionne en quelques lignes lisibles, et se retouche sans logiciel tiers.
Motif : une épingle de localisation émettant des ondes — le produit en une image.

Conventions macOS respectées : carré à coins arrondis (rayon ≈ 22,5 % du côté depuis
Big Sur), marge intérieure, et un léger dégradé plutôt qu'un aplat.
"""

from __future__ import annotations

import math
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw

ICONS_DIR = Path(__file__).resolve().parents[1] / "frontend" / "src-tauri" / "icons"
MASTER = 1024
SUPERSAMPLE = 4
"""Dessin à 4x puis réduction : les diagonales et courbes de l'épingle seraient crénelées
sans ça, `ImageDraw` ne faisant pas d'anticrénelage."""

TOP = (74, 158, 255)
BOTTOM = (27, 82, 173)
PIN = (255, 255, 255)
DOT = (30, 64, 124)


def rounded_gradient(size: int) -> Image.Image:
    """Fond : carré arrondi façon macOS, dégradé vertical."""
    gradient = Image.new("RGB", (1, size))
    for y in range(size):
        t = y / max(size - 1, 1)
        gradient.putpixel(
            (0, y), tuple(round(TOP[i] + (BOTTOM[i] - TOP[i]) * t) for i in range(3))
        )
    gradient = gradient.resize((size, size))

    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [(0, 0), (size - 1, size - 1)], radius=int(size * 0.225), fill=255
    )
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(gradient, (0, 0), mask)
    return out


def draw_pin(draw: ImageDraw.ImageDraw, cx: float, cy: float, r: float) -> None:
    """Épingle : disque supérieur prolongé par une pointe tangente, en un seul polygone.

    La pointe est construite sur les *vraies* tangentes au cercle, et non par un triangle
    posé dessous : c'est ce qui donne la jonction lisse caractéristique d'une épingle de
    carte, sans épaulement à la rencontre des deux formes.

    Géométrie : depuis une pointe située à la distance `d` du centre, les points de
    tangence font un angle `α = arccos(r / d)` avec la direction centre → pointe. Le
    contour va donc de la pointe au premier point de tangence, longe le cercle *par le
    haut* jusqu'au second, et revient à la pointe.
    """
    tip_y = cy + r * 2.9
    d = tip_y - cy
    alpha = math.acos(max(-1.0, min(1.0, r / d)))

    # Angle mesuré depuis la verticale descendante : φ=0 vers le bas, φ=π vers le haut.
    def on_circle(phi: float) -> tuple[float, float]:
        return (cx + r * math.sin(phi), cy + r * math.cos(phi))

    points = [(cx, tip_y)]
    steps = 240
    for i in range(steps + 1):
        phi = alpha + (2 * math.pi - 2 * alpha) * i / steps
        points.append(on_circle(phi))
    draw.polygon(points, fill=PIN)
    draw.ellipse([cx - r * 0.4, cy - r * 0.4, cx + r * 0.4, cy + r * 0.4], fill=DOT)


def draw_waves(draw: ImageDraw.ImageDraw, cx: float, cy: float, r: float) -> None:
    """Deux arcs de part et d'autre : le signal émis. Évoque la simulation, pas juste un lieu."""
    for index, scale in enumerate((1.9, 2.7)):
        radius = r * scale
        width = int(r * 0.17)
        box = [cx - radius, cy - radius, cx + radius, cy + radius]
        opacity = 235 - index * 70
        for start, end in ((178, 232), (308, 362)):
            draw.arc(box, start=start, end=end, fill=(255, 255, 255, opacity), width=width)


def build_master() -> Image.Image:
    size = MASTER * SUPERSAMPLE
    image = rounded_gradient(size)
    draw = ImageDraw.Draw(image, "RGBA")

    cx = size / 2
    cy = size * 0.44
    r = size * 0.115
    draw_waves(draw, cx, cy, r)
    draw_pin(draw, cx, cy, r)
    return image.resize((MASTER, MASTER), Image.LANCZOS)


def main() -> int:
    ICONS_DIR.mkdir(parents=True, exist_ok=True)
    master = build_master()

    # PNG attendus par Tauri (Windows/Linux) et par le manifeste.
    for size, name in [
        (32, "32x32.png"),
        (128, "128x128.png"),
        (256, "128x128@2x.png"),
        (512, "icon.png"),
    ]:
        master.resize((size, size), Image.LANCZOS).save(ICONS_DIR / name)

    # .icns pour macOS : `iconutil` exige un dossier .iconset aux noms normalisés.
    iconset = ICONS_DIR / "icon.iconset"
    iconset.mkdir(exist_ok=True)
    for size in (16, 32, 64, 128, 256, 512, 1024):
        master.resize((size, size), Image.LANCZOS).save(iconset / f"icon_{size}x{size}.png")
        if size <= 512:
            master.resize((size * 2, size * 2), Image.LANCZOS).save(
                iconset / f"icon_{size}x{size}@2x.png"
            )
    subprocess.run(
        ["iconutil", "-c", "icns", str(iconset), "-o", str(ICONS_DIR / "icon.icns")], check=True
    )

    # Windows : .ico multi-résolutions.
    master.resize((256, 256), Image.LANCZOS).save(
        ICONS_DIR / "icon.ico", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    )

    print(f"Icônes générées dans {ICONS_DIR}")
    for path in sorted(ICONS_DIR.iterdir()):
        if path.is_file():
            print(f"  {path.name:20s} {path.stat().st_size // 1024:>5} Kio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
