"""Point d'entrée du sidecar : démarre le serveur JSON-RPC et rien d'autre.

Séparé de `locspoof.cli` pour que PyInstaller n'embarque pas Click ni les commandes
interactives, dont l'application n'a aucun usage.
"""

from __future__ import annotations

import logging
import sys


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s")
    logging.getLogger("pymobiledevice3").setLevel(logging.WARNING)

    from locspoof.rpc import DEFAULT_SOCKET_PATH, serve

    socket_path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_SOCKET_PATH
    logging.info("sidecar locspoofd, socket %s", socket_path)
    serve(socket_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
