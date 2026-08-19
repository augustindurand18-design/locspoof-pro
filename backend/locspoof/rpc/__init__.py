"""Serveur JSON-RPC local : le contrat entre l'UI et la logique métier (§3.1).

**Pourquoi ce composant existe dès la Phase 2, avant le daemon de la Phase 1bis** : une UI
ne peut pas piloter le backend par des appels CLI ponctuels. Chaque invocation ouvrirait
puis fermerait la session DVT, et la position retomberait à la réalité en quelques secondes
(cause C1, §2.4). Un processus persistant qui garde la session ouverte est donc une
*condition d'existence* de l'UI, pas un raffinement.

Ce module est le germe de `locspoofd` : il détient déjà l'état désiré et le réaffirme à
1 Hz. La Phase 1bis y ajoutera la machine à états complète, le watchdog, la reconnexion
avec backoff et le journal de santé de session.
"""

from __future__ import annotations

from locspoof.rpc.server import DEFAULT_SOCKET_PATH, RpcServer, serve

__all__ = ["DEFAULT_SOCKET_PATH", "RpcServer", "serve"]
