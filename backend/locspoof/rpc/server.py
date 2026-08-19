"""Serveur JSON-RPC sur socket Unix, détenteur de l'état désiré.

**Pourquoi un socket Unix et pas un port HTTP local** : un port TCP sur localhost est
joignable par n'importe quel processus de la machine, y compris par une page web ouverte
dans le navigateur de l'utilisateur. Un socket Unix est protégé par les permissions du
système de fichiers (créé en 0600), ce qui est le bon niveau d'isolation pour un service
qui pilote la position d'un appareil. Le cahier des charges dit « socket local » (§2.4) ;
c'est cette lecture-là qu'on retient.

Limite connue : Windows n'a pas de socket Unix utilisable de la même façon. Le portage
passera par un *named pipe*, à traiter en Phase 1bis en même temps que le service Windows
— la couche `protocol.py` est déjà indépendante du transport pour que ce portage ne touche
qu'à ce fichier.
"""

from __future__ import annotations

import logging
import os
import secrets
import socket
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from locspoof.backend import LocationBackend, LocationBackendError
from locspoof.rpc.protocol import (
    DEVICE_ERROR,
    INTERNAL_ERROR,
    INVALID_PARAMS,
    METHOD_NOT_FOUND,
    PROTOCOL_VERSION,
    ProtocolError,
    Request,
    decode_request,
    encode_error,
    encode_result,
)
from locspoof.keepawake import KeepAwake
from locspoof.rpc import transport
from locspoof.rpc.playback import Playback, PlaybackState
from locspoof.store import Store
from locspoof.session import HEARTBEAT_S, HoldSession, State

logger = logging.getLogger(__name__)

DEFAULT_SOCKET_PATH = transport.default_endpoint()

PUBLIC_VALHALLA_URL = "https://valhalla1.openstreetmap.de"
"""Instance Valhalla publique, opérée par la communauté OpenStreetMap.

Réserve à ne pas perdre de vue pour la distribution : ces instances communautaires
interdisent l'usage commercial soutenu. La V1 devra soit s'auto-héberger (cf. deploy/),
soit assumer un fournisseur payant. Consigné dans deploy/README.md.
"""

LOCAL_VALHALLA_URL = "http://localhost:8002"
ROUTING_PROBE_TIMEOUT_S = 0.6
ROUTING_PROBE_TTL_S = 60.0

_routing_cache: tuple[float, str] = (0.0, "")


def _resolve_routing_url() -> str:
    """Choisit le moteur d'itinéraire tout seul : local s'il tourne, public sinon.

    Aucun réglage exposé : l'utilisateur n'a aucun moyen d'arbitrer entre deux moteurs qui
    rendent le même service, et lui poser la question était une option de plus sans
    bénéfice. Le local est préféré quand il répond — plus rapide, et rien ne sort de la
    machine ; à défaut, l'instance publique évite d'imposer une installation.

    Sonde mise en cache : la tester à chaque itinéraire ajouterait un aller-retour à chaque
    calcul, alors qu'un serveur local ne démarre ni ne s'arrête toutes les secondes.
    `LOCSPOOF_VALHALLA_URL` court-circuite la détection.
    """
    global _routing_cache
    forced = os.environ.get("LOCSPOOF_VALHALLA_URL")
    if forced:
        return forced

    import time as _time

    checked_at, url = _routing_cache
    now = _time.monotonic()
    if url and now - checked_at < ROUTING_PROBE_TTL_S:
        return url

    resolved = PUBLIC_VALHALLA_URL
    try:
        import urllib.request

        with urllib.request.urlopen(
            f"{LOCAL_VALHALLA_URL}/status", timeout=ROUTING_PROBE_TIMEOUT_S
        ) as response:
            if response.status == 200:
                resolved = LOCAL_VALHALLA_URL
    except Exception:  # noqa: BLE001 — l'absence de moteur local est le cas courant
        pass

    _routing_cache = (now, resolved)
    return resolved


MAX_SOCKET_PATH_LEN = 100
"""Limite système sur la longueur d'un chemin de socket Unix.

Ce n'est pas une limite de ce code mais de `sockaddr_un` : environ 104 octets sur macOS,
108 sur Linux. Dépassée, `bind()` échoue avec « AF_UNIX path too long », message qui
n'aide personne. On vérifie donc en amont pour dire quoi faire — un utilisateur dont le
dossier personnel est profondément imbriqué rencontrerait ce cas sans jamais deviner
pourquoi. Marge volontaire sous la limite réelle : elle porte sur des octets, et un
chemin contenant des accents en consomme plus que de caractères."""


class RpcServer:
    """Sert les requêtes de l'UI et réaffirme l'état désiré en continu.

    Deux fils d'exécution partagent la session : la boucle d'acceptation (qui traite les
    requêtes) et le battement de cœur (qui réaffirme la position à 1 Hz). Un verrou unique
    les sérialise — la couche protocole `pymobiledevice3` n'est pas réentrante, et deux
    `set_location` simultanés corrompraient le canal DVT.
    """

    def __init__(
        self,
        backend_factory: Callable[[], LocationBackend],
        socket_path: Path = DEFAULT_SOCKET_PATH,
        heartbeat_s: float = HEARTBEAT_S,
        store: Store | None = None,
    ) -> None:
        self._backend_factory = backend_factory
        self.socket_path = Path(socket_path)
        self._heartbeat_s = heartbeat_s

        self._lock = threading.RLock()
        self._session: HoldSession | None = None
        self._playback = Playback()
        self._devices: list[Any] = []
        self._present: set[str] = set()
        self._store = store if store is not None else Store()
        self._keep_awake = KeepAwake()
        self._history_id: int | None = None
        self._server: socket.socket | None = None
        self._listener: transport.Listener | None = None
        self._stopping = threading.Event()
        self._heartbeat: threading.Thread | None = None
        self._watcher: threading.Thread | None = None

        self._methods: dict[str, Callable[[dict[str, Any]], Any]] = {
            "ping": self._ping,
            "status": self._status,
            "list_devices": self._list_devices,
            "connect": self._connect,
            "set_location": self._set_location,
            "clear": self._clear,
            "disconnect": self._disconnect,
            "geocode": self._geocode,
            "set_transport": self._set_transport,
            "prepare_wireless": self._prepare_wireless,
            "diagnose_wireless": self._diagnose_wireless,
            "add_favorite": self._add_favorite,
            "list_favorites": self._list_favorites,
            "delete_favorite": self._delete_favorite,
            "list_history": self._list_history,
            "clear_history": self._clear_history,
            "nudge": self._nudge,
            "plan_route": self._plan_route,
            "plan_waypoints": self._plan_waypoints,
            "list_profiles": self._list_profiles,
            "play": self._play,
            "pause": self._pause,
            "stop_route": self._stop_route,
        }

    # -- cycle de vie ------------------------------------------------------------------

    def start(self) -> None:
        """Ouvre le socket et démarre le battement de cœur."""
        encoded_length = len(str(self.socket_path).encode())
        if encoded_length > MAX_SOCKET_PATH_LEN:
            raise ValueError(
                f"chemin de socket trop long ({encoded_length} octets, maximum "
                f"{MAX_SOCKET_PATH_LEN}) : {self.socket_path}\n"
                "Limite du système, pas de l'application. Choisir un chemin plus court, "
                "par exemple sous /tmp."
            )
        if self.socket_path.exists():
            # Reliquat d'un arrêt brutal : un point d'entrée orphelin empêcherait
            # l'ouverture. On ne le supprime qu'après avoir vérifié que personne n'écoute
            # derrière, sinon on couperait une instance vivante.
            if transport.is_live(self.socket_path):
                raise RuntimeError(f"une instance écoute déjà sur {self.socket_path}")
            self.socket_path.unlink()

        self._listener = transport.create_listener(self.socket_path)
        self._server = self._listener.socket
        self._server.settimeout(0.5)

        self._heartbeat = threading.Thread(target=self._heartbeat_loop, name="locspoof-hb", daemon=True)
        self._heartbeat.start()
        # Fil distinct du battement, à dessein. Maintenir la position est critique et doit
        # tenir la cadence ; découvrir les appareils est informatif et peut durer (usbmuxd
        # lent, lockdown à ouvrir). Les mêler faisait rater des battements — mesuré : plus
        # aucune réaffirmation pendant que la veille travaillait.
        self._watcher = threading.Thread(target=self._watch_loop, name="locspoof-watch", daemon=True)
        self._watcher.start()
        logger.info("serveur JSON-RPC à l'écoute sur %s", self.socket_path)

    def serve_forever(self) -> None:
        """Boucle d'acceptation. Rend la main sur `stop()` ou KeyboardInterrupt."""
        assert self._server is not None, "start() doit être appelé avant serve_forever()"
        try:
            while not self._stopping.is_set():
                try:
                    connection, _ = self._server.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                threading.Thread(
                    target=self._handle_client, args=(connection,), daemon=True
                ).start()
        except KeyboardInterrupt:
            logger.info("interruption demandée")

    def stop(self) -> None:
        """Arrête tout et rend la position réelle. Idempotent."""
        self._stopping.set()
        if self._heartbeat is not None:
            self._heartbeat.join(timeout=3.0)
        if self._watcher is not None:
            self._watcher.join(timeout=3.0)
        with self._lock:
            if self._session is not None:
                self._close_history()
                self._session.stop()
                self._session = None
            self._playback.stop()
            self._keep_awake.stop()
        if self._listener is not None:
            self._listener.close()
            self._listener = None
            self._server = None

    def __enter__(self) -> RpcServer:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # -- battement de cœur -------------------------------------------------------------

    def _heartbeat_loop(self) -> None:
        """Réaffirme l'état désiré à 1 Hz — c'est ce qui empêche la position de retomber.

        Une exception ici ne doit jamais tuer le fil : la session sait se réparer, et un
        battement muet vaut mieux qu'un serveur qui cesse silencieusement de maintenir la
        position tout en répondant « tout va bien » aux requêtes de statut.
        """
        while not self._stopping.wait(self._heartbeat_s):
            try:
                with self._lock:
                    # La lecture d'un trajet ne fait que déplacer l'état désiré ; c'est
                    # toujours la session qui l'impose et le répare. Une seule source de
                    # vérité, donc une rupture de lien en plein trajet est réparée par le
                    # mécanisme du §2.4 sans logique dédiée.
                    sample = self._playback.tick()
                    if sample is not None and self._session is not None:
                        self._session.desired = (sample.lat, sample.lon)
                    if self._session is not None and self._session.desired is not None:
                        self._session.tick()
            except Exception:  # noqa: BLE001
                logger.exception("échec d'un battement, on continue")

    # -- traitement des requêtes -------------------------------------------------------

    DEVICE_WATCH_S = 1.0

    def _watch_loop(self) -> None:
        """Veille des appareils, dans son propre fil. Ne lève jamais.

        Séparée du battement pour que la découverte — qui peut être lente — ne puisse
        jamais retarder la réaffirmation de la position. Hors du verrou de session
        également : une connexion en cours ne doit pas geler la veille, ni l'inverse.
        """
        while not self._stopping.wait(self.DEVICE_WATCH_S):
            try:
                self._refresh_devices()
            except Exception:  # noqa: BLE001
                logger.exception("veille des appareils : échec, on continue")

    def _handle_client(self, connection: socket.socket) -> None:
        with connection, connection.makefile("rwb") as stream:
            if not self._authenticate(stream):
                return
            for line in stream:
                line = line.strip()
                if not line:
                    continue
                response = self._dispatch(line)
                stream.write(response)
                stream.flush()

    def _authenticate(self, stream: Any) -> bool:
        """Sous Windows, la première ligne doit porter le jeton d'accès.

        Sans elle, un port sur 127.0.0.1 serait joignable par n'importe quel processus de
        la machine. Le jeton rétablit la frontière que les permissions du socket Unix
        assurent ailleurs. Aucun effet sur macOS et Linux, où il n'y a pas de jeton.
        """
        expected = self._listener.token if self._listener else None
        if expected is None:
            return True
        presented = stream.readline().strip().decode("utf-8", "replace")
        if secrets.compare_digest(presented, expected):
            return True
        logger.warning("connexion refusée : jeton invalide")
        return False

    def _dispatch(self, line: bytes) -> bytes:
        try:
            request = decode_request(line)
        except ProtocolError as exc:
            return encode_error(exc.request_id, exc.code, str(exc))

        handler = self._methods.get(request.method)
        if handler is None:
            # Un simple « méthode inconnue » ne dit pas quoi faire. Le cas de loin le plus
            # fréquent n'est pas une faute de frappe mais une divergence de versions : une
            # interface plus récente que le serveur encore en cours d'exécution (mise à
            # jour partielle, serveur lancé avant un déploiement). Le message doit donc
            # nommer cette cause et la version en service.
            return encode_error(
                request.id,
                METHOD_NOT_FOUND,
                f"méthode inconnue : {request.method}. Ce serveur (protocole "
                f"{PROTOCOL_VERSION}) expose : {', '.join(sorted(self._methods))}. "
                "Si l'interface est plus récente, redémarrer `locspoof serve`.",
            )

        try:
            return encode_result(request.id, handler(request.params))
        except ProtocolError as exc:
            return encode_error(request.id, exc.code, str(exc))
        except LocationBackendError as exc:
            # Erreur métier : l'UI doit afficher ce message tel quel, il est actionnable.
            return encode_error(request.id, DEVICE_ERROR, str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("échec de %s", request.method)
            return encode_error(request.id, INTERNAL_ERROR, f"{type(exc).__name__}: {exc}")

    # -- méthodes exposées -------------------------------------------------------------

    def _ping(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"pong": True, "protocol_version": PROTOCOL_VERSION}

    def _status(self, params: dict[str, Any]) -> dict[str, Any]:
        """Ne bloque jamais plus d'un instant, même pendant une opération longue.

        `connect` garde le verrou plusieurs secondes (lockdown, montage du DDI,
        établissement du tunnel). Si `status` attendait ce même verrou, l'interface — qui
        l'interroge chaque seconde — se figerait pendant toute la connexion, en empilant
        au passage une connexion bloquée par seconde. C'est exactement le symptôme
        « l'application plante » rapporté en usage.

        Le statut est donc en lecture opportuniste : verrou pris avec un délai court, et à
        défaut on répond « occupé » plutôt que d'attendre. Une lecture d'état n'a aucune
        raison de faire patienter qui que ce soit.
        """
        if not self._lock.acquire(timeout=0.15):
            # Même forme que la réponse normale, à l'état près. Une charge utile amputée
            # ferait planter tout consommateur qui lit un champ absent — constaté
            # immédiatement à l'usage, et l'interface aurait fait pareil.
            return {
                **self._idle_payload(),
                "state": "busy",
                "busy": True,
            }
        try:
            return self._status_locked()
        finally:
            self._lock.release()

    def _common_payload(self) -> dict[str, Any]:
        """Champs présents dans *toutes* les réponses de statut.

        Source unique : les décliner dans chaque variante finissait par en oublier une —
        `keep_awake` n'existait que dans la réponse « aucune session », et disparaissait
        dès qu'une session s'ouvrait.
        """
        return {
            "protocol_version": PROTOCOL_VERSION,
            "busy": False,
            # Cadence réelle du serveur, pas une valeur d'affichage : l'interface doit
            # montrer ce qui se passe, pas un chiffre décoratif.
            "heartbeat_hz": round(1.0 / self._heartbeat_s, 2),
            "playback": self._playback_payload(),
            "transport": _transport_preference(),
            "keep_awake": self._keep_awake.active,
            # La liste vient de la veille du serveur : l'interface n'a rien à interroger
            # elle-même, elle lit un statut qui se met à jour tout seul.
            "devices": self._devices,
        }

    def _idle_payload(self) -> dict[str, Any]:
        """Charge utile complète décrivant « aucune session »."""
        return {
            **self._common_payload(),
            "state": State.IDLE.value,
            "device": None,
            "desired": None,
            "asserts": 0,
            "outages": 0,
            "worst_outage_s": 0.0,
        }

    def _status_locked(self) -> dict[str, Any]:
        """Instantané de l'état. Appelé verrou tenu."""
        session = self._session
        if session is None:
            return self._idle_payload()
        return {
            **self._common_payload(),
            "state": session.state.value,
            "device": _device_payload(session.device),
            "desired": (
                {"lat": session.desired[0], "lon": session.desired[1]} if session.desired else None
            ),
            "asserts": session.asserts,
            "outages": len(session.outages),
            "worst_outage_s": session.worst_outage_s,
        }

    def _list_devices(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        if params.get("force"):
            self._refresh_devices(force=True)
        return self._devices

    def _refresh_devices(self, force: bool = False) -> None:
        """Veille des appareils. Ne lève jamais — appelée depuis le battement.

        Deux niveaux, parce qu'ils n'ont pas le même coût :

        - la **présence** se lit par un simple aller-retour avec usbmuxd, assez léger pour
          tourner à chaque battement ;
        - le **détail** (nom, version d'iOS) exige d'ouvrir un lockdown par appareil, donc
          on ne le refait que lorsque l'ensemble des appareils présents a changé.

        Résultat : un iPhone qui apparaît — câble branché, ou signal Wi-Fi qui revient — est
        vu en une seconde, sans interroger l'appareil en continu pour rien.
        """
        try:
            from locspoof.protocol import present_udids

            present = present_udids()
        except Exception as exc:  # noqa: BLE001
            logger.debug("sonde de présence : %s", exc)
            present = set()

        if not force and present == self._present:
            return
        self._present = present

        if not present:
            self._devices = []
            return
        try:
            from locspoof.protocol import list_devices

            self._devices = [_device_payload(device) for device in list_devices()]
        except Exception as exc:  # noqa: BLE001
            logger.debug("lecture des appareils : %s", exc)
            self._devices = []

    def _connect(self, params: dict[str, Any]) -> dict[str, Any]:
        """Ouvre une session. `lat`/`lon` sont facultatifs.

        Sans coordonnées, on établit seulement le lien — c'est l'opération lente et
        faillible (lockdown, DDI, tunnel), et l'utilisateur doit pouvoir la déclencher
        sans avoir à choisir un point d'abord.
        """
        udid = params.get("udid")
        # Les deux absentes = connexion seule. Une seule des deux = faute de frappe, pas
        # une intention : la traiter comme « sans position » masquerait l'erreur.
        given = [key for key in ("lat", "lon") if params.get(key) is not None]
        if len(given) == 1:
            raise ProtocolError(
                INVALID_PARAMS, "'lat' et 'lon' vont ensemble — omettre les deux pour se connecter sans position"
            )
        position = _coordinates(params) if given else None
        with self._lock:
            if self._session is not None:
                self._session.stop()
            session = HoldSession(backend=self._backend_factory(), udid=udid)
            device = session.start(*position) if position else session.open()
            self._session = session
            # La veille de la machine coupe le lien (cause C2) : on la suspend tant que la
            # session vit, et on la rétablit dès qu'elle se ferme. Un échec ici est encaissé
            # sans bruit : garder la machine éveillée est un confort, jamais une condition
            # pour simuler.
            try:
                self._keep_awake.start()
            except Exception as exc:  # noqa: BLE001
                logger.warning("veille non suspendue (%s) — la session continue", exc)
            self._history_id = self._store.start_session(
                *(position or (0.0, 0.0)), label=device.name, transport=device.transport
            )
            self._present = set()  # forcer une relecture : l'appareil est désormais pris
            return _device_payload(device)

    def _set_location(self, params: dict[str, Any]) -> dict[str, Any]:
        lat, lon = _coordinates(params)
        with self._lock:
            if self._session is None:
                raise ProtocolError(DEVICE_ERROR, "aucune session ouverte — appeler connect d'abord")
            # On modifie l'état *désiré* et on l'applique immédiatement : sans le tick, le
            # déplacement n'apparaîtrait qu'au battement suivant, soit jusqu'à une seconde
            # de latence perçue dans l'UI sur un simple clic.
            self._session.desired = (lat, lon)
            self._session.tick()
            return {"lat": lat, "lon": lon}

    def _clear(self, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self._session is None:
                return {"cleared": False}
            self._session.desired = None
            self._session.backend.clear()
            # Le lien reste ouvert : l'état redevient « connecté », pas « inactif ».
            self._session.state = State.CONNECTED
            return {"cleared": True}

    def _set_transport(self, params: dict[str, Any]) -> dict[str, Any]:
        """Choisit le lien (`usb`, `wifi`, `auto`). Prend effet à la connexion suivante."""
        from locspoof.protocol import set_transport, transport

        if "transport" in params:
            try:
                set_transport(str(params["transport"]))
            except ValueError as exc:
                raise ProtocolError(INVALID_PARAMS, str(exc)) from exc
            # Relecture immédiate : changer de lien doit montrer les appareils concernés
            # tout de suite, pas au prochain battement. C'est le sens du réglage.
            self._refresh_devices(force=True)
        return {"transport": transport(), "devices": self._devices}

    def _prepare_wireless(self, params: dict[str, Any]) -> dict[str, Any]:
        """Rétablit l'association Wi-Fi de macOS depuis une connexion USB."""
        from locspoof.protocol import prepare_wireless

        result = prepare_wireless(params.get("udid"))
        self._refresh_devices(force=True)
        return {**result, "devices": self._devices}

    def _diagnose_wireless(self, params: dict[str, Any]) -> dict[str, Any]:
        """Explique une invisibilité en sans-fil. Ne modifie rien."""
        from locspoof.protocol import diagnose_wireless

        return diagnose_wireless(params.get("udid"))

    # -- favoris et historique ---------------------------------------------------------

    def _add_favorite(self, params: dict[str, Any]) -> dict[str, Any]:
        lat, lon = _coordinates(params)
        favorite = self._store.add_favorite(str(params.get("name", "")), lat, lon)
        return {"id": favorite.id, "name": favorite.name, "lat": favorite.lat, "lon": favorite.lon}

    def _list_favorites(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"id": f.id, "name": f.name, "lat": f.lat, "lon": f.lon, "created_at": f.created_at}
            for f in self._store.list_favorites()
        ]

    def _delete_favorite(self, params: dict[str, Any]) -> dict[str, Any]:
        try:
            favorite_id = int(params["id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ProtocolError(INVALID_PARAMS, "paramètre 'id' entier requis") from exc
        return {"deleted": self._store.delete_favorite(favorite_id)}

    def _list_history(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        limit = int(params.get("limit", 50))
        return [
            {
                "id": h.id, "lat": h.lat, "lon": h.lon, "label": h.label,
                "started_at": h.started_at, "ended_at": h.ended_at,
                "duration_s": h.duration_s, "transport": h.transport,
                "asserts": h.asserts, "outages": h.outages,
            }
            for h in self._store.list_history(limit)
        ]

    def _clear_history(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"deleted": self._store.clear_history()}

    # -- joystick ----------------------------------------------------------------------

    NUDGE_MAX_M = 200.0
    """Plafond d'un pas de joystick.

    Un déplacement isolé plus grand serait une téléportation, que le §2.1 refuse à 25 m
    près en mode réaliste. La borne évite qu'un appui prolongé, ou une valeur envoyée par
    erreur, produise un saut invraisemblable.
    """

    def _nudge(self, params: dict[str, Any]) -> dict[str, Any]:
        """Déplace la position désirée d'un cap et d'une distance — le joystick (§5).

        Travaille sur l'état désiré de la session plutôt que d'imposer une position
        absolue : la source de vérité reste unique (§2.4), et une rupture de lien pendant
        le déplacement est réparée par le mécanisme existant.
        """
        import math

        try:
            heading = float(params["heading"])
            distance = float(params.get("distance_m", 5.0))
        except (KeyError, TypeError, ValueError) as exc:
            raise ProtocolError(INVALID_PARAMS, "'heading' (degrés) requis, 'distance_m' optionnel") from exc
        if not 0.0 < distance <= self.NUDGE_MAX_M:
            raise ProtocolError(
                INVALID_PARAMS, f"'distance_m' doit être dans ]0, {self.NUDGE_MAX_M:g}] m"
            )

        with self._lock:
            if self._session is None or self._session.desired is None:
                raise ProtocolError(DEVICE_ERROR, "aucune position simulée — poser un point d'abord")
            lat, lon = self._session.desired
            # Déplacement plan local : à l'échelle de quelques mètres, l'écart avec un
            # calcul géodésique exact est très en deçà de la précision d'un GPS réel.
            rad = math.radians(heading)
            lat += (distance * math.cos(rad)) / 111_320.0
            lon += (distance * math.sin(rad)) / (111_320.0 * max(1e-6, math.cos(math.radians(lat))))
            lat = max(-90.0, min(90.0, lat))
            lon = ((lon + 180.0) % 360.0) - 180.0

            self._session.desired = (lat, lon)
            self._session.tick()
            return {"lat": lat, "lon": lon}

    def _geocode(self, params: dict[str, Any]) -> dict[str, Any]:
        """Résout une adresse en coordonnées, sans toucher à la session en cours."""
        from locspoof.routing import Router, RoutingError

        query = str(params.get("query", "")).strip()
        if not query:
            raise ProtocolError(INVALID_PARAMS, "paramètre 'query' requis")

        try:
            place = Router(nominatim_url=_geocoder_url()).geocode(query)
        except RoutingError as exc:
            raise ProtocolError(DEVICE_ERROR, str(exc)) from exc
        return {"lat": place.lat, "lon": place.lon, "label": place.label, "source": _geocoder_url()}

    def _close_history(self) -> None:
        if self._history_id is None or self._session is None:
            return
        self._store.end_session(
            self._history_id, asserts=self._session.asserts, outages=len(self._session.outages)
        )
        self._history_id = None

    def _playback_payload(self) -> dict[str, Any]:
        playback = self._playback
        return {
            "state": playback.state.value,
            "elapsed_s": round(playback.elapsed_s, 1),
            "duration_s": round(playback.duration_s, 1),
            "progress": round(playback.progress, 4),
            "speed_factor": playback.speed_factor,
            "samples": len(playback.samples),
        }

    def _list_profiles(self, params: dict[str, Any]) -> dict[str, Any]:
        """Constantes cinématiques des profils, pour l'interface.

        Exposées plutôt que recopiées dans le JavaScript : le joystick doit se déplacer à
        la vitesse du profil choisi, et deux jeux de constantes finiraient par diverger de
        `data/profiles.yaml`, qui est censé faire autorité (§2.1) et se mettre à jour hors
        du binaire (§3.3).
        """
        from locspoof.motion.profiles import load_profiles

        return {
            name: {
                "v_cruise_mps": profile.v_cruise_mps,
                "v_max_mps": profile.v_max_mps,
                "micro_pauses": profile.micro_pauses,
            }
            for name, profile in load_profiles().items()
        }

    DISPLAY_POLYLINE_MAX = 1500
    """Plafond de points renvoyés pour l'affichage.

    La géométrie densifiée d'un trajet interurbain dépasse aisément 6 000 points, ce qui
    alourdit la réponse sans rien apporter à l'œil : à l'écran, un point tous les quelques
    mètres est indiscernable d'un point tous les dix. On décime pour l'affichage seulement
    — la simulation, elle, consomme la géométrie complète.
    """

    @classmethod
    def _display_polyline(cls, polyline: list[tuple[float, float]]) -> list[list[float]]:
        if len(polyline) <= cls.DISPLAY_POLYLINE_MAX:
            points = polyline
        else:
            stride = len(polyline) // cls.DISPLAY_POLYLINE_MAX + 1
            # Le dernier point est réintégré : sans lui le tracé s'arrêterait visiblement
            # avant l'arrivée.
            points = polyline[::stride] + [polyline[-1]]
        return [[lat, lon] for lat, lon in points]

    MAX_WAYPOINTS = 2000
    """Garde-fou sur un tracé manuel : au-delà, c'est un import déguisé, pas un tracé."""

    def _plan_waypoints(self, params: dict[str, Any]) -> dict[str, Any]:
        """Prépare un trajet à partir d'une polyligne fournie telle quelle.

        Sert au tracé manuel sur la carte et à l'import GPX : dans les deux cas le chemin
        est déjà connu, il n'y a aucun itinéraire à calculer. Ni géocodage ni moteur de
        routage ne sont sollicités — ce mode fonctionne donc hors ligne, contrairement à
        `plan_route`.

        Les points sont densifiés avant d'être passés à `motion` : un tracé cliqué à la
        main a des sommets espacés de plusieurs centaines de mètres, que le seuil
        anti-téléportation du §2.1 refuserait à juste titre.
        """
        import random

        from locspoof.motion.jitter import PRESETS, apply_jitter
        from locspoof.motion.profiles import load_profiles
        from locspoof.motion.route import TeleportRejected, generate_route
        from locspoof.routing import densify

        raw = params.get("waypoints") or []
        if not isinstance(raw, list) or len(raw) < 2:
            raise ProtocolError(INVALID_PARAMS, "'waypoints' : au moins deux points [lat, lon]")
        if len(raw) > self.MAX_WAYPOINTS:
            raise ProtocolError(INVALID_PARAMS, f"trop de points (maximum {self.MAX_WAYPOINTS})")

        points: list[tuple[float, float]] = []
        for item in raw:
            try:
                lat, lon = float(item[0]), float(item[1])
            except (TypeError, ValueError, IndexError) as exc:
                raise ProtocolError(INVALID_PARAMS, f"point invalide : {item!r}") from exc
            if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
                raise ProtocolError(INVALID_PARAMS, f"point hors bornes : {lat}, {lon}")
            points.append((lat, lon))

        profile_name = str(params.get("profile", "walk"))
        profiles = load_profiles()
        if profile_name not in profiles:
            raise ProtocolError(INVALID_PARAMS, f"profil inconnu : {profile_name}")

        dense = densify(points)
        rng = random.Random(params.get("seed"))
        try:
            samples = list(generate_route(dense, profiles[profile_name], rng=rng))
        except TeleportRejected as exc:  # pragma: no cover - densify doit l'empêcher
            raise ProtocolError(INVALID_PARAMS, str(exc)) from exc

        jitter = str(params.get("jitter", "off"))
        if jitter in PRESETS:
            samples = list(apply_jitter(samples, PRESETS[jitter], rng=rng))

        with self._lock:
            self._playback.load(samples)
        return {
            "samples": len(samples),
            "duration_s": round(samples[-1].t, 1) if samples else 0.0,
            "waypoints": len(dense),
            "profile": profile_name,
            "direct": True,
            "direct_reason": "tracé fourni tel quel, sans calcul d'itinéraire",
            "polyline": self._display_polyline(dense),
        }

    def _plan_route(self, params: dict[str, Any]) -> dict[str, Any]:
        """Prépare un trajet entre deux lieux, sans le jouer.

        Séparé de la lecture à dessein : calculer un itinéraire peut échouer (adresse
        inconnue, service absent) et prendre du temps. L'interface doit pouvoir présenter
        le résultat — durée, distance — avant que l'appareil ne bouge.
        """
        import random

        from locspoof.motion.jitter import PRESETS, apply_jitter
        from locspoof.motion.profiles import load_profiles
        from locspoof.motion.route import generate_route
        from locspoof.routing import Router, RoutingError, densify

        profile_name = str(params.get("profile", "walk"))
        profiles = load_profiles()
        if profile_name not in profiles:
            raise ProtocolError(INVALID_PARAMS, f"profil inconnu : {profile_name}")

        from locspoof.routing import RoutingUnavailableError

        router = Router(nominatim_url=_geocoder_url(), valhalla_url=_resolve_routing_url())
        try:
            origin = self._resolve(router, params.get("from"))
            destination = self._resolve(router, params.get("to"))
        except RoutingError as exc:
            raise ProtocolError(DEVICE_ERROR, str(exc)) from exc

        # Deux cas légitimes de tracé direct, à ne pas confondre :
        #  - `boat` n'a aucune contrainte de voirie (§2.1) : le routage routier n'a
        #    simplement pas de sens pour lui ;
        #  - le moteur de routage est absent, cas courant tant que Valhalla n'est pas
        #    déployé (cf. deploy/README.md).
        # Dans les deux cas on produit une ligne directe, mais on le **signale** dans la
        # réponse : un trajet qui traverse les immeubles en se faisant passer pour un
        # itinéraire routier serait bien pire qu'un refus.
        direct = profile_name == "boat"
        reason = "profil sans contrainte de voirie" if direct else ""
        if direct:
            polyline = densify([origin, destination])
        else:
            try:
                polyline = densify(router.route(origin, destination, profile_name))
            except RoutingUnavailableError as exc:
                direct = True
                reason = "moteur de routage indisponible — tracé direct, sans suivre les routes"
                logger.warning("routage indisponible (%s), repli sur un tracé direct", exc)
                polyline = densify([origin, destination])
            except RoutingError as exc:
                raise ProtocolError(DEVICE_ERROR, str(exc)) from exc
            except ValueError as exc:
                raise ProtocolError(INVALID_PARAMS, str(exc)) from exc

        rng = random.Random(params.get("seed"))
        samples = list(generate_route(polyline, profiles[profile_name], rng=rng))
        jitter = str(params.get("jitter", "off"))
        if jitter in PRESETS:
            samples = list(apply_jitter(samples, PRESETS[jitter], rng=rng))

        with self._lock:
            self._playback.load(samples)
        return {
            "samples": len(samples),
            "duration_s": round(samples[-1].t, 1) if samples else 0.0,
            "waypoints": len(polyline),
            "profile": profile_name,
            "direct": direct,
            "direct_reason": reason,
            # Géométrie renvoyée pour que l'interface trace l'itinéraire *réel*, et non une
            # ligne entre le départ et l'arrivée : c'est la seule preuve visible que le
            # trajet suit bien les routes.
            "polyline": self._display_polyline(polyline),
        }

    @staticmethod
    def _resolve(router: Any, value: Any) -> tuple[float, float]:
        """Accepte « lat,lon » ou une adresse — un point sans adresse reste utilisable."""
        text = str(value or "").strip()
        if not text:
            raise ProtocolError(INVALID_PARAMS, "départ et arrivée requis")
        parts = text.split(",")
        if len(parts) == 2:
            try:
                return (float(parts[0]), float(parts[1]))
            except ValueError:
                pass
        place = router.geocode(text)
        return (place.lat, place.lon)

    def _play(self, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self._session is None:
                raise ProtocolError(DEVICE_ERROR, "aucune session ouverte — appeler connect d'abord")
            factor = params.get("speed_factor")
            try:
                self._playback.play(float(factor) if factor is not None else None)
            except ValueError as exc:
                raise ProtocolError(INVALID_PARAMS, str(exc)) from exc
            return self._playback_payload()

    def _pause(self, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._playback.pause()
            return self._playback_payload()

    def _stop_route(self, params: dict[str, Any]) -> dict[str, Any]:
        """Arrête la lecture sans rendre la position réelle.

        La position reste là où le trajet s'est interrompu : rendre le réel est une action
        distincte et explicite (`clear`), qu'un simple arrêt de lecture ne doit pas
        déclencher à l'insu de l'utilisateur.
        """
        with self._lock:
            self._playback.stop()
            return self._playback_payload()

    def _disconnect(self, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self._session is None:
                return {"disconnected": False}
            self._close_history()
            self._session.stop()
            self._session = None
            self._keep_awake.stop()
            return {"disconnected": True}


def _transport_preference() -> str:
    """Lu paresseusement : importer `protocol` charge pymobiledevice3, inutile tant que
    personne ne demande le statut."""
    from locspoof.protocol import transport

    return transport()


def _geocoder_url() -> str:
    """URL du géocodeur, configurable par `LOCSPOOF_NOMINATIM_URL`.

    Défaut : l'instance publique d'OpenStreetMap. **Une recherche d'adresse quitte donc la
    machine**, ce qui est la seule entorse à la promesse du §4 (« aucune position ne quitte
    la machine ») — d'où son affichage explicite dans l'interface plutôt qu'un envoi
    silencieux. Pointer cette variable sur un Nominatim auto-hébergé (cf. deploy/) rétablit
    la promesse intégralement.
    """
    return os.environ.get("LOCSPOOF_NOMINATIM_URL", "https://nominatim.openstreetmap.org")


def _device_payload(device: Any) -> dict[str, Any] | None:
    if device is None:
        return None
    return {
        "udid": device.udid,
        "name": device.name,
        "product_type": device.product_type,
        "product_version": device.product_version,
        # Lien réellement emprunté, à distinguer de la préférence : l'utilisateur doit
        # voir par quoi il est connecté, pas ce qui était autorisé.
        "link": getattr(device, "transport", "USB"),
    }


def _coordinates(params: dict[str, Any]) -> tuple[float, float]:
    try:
        lat = float(params["lat"])
        lon = float(params["lon"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ProtocolError(INVALID_PARAMS, "paramètres 'lat' et 'lon' numériques requis") from exc
    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
        raise ProtocolError(INVALID_PARAMS, f"coordonnées hors bornes : {lat}, {lon}")
    return lat, lon


def serve(socket_path: Path = DEFAULT_SOCKET_PATH) -> None:
    """Démarre un serveur adossé au vrai backend et bloque jusqu'à interruption."""
    from locspoof.protocol import Pmd3Backend

    with RpcServer(backend_factory=Pmd3Backend, socket_path=socket_path) as server:
        server.serve_forever()
