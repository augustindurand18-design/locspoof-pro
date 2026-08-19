"""Point d'entrée du sidecar : démarre le serveur JSON-RPC et rien d'autre.

Séparé de `locspoof.cli` pour que PyInstaller n'embarque pas Click ni les commandes
interactives, dont l'application n'a aucun usage.
"""

from __future__ import annotations

import logging
import os
import sys


def _configure_logging() -> "pathlib.Path | None":
    """Journalise à l'écran *et* dans un fichier.

    Lancé depuis l'application, ce serveur n'a aucune console : sans fichier, un échec au
    démarrage ne laisse strictement aucune trace, et il n'y a rien à examiner. C'est
    précisément la situation où un journal est indispensable — d'autant que le portage
    Windows n'a jamais été exécuté.

    `LOCSPOOF_DEBUG` passe le niveau à DEBUG, y compris pour `pymobiledevice3`, dont les
    messages sont la seule fenêtre sur la couche protocole.
    """
    import pathlib

    debug = bool(os.environ.get("LOCSPOOF_DEBUG"))
    level = logging.DEBUG if debug else logging.INFO
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]

    log_path = None
    try:
        from locspoof.rpc.transport import data_dir

        directory = data_dir()
        directory.mkdir(parents=True, exist_ok=True)
        log_path = directory / "locspoofd.log"
        # Écrasé à chaque démarrage : c'est la session courante qu'on examine, et un
        # journal qui grossit sans fin sur la machine d'un client n'aide personne.
        handlers.append(logging.FileHandler(log_path, mode="w", encoding="utf-8"))
    except Exception:  # noqa: BLE001 — l'absence de journal ne doit pas empêcher de servir
        pass

    logging.basicConfig(
        level=level, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", handlers=handlers
    )
    logging.getLogger("pymobiledevice3").setLevel(logging.DEBUG if debug else logging.WARNING)
    return log_path


def main() -> int:
    log_path = _configure_logging()

    from locspoof.rpc import DEFAULT_SOCKET_PATH, serve

    socket_path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_SOCKET_PATH
    logging.info("locspoofd démarre — point d'entrée %s", socket_path)
    if log_path is not None:
        logging.info("journal : %s", log_path)
    try:
        serve(socket_path)
    except Exception:
        # Tracé avant de mourir : sans cela, un échec au démarrage sous l'application ne
        # laisse aucune trace exploitable.
        logging.exception("locspoofd s'est arrêté sur une erreur")
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
