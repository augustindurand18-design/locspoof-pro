"""Transport local du serveur JSON-RPC, selon le système.

**macOS/Linux — socket Unix.** Protégé par les permissions du système de fichiers (0600) :
seul l'utilisateur courant peut piloter la position de son appareil.

**Windows — TCP sur 127.0.0.1, avec jeton.** Windows n'expose pas de socket Unix
exploitable en Python sans dépendance native supplémentaire, et un port local seul serait
joignable par n'importe quel processus de la machine, y compris une page web ouverte dans
le navigateur. On rétablit donc la même frontière de confiance qu'un socket Unix : le
serveur écrit port et jeton dans un fichier du profil utilisateur, et refuse toute
connexion qui ne présente pas ce jeton en première ligne. Lire le fichier demande les
droits de l'utilisateur — exactement ce que protégeait le socket Unix.

Le cadre JSON-RPC lui-même (`protocol.py`) ne connaît rien de tout ceci : c'est ce qui
permet ce portage sans toucher aux méthodes exposées.
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import sys
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"
TOKEN_BYTES = 32


def default_endpoint() -> Path:
    """Emplacement du point d'entrée : socket Unix, ou fichier décrivant le port TCP."""
    if IS_WINDOWS:
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        return base / "LocSpoof" / "endpoint.json"
    return Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "locspoof.sock"


def data_dir() -> Path:
    """Dossier de données de l'application, selon les conventions du système."""
    if IS_WINDOWS:
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "LocSpoof"
    return Path.home() / "Library" / "Application Support" / "LocSpoof"


class Listener:
    """Socket d'écoute et, sous Windows, le jeton qui en garde l'accès."""

    def __init__(self, sock: socket.socket, endpoint: Path, token: str | None) -> None:
        self.socket = sock
        self.endpoint = endpoint
        self.token = token

    def close(self) -> None:
        self.socket.close()
        # Le point d'entrée ne doit pas survivre au serveur : un fichier resté en place
        # ferait tenter une connexion vers un port mort.
        self.endpoint.unlink(missing_ok=True)


def create_listener(endpoint: Path, backlog: int = 8) -> Listener:
    endpoint.parent.mkdir(parents=True, exist_ok=True)

    if not IS_WINDOWS:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(endpoint))
        os.chmod(endpoint, 0o600)
        sock.listen(backlog)
        return Listener(sock, endpoint, token=None)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # Port éphémère plutôt que fixe : deux comptes utilisateurs sur la même machine ne
    # doivent pas se disputer un numéro de port.
    sock.bind(("127.0.0.1", 0))
    sock.listen(backlog)
    token = secrets.token_hex(TOKEN_BYTES)
    endpoint.write_text(
        json.dumps({"port": sock.getsockname()[1], "token": token}), encoding="utf-8"
    )
    return Listener(sock, endpoint, token=token)


def connect(endpoint: Path, timeout: float = 5.0) -> socket.socket:
    """Ouvre une connexion cliente. Émet le jeton d'abord sous Windows."""
    if not IS_WINDOWS:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(str(endpoint))
        return sock

    details = json.loads(endpoint.read_text(encoding="utf-8"))
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    sock.connect(("127.0.0.1", int(details["port"])))
    sock.sendall((details["token"] + "\n").encode())
    return sock


def is_live(endpoint: Path) -> bool:
    """Une instance écoute-t-elle déjà derrière ce point d'entrée ?

    Distingue un reliquat d'arrêt brutal — qu'on peut écraser — d'une instance vivante,
    qu'écraser couperait en pleine session.
    """
    if not endpoint.exists():
        return False
    try:
        sock = connect(endpoint, timeout=0.3)
    except (OSError, ValueError, KeyError, json.JSONDecodeError):
        return False
    sock.close()
    return True
