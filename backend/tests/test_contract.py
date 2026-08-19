"""Le contrat `LocationBackend` et son isolement.

Ces tests protègent la décision d'architecture centrale du projet (§3.1) : si quelqu'un
élargit l'interface ou fait fuiter `protocol/` dans la logique métier, ça casse ici et pas
six mois plus tard, un jour de rupture de protocole iOS.
"""

from __future__ import annotations

import ast
import pathlib

import pytest

from locspoof.backend import LocationBackend
from locspoof.fakes import FakeBackend, ReplayBackend

PACKAGE = pathlib.Path(__file__).resolve().parents[1] / "locspoof"
CONTRACT = {"connect", "set_location", "clear", "is_alive", "close"}

# Modules qui n'ont le droit de voir un appareil qu'à travers `LocationBackend`.
# `routing/` fait du réseau (Valhalla/Nominatim) mais reste soumis à la même règle : il
# produit une polyligne, il ne parle jamais à un iPhone.
PURE_MODULES = ["motion", "risk", "routing", "session.py", "fakes.py", "backend.py"]


def test_contract_has_exactly_five_methods() -> None:
    """Chaque méthode ajoutée est une méthode de plus à réécrire le jour d'une rupture."""
    declared = {name for name in vars(LocationBackend) if not name.startswith("_")}
    assert declared == CONTRACT


@pytest.mark.parametrize("implementation", [FakeBackend, ReplayBackend])
def test_fakes_satisfy_the_contract(implementation: type) -> None:
    assert isinstance(implementation(), LocationBackend)


def _imports(path: pathlib.Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
    return names


def _pure_sources() -> list[pathlib.Path]:
    sources: list[pathlib.Path] = []
    for entry in PURE_MODULES:
        target = PACKAGE / entry
        sources.extend(sorted(target.rglob("*.py")) if target.is_dir() else [target])
    return sources


@pytest.mark.parametrize("source", _pure_sources(), ids=lambda p: p.name)
def test_business_logic_never_imports_the_fragile_layer(source: pathlib.Path) -> None:
    """La règle d'or : `motion`/`risk`/session ne connaissent ni protocol ni pymobiledevice3."""
    forbidden = {name for name in _imports(source) if name.startswith(("locspoof.protocol", "pymobiledevice3"))}
    assert not forbidden, f"{source.name} importe la couche fragile : {sorted(forbidden)}"


def test_importing_business_logic_does_not_load_pymobiledevice3() -> None:
    """Un import de la logique métier ne doit rien charger d'iOS.

    Vérifié dans un interpréteur neuf : dans celui du test, `protocol` a pu être importé
    par un autre test.
    """
    import subprocess
    import sys

    code = (
        "import sys; import locspoof.session, locspoof.fakes, locspoof.motion.route, locspoof.routing; "
        "assert not [m for m in sys.modules if m.startswith('pymobiledevice3')], "
        "'pymobiledevice3 chargé par la logique métier'"
    )
    subprocess.run([sys.executable, "-c", code], check=True, cwd=PACKAGE.parent)
