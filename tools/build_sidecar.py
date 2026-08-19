#!/usr/bin/env python3
"""Compile le serveur JSON-RPC en binaire autonome, embarqué dans l'app (« sidecar »).

    uv run --with pyinstaller python tools/build_sidecar.py

**Pourquoi c'est nécessaire** : l'interface ne peut pas fonctionner sans un serveur
persistant (cause C1, §2.4). Sans sidecar, l'application dans le dossier Applications
serait une coquille inutilisable sans terminal ouvert — ce qui n'est pas un produit
vendable.

Tauri exige que le binaire externe porte le suffixe du triplet de la cible (par exemple
`locspoofd-aarch64-apple-darwin`), afin qu'un paquet universel puisse embarquer les
variantes de chaque architecture. Ce script s'en charge.
"""

from __future__ import annotations

import importlib.util
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BINARIES = ROOT / "frontend" / "src-tauri" / "binaries"
ENTRY = ROOT / "tools" / "_sidecar_entry.py"


def target_triple() -> str:
    """Triplet Rust de la machine courante, tel que Tauri l'attend dans le nom du fichier."""
    machine = platform.machine()
    if sys.platform == "darwin":
        return "aarch64-apple-darwin" if machine == "arm64" else "x86_64-apple-darwin"
    if sys.platform == "win32":
        return "x86_64-pc-windows-msvc"
    return f"{machine}-unknown-linux-gnu"


def main() -> int:
    BINARIES.mkdir(parents=True, exist_ok=True)
    build = ROOT / "build" / "sidecar"

    command = [
        sys.executable, "-m", "PyInstaller",
        "--onefile",
        "--name", "locspoofd",
        "--distpath", str(build / "dist"),
        "--workpath", str(build / "work"),
        "--specpath", str(build),
        "--noconfirm",
        # pymobiledevice3 charge une partie de ses services dynamiquement : sans cette
        # collecte explicite, le binaire se construit sans erreur puis échoue à
        # l'exécution sur un module manquant — panne d'autant plus pénible qu'elle
        # n'apparaît qu'une fois l'app distribuée.
        # Les profils cinématiques sont une *donnée*, pas un module : sans cette
        # inclusion explicite le binaire se construit et démarre, puis échoue au premier
        # trajet sur un fichier introuvable. Constaté dans l'application livrée alors que
        # tout marchait depuis les sources.
        # Le séparateur de `--add-data` diffère selon le système : « ; » sous Windows.
        "--add-data", f"{ROOT / 'data' / 'profiles.yaml'}{os.pathsep}data",
        "--collect-all", "pymobiledevice3",
        "--collect-submodules", "locspoof",
        # Certaines dépendances lisent leurs *métadonnées de paquet* à l'import
        # (`importlib.metadata.version(...)`) — `apple_compress`, atteint via
        # pyimg4/ipsw_parser, le fait. PyInstaller n'embarque pas ces métadonnées par
        # défaut : sans cette option, le binaire se construit sans erreur puis meurt au
        # démarrage sur un `PackageNotFoundError`. Constaté, pas supposé.
        "--recursive-copy-metadata", "pymobiledevice3",
        str(ENTRY),
    ]
    # `apple_compress` est une dépendance propre à macOS : demander ses métadonnées sur un
    # système où elle n'est pas installée fait échouer PyInstaller. On ne l'ajoute donc que
    # si elle est réellement là.
    if importlib.util.find_spec("apple_compress") is not None:
        command[-1:-1] = ["--copy-metadata", "apple_compress"]

    print(" ".join(command))
    subprocess.run(command, check=True, cwd=ROOT)

    # Tauri attend le suffixe du triplet, et l'extension propre au système : sous Windows
    # `locspoofd-x86_64-pc-windows-msvc.exe`, sinon le binaire externe n'est pas trouvé.
    suffix = ".exe" if sys.platform == "win32" else ""
    produced = build / "dist" / f"locspoofd{suffix}"
    target = BINARIES / f"locspoofd-{target_triple()}{suffix}"
    shutil.copy2(produced, target)
    if not suffix:
        target.chmod(0o755)
    print(f"\nSidecar : {target} ({target.stat().st_size // (1024 * 1024)} Mio)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
