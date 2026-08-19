"""Maintien de l'état désiré : la boucle qui répond au problème #1 du cahier des charges.

C'est le noyau de ce qui deviendra `locspoofd` en Phase 1bis. Ici, version Phase 0 :
mono-position, synchrone, au premier plan — mais déjà bâtie sur le bon invariant.

**L'invariant** (§2.4) : la session détient l'*état désiré*. Toute reprise réapplique cet
état. L'appelant (CLI aujourd'hui, UI demain) n'est jamais la source de vérité de ce qui
doit être simulé à l'instant t.

Ce module est de la logique pure : aucun import de `locspoof.protocol`, aucun accès I/O
autre que par le `LocationBackend` qu'on lui passe, et horloge/sommeil injectables — donc
un soak de 8 h se teste en quelques millisecondes en CI.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum

from locspoof.backend import DeviceInfo, LocationBackend, LocationBackendError

logger = logging.getLogger(__name__)

BACKOFF_START_S = 0.1
BACKOFF_MAX_S = 2.0
"""Backoff 100 ms, 200 ms, 400 ms… plafonné à 2 s, illimité (§2.4).

Le plafond bas est ce qui tient la promesse P2 (< 3 s) : une rupture ne coûte jamais plus
qu'un cycle de 2 s plus le temps de rétablissement du lien.
"""

HEARTBEAT_S = 1.0
"""Cadence de réaffirmation de l'état désiré sur le canal DVT."""


class State(Enum):
    """États de la machine décrite en §2.4."""

    IDLE = "idle"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    """Lien ouvert, mais aucune position imposée — l'appareil garde la sienne.

    État distinct de `SIMULATING` à dessein : les confondre faisait annoncer une simulation
    en cours dès la connexion, alors que rien n'était injecté. L'utilisateur voyait
    « simulation active » sans que sa position ait bougé.
    """
    SIMULATING = "simulating"
    RECOVERING = "recovering"
    STOPPED = "stopped"


@dataclass(frozen=True)
class Outage:
    """Une rupture de lien, journalisée pour le panneau « santé de session »."""

    started_at: float
    duration_s: float
    attempts: int
    cause: str


@dataclass
class HoldSession:
    """Tient une position fixe aussi longtemps qu'on le lui demande.

    :param backend: implémentation de `LocationBackend` (réelle ou factice).
    :param udid: appareil ciblé ; `None` = premier appareil USB.
    :param sleep: injecté pour les tests (permet de simuler 8 h sans attendre).
    :param clock: idem, horloge monotone.
    """

    backend: LocationBackend
    udid: str | None = None
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic

    state: State = State.IDLE
    device: DeviceInfo | None = None
    desired: tuple[float, float] | None = None
    """L'état désiré : (lat, lon), ou None si rien ne doit être simulé."""
    outages: list[Outage] = field(default_factory=list)
    asserts: int = 0
    """Nombre de réaffirmations de position envoyées à l'appareil."""

    def open(self) -> DeviceInfo:
        """Ouvre la session sans imposer de position.

        Séparé de `start` parce que les deux étapes n'ont ni le même coût ni le même
        effet : établir le lien (lockdown, DDI, tunnel) est l'opération lente, alors que
        poser une position est instantané. Les enchaîner de force obligerait à choisir un
        point avant même de savoir si l'appareil répond.

        Sans état désiré, le battement ne réaffirme rien : l'appareil garde sa position
        réelle jusqu'à ce qu'on en demande une autre.
        """
        self.state = State.CONNECTING
        self.device = self.backend.connect(self.udid)
        self.state = State.CONNECTED
        return self.device

    def start(self, lat: float, lon: float) -> DeviceInfo:
        """Se connecte et impose la position une première fois."""
        self.desired = (lat, lon)
        self.state = State.CONNECTING
        self.device = self.backend.connect(self.udid)
        self._assert_desired()
        self.state = State.SIMULATING
        return self.device

    def hold(self, duration_s: float) -> None:
        """Maintient l'état désiré pendant `duration_s`, en réparant les ruptures.

        Ne rend la main qu'à l'expiration du délai. Une rupture n'interrompt pas le
        maintien : elle est réparée, journalisée, et le décompte continue.

        La durée de `tick()` est déduite du prochain sommeil, pour que la cadence reste
        proche de `HEARTBEAT_S` même quand `tick()` coûte un vrai aller-retour réseau
        (constaté sur matériel : ~2 % de battements en moins sur 30 min sans cette
        compensation — sans conséquence sur P1/P2, mais évitable). Sans effet sur
        `FakeBackend` : son `tick()` n'avance jamais l'horloge, le coût y est toujours nul.
        """
        deadline = self.clock() + duration_s
        tick_cost = 0.0
        while self.clock() < deadline:
            wait = min(max(HEARTBEAT_S - tick_cost, 0.0), max(0.0, deadline - self.clock()))
            self.sleep(wait)
            before = self.clock()
            self.tick()
            tick_cost = self.clock() - before

    def tick(self) -> None:
        """Un battement : réaffirme l'état désiré, et répare si le lien est tombé.

        Séparé de `hold` pour être appelable depuis une boucle d'événements (le futur
        daemon) aussi bien que depuis la boucle bloquante ci-dessus.
        """
        if self.state is State.STOPPED:
            return
        if self.desired is None:
            # Lien ouvert sans position à tenir : rien à réaffirmer, et surtout rien à
            # annoncer comme simulé.
            if self.state is State.SIMULATING:
                self.state = State.CONNECTED
            return
        try:
            self._assert_desired()
            self.state = State.SIMULATING
        except LocationBackendError as exc:
            self._recover(cause=str(exc))

    def stop(self) -> None:
        """Libère la position réelle et ferme la session. Idempotent.

        Rendre la position réelle avant de fermer est délibéré : la simulation tomberait
        de toute façon à la fermeture du canal (C1), mais un `clear` explicite rend
        l'arrêt observable côté appareil au lieu de dépendre d'un effet de bord.
        """
        if self.state is State.STOPPED:
            return
        self.desired = None
        try:
            if self.backend.is_alive():
                self.backend.clear()
        except LocationBackendError as exc:
            logger.warning("clear() a échoué à l'arrêt, on ferme quand même : %s", exc)
        finally:
            self.backend.close()
            self.state = State.STOPPED

    # -- interne ---------------------------------------------------------------------

    def _assert_desired(self) -> None:
        assert self.desired is not None
        lat, lon = self.desired
        self.backend.set_location(lat, lon)
        self.asserts += 1

    def _recover(self, cause: str) -> None:
        """Reconnecte avec backoff, puis réapplique l'état désiré.

        Boucle sans limite de tentatives : une rupture USB peut durer le temps que
        l'utilisateur rebranche le câble, et abandonner ferait exactement ce que le
        produit promet de ne pas faire — rendre la position réelle.
        """
        self.state = State.RECOVERING
        started_at = self.clock()
        backoff = BACKOFF_START_S
        attempts = 0
        logger.warning("lien perdu (%s) — reprise en cours", cause)

        while self.desired is not None:
            attempts += 1
            try:
                self.backend.close()
                self.device = self.backend.connect(self.udid)
                self._assert_desired()
            except LocationBackendError:
                self.sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX_S)
                continue
            self.state = State.SIMULATING
            self.outages.append(
                Outage(
                    started_at=started_at,
                    duration_s=self.clock() - started_at,
                    attempts=attempts,
                    cause=cause,
                )
            )
            logger.info("position rétablie après %.2f s (%d tentative·s)", self.outages[-1].duration_s, attempts)
            return

    @property
    def worst_outage_s(self) -> float:
        """Plus longue rupture de la session — la mesure directe de P2 (< 3 s)."""
        return max((o.duration_s for o in self.outages), default=0.0)
