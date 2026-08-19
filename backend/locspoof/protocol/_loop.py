"""Boucle asyncio dédiée, tournant dans un thread à part.

Raison d'être (ADR docs/adr/0001) : le contrat `LocationBackend` est synchrone, alors que
tout `pymobiledevice3` est asynchrone. Plutôt que de contaminer la logique métier avec
asyncio, on confine une boucle d'événements ici et on la pilote depuis le thread appelant.

Une boucle **persistante** est indispensable, pas un `asyncio.run()` par appel : le tunnel,
la connexion DTX et le canal de simulation sont des objets vivants attachés à leur boucle.
Les recréer à chaque `set_location` reviendrait à rouvrir la session à chaque battement —
exactement la cause C1 que le produit existe pour éviter.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Coroutine
from concurrent.futures import Future
from typing import Any, TypeVar

T = TypeVar("T")


class AsyncLoopThread:
    """Une boucle asyncio possédée par un thread, pilotable de façon synchrone."""

    def __init__(self, name: str = "locspoof-proto") -> None:
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()
        self._ready.wait()

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.call_soon(self._ready.set)
        self._loop.run_forever()

    def run(self, coro: Coroutine[Any, Any, T], timeout: float | None = None) -> T:
        """Exécute une coroutine sur la boucle et attend son résultat.

        Les exceptions traversent telles quelles, dans le thread appelant. En cas de
        timeout, la tâche sous-jacente est annulée sur la boucle au lieu d'être
        abandonnée : sans ça, elle continue de tourner en arrière-plan et se plaint
        bruyamment (« Task was destroyed but it is pending! ») quand le garbage collector
        finit par la ramasser.
        """
        future: Future[T] = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(timeout)
        except TimeoutError:
            future.cancel()
            raise

    def close(self) -> None:
        """Arrête la boucle et joint le thread. Idempotent."""
        if not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=5.0)
            self._loop.close()
