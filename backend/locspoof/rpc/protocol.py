"""Cadre JSON-RPC 2.0, indépendant du transport.

Séparé du serveur pour être testable sans socket : encoder/décoder des requêtes est de la
logique pure, la manipulation de descripteurs ne l'est pas.

**Contrat versionné** (§3.1) : `protocol_version` est renvoyé par `status`. L'UI doit le
vérifier au démarrage et refuser de fonctionner sur une version majeure inconnue plutôt que
d'échouer plus tard, au milieu d'une simulation, sur un champ absent.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

PROTOCOL_VERSION = "1.0"

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

DEVICE_ERROR = -32000
"""Erreur métier propre au domaine : appareil absent, non appairé, canal perdu.

Distinguée d'`INTERNAL_ERROR` à dessein : l'UI doit pouvoir afficher un message
actionnable (« déverrouillez l'iPhone ») plutôt qu'un « erreur interne » qui n'aide
personne.
"""


@dataclass(frozen=True)
class Request:
    method: str
    params: dict[str, Any]
    id: Any


class ProtocolError(Exception):
    """Requête inexploitable, avec le code JSON-RPC à renvoyer."""

    def __init__(self, code: int, message: str, request_id: Any = None) -> None:
        self.code = code
        self.request_id = request_id
        super().__init__(message)


def decode_request(line: bytes) -> Request:
    """Décode une requête JSON-RPC. Lève `ProtocolError` avec le bon code."""
    try:
        payload = json.loads(line)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ProtocolError(PARSE_ERROR, f"JSON invalide : {exc}") from exc

    if not isinstance(payload, dict):
        raise ProtocolError(INVALID_REQUEST, "la requête doit être un objet JSON")

    request_id = payload.get("id")
    method = payload.get("method")
    if not isinstance(method, str) or not method:
        raise ProtocolError(INVALID_REQUEST, "champ 'method' manquant ou invalide", request_id)

    params = payload.get("params", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ProtocolError(INVALID_PARAMS, "'params' doit être un objet", request_id)

    return Request(method=method, params=params, id=request_id)


def encode_result(request_id: Any, result: Any) -> bytes:
    return json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}).encode() + b"\n"


def encode_error(request_id: Any, code: int, message: str) -> bytes:
    return json.dumps(
        {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
    ).encode() + b"\n"
