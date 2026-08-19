"""Implémentation réelle de `LocationBackend`, via `pymobiledevice3`.

Chemin complet, tel qu'il est parcouru à chaque `connect()` :

    usbmux  →  lockdown (pairing)  →  DDI monté  →  tunnel RSD  →  DVT  →  LocationSimulation

Trois points structurants pour iOS 17+ :

1. **Le montage du DDI passe par lockdown**, pas par le tunnel : le service `mobile_image_
   mounter` est un service lockdown classique. Il faut donc monter *avant* d'ouvrir le
   tunnel (le DDI est ce qui rend le service DVT disponible du tout — cause C5).
2. **Le canal DVT passe par un tunnel RSD**, obligatoire depuis iOS 17. On utilise le
   tunnel *userspace* de pymobiledevice3 (pile TCP en pur Python) plutôt que le tunnel
   noyau `utun` : il ne demande **aucun privilège root**. C'est la mitigation directe du
   risque R2 du cahier des charges — pas de helper privilégié à signer pour la V1.
   Contrepartie : iOS 17.0–17.3 n'a pas `CoreDeviceProxy` et n'est pas joignable ainsi ;
   ces versions demandent `tunneld` en root. Voir `TUNNEL_MIN_VERSION` plus bas.
3. **La session reste ouverte** pour toute la durée de la simulation. Le canal DVT ferme la
   simulation dès que la connexion qui l'a ouverte se ferme (cause C1) : c'est *le* point
   où les outils concurrents échouent, et la raison pour laquelle cette classe garde
   tunnel, connexion DTX et canal vivants dans un `AsyncExitStack` au lieu de faire un
   aller-retour par appel.
"""

from __future__ import annotations

import logging
import os
import threading
from contextlib import AsyncExitStack
from typing import Any

from packaging.version import Version
from pymobiledevice3 import usbmux
from pymobiledevice3.exceptions import (
    AlreadyMountedError,
    DeviceHasPasscodeSetError,
    DeveloperModeIsNotEnabledError,
    DeviceNotFoundError as Pmd3DeviceNotFoundError,
    NoDeviceConnectedError,
    NotPairedError,
    NotTrustedError,
    PasscodeRequiredError,
    PasswordRequiredError,
    PyMobileDevice3Exception,
    UserDeniedPairingError,
)
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.amfi import AmfiService
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation
from pymobiledevice3.services.mobile_image_mounter import auto_mount

from locspoof.backend import (
    DeviceInfo,
    DeviceNotFoundError,
    DeveloperDiskImageError,
    DeviceNotTrustedError,
    LocationBackendError,
    SimulationLostError,
)
from locspoof.protocol._loop import AsyncLoopThread

logger = logging.getLogger(__name__)

MIN_IOS_VERSION = Version("17.0")
"""Plancher produit (D1.3). En dessous, on refuse explicitement au lieu de dégrader."""

TUNNEL_MIN_VERSION = Version("17.4")
"""Plancher du tunnel sans privilèges.

iOS 17.4 a introduit `CoreDeviceProxy` sur lockdown, qui permet d'établir le tunnel RSD
depuis un processus utilisateur ordinaire. En 17.0–17.3, le seul chemin est le tunnel noyau
(root) : on le détecte et on le dit clairement plutôt que d'échouer sur une trace asyncio.
"""

CONNECT_TIMEOUT_S = 180.0
"""Marge pour le premier montage de DDI, mesurée sur iPhone 14 / iOS 26.6 : image
personnalisée de ~15 Mo à télécharger une fois, puis ticket de signature auprès des
serveurs d'Apple (~1,5 s). Les lancements suivants réutilisent le cache local et sont quasi
instantanés.

Ce timeout est un filet, pas un mode de fonctionnement : les causes d'échec courantes (mode
développeur désactivé, appareil verrouillé) sont détectées et signalées en moins d'une
seconde, avant d'arriver ici."""

CALL_TIMEOUT_S = 10.0

TRANSPORT_USB = "usb"
TRANSPORT_WIFI = "wifi"
TRANSPORT_AUTO = "auto"
TRANSPORTS = (TRANSPORT_USB, TRANSPORT_WIFI, TRANSPORT_AUTO)

ALLOW_NETWORK_ENV = "LOCSPOOF_ALLOW_WIFI"
"""Autorise les appareils joints en Wi-Fi, en plus de l'USB.

**Expérimental, et hors périmètre V1** : le cahier des charges (§1.3) place le sans-fil en
V1.1, conditionné à P1 (8 h de tenue) validé en USB. Ce drapeau ne franchit pas ce jalon,
il rend seulement l'essai possible sans toucher au chemin USB validé.

Ce qui reste à démontrer n'est pas la connexion — usbmux expose les appareils réseau de la
même façon — mais la **tenue du canal DVT** sur un lien Wi-Fi : latence, coupures, mise en
veille de la radio de l'iPhone. C'est le genre de chose qui se mesure, pas qui se raisonne.

Prérequis côté machine : l'iPhone doit avoir été branché une fois et l'option « Afficher
cet iPhone quand il est en Wi-Fi » cochée dans le Finder.
"""


def _describe(exc: BaseException) -> str:
    """Message lisible d'une exception, même quand elle n'en porte aucun.

    Nombre d'exceptions de `pymobiledevice3` sont levées sans argument : `str(exc)` rend
    alors une chaîne vide, et le message d'erreur se réduit à « … impossible : » suivi de
    rien. On retombe sur le nom de la classe, qui reste plus informatif que le vide.
    """
    return str(exc) or type(exc).__name__


_transport = TRANSPORT_USB if os.environ.get("LOCSPOOF_USB_ONLY") else TRANSPORT_AUTO
"""Préférence de lien. **`auto` par défaut** : USB s'il est branché, Wi-Fi sinon.

Défaut délibérément permissif : si la machine voit l'appareil par un moyen quelconque, il
doit être connectable. Restreindre à l'USB par défaut donnait un « aucun iPhone détecté »
alors que le téléphone était parfaitement joignable — un mensonge du point de vue de
l'utilisateur. `LOCSPOOF_USB_ONLY` rétablit l'ancien comportement pour qui veut s'assurer
de ne jamais passer par le réseau.

Une *préférence* à trois valeurs plutôt qu'un booléen « autoriser le réseau » : ce dernier
décrivait une permission, pas une intention, et laissait l'utilisateur sans moyen de savoir
ni de choisir par quoi il se connectait quand les deux liens étaient disponibles.

Réglable à chaud : l'application est censée être autonome, et exiger un terminal avec une
variable d'environnement pour changer de transport contredirait cette promesse.
"""


def transport() -> str:
    return _transport


def set_transport(value: str) -> None:
    """Choisit le lien : `usb`, `wifi`, ou `auto` (USB s'il est là, sinon Wi-Fi).

    Sans effet sur une session ouverte : le lien est choisi à la connexion. Il faut se
    reconnecter pour que le changement s'applique — ce que l'interface indique plutôt que
    de laisser croire à un basculement instantané.
    """
    global _transport
    if value not in TRANSPORTS:
        raise ValueError(f"transport inconnu : {value!r} (attendu {', '.join(TRANSPORTS)})")
    _transport = value


def list_devices() -> list[DeviceInfo]:
    """Liste les appareils iOS branchés en USB, avec leur version d'iOS.

    usbmux ne connaît ni le nom ni la version : il faut ouvrir un lockdown par appareil.
    On le fait sans appairer (`autopair=False`) — lister n'est pas une raison d'afficher
    une demande de confiance sur tous les téléphones branchés.
    """
    loop = AsyncLoopThread(name="locspoof-list")
    try:
        return loop.run(_list_devices(), timeout=30.0)
    finally:
        loop.close()


async def _candidate_devices(udid: str | None = None) -> list[Any]:
    """Appareils compatibles avec la préférence de lien, USB d'abord.

    Sélectionner nous-mêmes, au lieu de laisser usbmux choisir, est ce qui permet de
    *rapporter* le lien emprunté : le client lockdown, lui, ne l'expose pas. C'est aussi ce
    qui rend le choix « auto » explicite — USB s'il est présent, Wi-Fi sinon — plutôt que
    dépendant de l'ordre de la liste.
    """
    devices = await usbmux.list_devices()
    if udid is not None:
        devices = [d for d in devices if d.matches_udid(udid)]
    if _transport == TRANSPORT_USB:
        return [d for d in devices if d.is_usb]
    if _transport == TRANSPORT_WIFI:
        return [d for d in devices if d.is_network]
    return sorted(devices, key=lambda d: 0 if d.is_usb else 1)


_LINK_SUFFIX = {
    TRANSPORT_USB: " en USB",
    TRANSPORT_WIFI: " en Wi-Fi",
    TRANSPORT_AUTO: "",
}
"""Le message doit nommer le lien réellement cherché : dire « aucun appareil USB » alors
qu'on accepte aussi le Wi-Fi envoie l'utilisateur chercher un câble pour rien."""


def _transport_label(device: Any) -> str:
    return "USB" if device.is_usb else "Wi-Fi"


_probe_loop: AsyncLoopThread | None = None
_probe_lock = threading.Lock()


def present_udids() -> set[str]:
    """UDID des appareils joignables, sans ouvrir la moindre connexion lockdown.

    C'est la sonde de présence : un simple aller-retour avec usbmuxd, assez léger pour
    tourner à chaque battement. Lire le nom et la version d'un appareil, à l'inverse, exige
    un lockdown par appareil — on ne le fait donc que lorsque cet ensemble change.

    La boucle asyncio est **persistante**. En créer une par appel revenait à démarrer un
    thread et une boucle d'événements chaque seconde : assez lourd pour affamer le
    battement qui doit, lui, réaffirmer la position. Le coût est passé inaperçu jusqu'à ce
    qu'un test de cadence le révèle.
    """
    global _probe_loop
    with _probe_lock:
        if _probe_loop is None:
            _probe_loop = AsyncLoopThread(name="locspoof-probe")
        return _probe_loop.run(_present_udids(), timeout=10.0)


async def _present_udids() -> set[str]:
    return {device.serial for device in await _candidate_devices()}


async def _list_devices() -> list[DeviceInfo]:
    devices = await _candidate_devices()
    found: list[DeviceInfo] = []
    # Un même appareil joignable en USB *et* en Wi-Fi apparaît deux fois dans usbmux, une
    # entrée par transport. L'utilisateur, lui, n'a qu'un téléphone : on ne le liste qu'une
    # fois. L'UDID est le bon discriminant — le `serial` d'usbmux diffère selon le lien.
    seen: set[str] = set()
    for device in devices:
        lockdown = None
        try:
            lockdown = await create_using_usbmux(
                serial=device.serial, connection_type=device.connection_type, autopair=False
            )
            info = _device_info(lockdown, _transport_label(device))
            if info.udid in seen:
                continue
            seen.add(info.udid)
            found.append(info)
        except PyMobileDevice3Exception as exc:
            logger.warning("appareil %s illisible (%s)", device.serial, exc)
        finally:
            if lockdown is not None:
                await lockdown.close()
    return found


def _device_info(lockdown: Any, transport_label: str = "USB") -> DeviceInfo:
    return DeviceInfo(
        udid=lockdown.identifier,
        name=lockdown.display_name or lockdown.product_type,
        product_type=lockdown.product_type,
        product_version=lockdown.product_version,
        transport=transport_label,
    )


def reveal_developer_mode(udid: str | None = None) -> None:
    """Fait apparaître l'entrée « Mode développeur » dans les Réglages de l'appareil.

    Sur un iPhone qui n'a jamais été utilisé pour du développement, cette entrée est
    **invisible** dans Réglages → Confidentialité et sécurité. Elle n'apparaît qu'après
    qu'un hôte a demandé au service AMFI de la révéler — ce que fait Xcode silencieusement,
    et ce que fait cette fonction.

    Opération inoffensive et réversible : elle ne fait que créer un fichier témoin qui rend
    un menu visible. Elle n'active rien, ne redémarre rien.
    """
    loop = AsyncLoopThread(name="locspoof-amfi")
    try:
        loop.run(_reveal_developer_mode(udid), timeout=30.0)
    finally:
        loop.close()


async def _reveal_developer_mode(udid: str | None) -> None:
    lockdown = await create_using_usbmux(serial=udid, connection_type=_connection_type(), autopair=True)
    try:
        await AmfiService(lockdown).reveal_developer_mode_option_in_ui()
    finally:
        await lockdown.close()


def prepare_wireless(udid: str | None = None) -> dict[str, Any]:
    """Rétablit l'association Wi-Fi de macOS. Exige l'appareil branché en USB.

    **Pourquoi c'est nécessaire** : macOS reconnaît un iPhone sur le réseau en comparant
    l'adresse annoncée en Bonjour à celle mémorisée dans le pairing. Deux situations la
    désynchronisent, et alors l'appareil devient invisible en sans-fil alors qu'il est bel
    et bien là :

    - l'iPhone annonce une **adresse Wi-Fi privée** (option d'iOS, activée par défaut),
      qui n'est pas son adresse matérielle ;
    - l'association a simplement expiré.

    Mesuré sur iPhone 14 / iOS 26.6 : adresse matérielle `30:3b:…`, adresse annoncée
    `9a:c6:…` — aucune correspondance possible. Après passage de l'option sur « Désactivé »,
    l'annonce redevient correcte, mais macOS conserve l'ancienne association : elle ne se
    reforme pas d'elle-même. Un cycle désactivation/réactivation de la synchro Wi-Fi la
    force, et l'appareil réapparaît en quelques secondes.

    Ce cycle est la seule partie automatisable : le réglage d'adresse privée, lui, ne se
    change que sur l'appareil.
    """
    loop = AsyncLoopThread(name="locspoof-wifi")
    try:
        return loop.run(_prepare_wireless(udid), timeout=60.0)
    finally:
        loop.close()


async def _prepare_wireless(udid: str | None) -> dict[str, Any]:
    import asyncio

    usb = [d for d in await _candidate_devices(udid) if d.is_usb]
    if not usb:
        raise DeviceNotFoundError(
            "brancher l’iPhone en USB : l’association sans-fil ne peut être rétablie que "
            "depuis une connexion filaire."
        )
    lockdown = await create_using_usbmux(serial=usb[0].serial, connection_type="USB", autopair=True)
    try:
        # Cycle plutôt que simple activation : si l'option est déjà à True mais que
        # l'association pointe sur une ancienne adresse, l'activer une fois de plus ne
        # change rien. C'est la bascule qui la fait reconstruire.
        await lockdown.set_enable_wifi_connections(False)
        await asyncio.sleep(2)
        await lockdown.set_enable_wifi_connections(True)
        await asyncio.sleep(2)
        hardware_mac = lockdown.wifi_mac_address
        enabled = await lockdown.get_enable_wifi_connections()
    finally:
        await lockdown.close()
    return {"enabled": bool(enabled), "wifi_mac": hardware_mac}


def diagnose_wireless(udid: str | None = None) -> dict[str, Any]:
    """Explique pourquoi un iPhone présent sur le réseau reste invisible en sans-fil.

    macOS associe un appareil réseau en comparant l'adresse annoncée en Bonjour à l'adresse
    Wi-Fi **matérielle** mémorisée dans le pairing. iOS annonce par défaut une *adresse
    privée*, aléatoire et propre à chaque réseau : les deux ne correspondent pas, et
    l'appareil devient introuvable alors qu'il est là.

    Sans ce diagnostic, la panne est indiscernable d'un problème de réseau — c'est ce qui
    a coûté le plus de temps à identifier. Le comparatif le nomme en une ligne.

    Nécessite une connexion (USB ou Wi-Fi) pour lire l'adresse matérielle ; ne modifie rien.
    """
    loop = AsyncLoopThread(name="locspoof-diag")
    try:
        return loop.run(_diagnose_wireless(udid), timeout=30.0)
    finally:
        loop.close()


def _announced_macs(timeout: float = 5.0) -> list[str]:
    """Adresses MAC annoncées sur le réseau par des appareils iOS.

    Via `dns-sd`, l'outil mDNS du système. La sonde Bonjour de `pymobiledevice3` a été
    essayée d'abord : elle ne remonte rien ici alors que `dns-sd` voit bel et bien les
    annonces — probablement une question de liaison d'interface. Plutôt que de déboguer une
    pile mDNS tierce pour un diagnostic accessoire, on s'appuie sur l'outil du système.

    Limite assumée : `dns-sd` est propre à macOS. Ailleurs, le diagnostic se déclare
    simplement indisponible — il éclaire une panne, il ne conditionne aucune fonction.
    """
    import subprocess

    try:
        proc = subprocess.Popen(
            ["dns-sd", "-B", "_apple-mobdev2._tcp", "local"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )
    except (FileNotFoundError, OSError):
        return []
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
    finally:
        if proc.poll() is None:
            proc.kill()

    macs: list[str] = []
    for line in out.splitlines():
        if " Add " not in line:
            continue
        head = line.split()[-1].split("@", 1)[0].strip().lower()
        if head.count(":") == 5 and head not in macs:
            macs.append(head)
    return macs


async def _diagnose_wireless(udid: str | None) -> dict[str, Any]:
    import asyncio

    announced = await asyncio.to_thread(_announced_macs)
    candidates = await _candidate_devices(udid)
    if not candidates:
        # Cas le plus déroutant, et le plus fréquent : l'iPhone s'annonce bel et bien sur
        # le réseau, mais macOS n'en fait pas un appareil utilisable. Sans ce message,
        # l'utilisateur voit « aucun appareil » alors que son téléphone est allumé,
        # déverrouillé et sur le bon réseau — indiscernable d'une panne de sa part.
        if announced:
            return {
                "hardware_mac": "",
                "announced_macs": announced,
                "private_address": False,
                "association_lost": True,
                "verdict": (
                    "Un iPhone s’annonce sur le réseau, mais macOS ne l’associe pas. "
                    "Brancher le câble une fois et utiliser « Réparer le sans-fil » : "
                    "l’association ne peut être rétablie que depuis une connexion filaire."
                ),
            }
        raise DeviceNotFoundError(
            "aucun appareil joignable, et aucune annonce sur le réseau : vérifier que "
            "l’iPhone est allumé, déverrouillé et sur le même réseau Wi-Fi."
        )

    lockdown = await create_using_usbmux(
        serial=candidates[0].serial, connection_type=candidates[0].connection_type, autopair=True
    )
    try:
        hardware_mac = (lockdown.wifi_mac_address or "").lower()
    finally:
        await lockdown.close()

    private = bool(announced) and hardware_mac not in announced
    return {
        "hardware_mac": hardware_mac,
        "announced_macs": announced,
        "private_address": private,
        "association_lost": False,
        "verdict": (
            "L’iPhone annonce une adresse Wi-Fi privée, différente de son adresse "
            "matérielle : macOS ne peut pas le reconnaître sur le réseau."
            if private
            else "Adresse annoncée conforme."
            if announced
            else "Aucune annonce détectée sur le réseau — iPhone endormi ou réseau différent."
        ),
    }


def enable_developer_mode(udid: str | None = None) -> None:
    """Active le mode développeur de bout en bout. **Redémarre l'appareil.**

    Enchaîne les trois actions AMFI (révéler, activer, confirmer après redémarrage) et
    attend la réapparition de l'appareil sur usbmux.

    **Limite dure, à connaître avant de bâtir une promesse produit dessus** : Apple refuse
    cette activation si l'appareil a un code de déverrouillage — c'est-à-dire sur la quasi-
    totalité des téléphones réels. Dans ce cas on lève une erreur explicite plutôt que de
    laisser l'utilisateur devant un échec opaque ; il ne reste que le chemin manuel.
    """
    loop = AsyncLoopThread(name="locspoof-amfi")
    try:
        loop.run(_enable_developer_mode(udid), timeout=300.0)
    finally:
        loop.close()


async def _enable_developer_mode(udid: str | None) -> None:
    lockdown = await create_using_usbmux(serial=udid, connection_type=_connection_type(), autopair=True)
    amfi = AmfiService(lockdown)
    try:
        await amfi.reveal_developer_mode_option_in_ui()
        await amfi.enable_developer_mode()
    except DeviceHasPasscodeSetError as exc:
        raise DeveloperDiskImageError(
            "Apple refuse l’activation automatique du mode développeur sur un appareil "
            "protégé par un code.\n"
            "Deux options :\n"
            "  • activer à la main : Réglages → Confidentialité et sécurité → Mode "
            "développeur (l’entrée vient d’être rendue visible) ;\n"
            "  • ou retirer temporairement le code, relancer cette commande, puis le remettre."
        ) from exc
    except PyMobileDevice3Exception as exc:
        raise DeveloperDiskImageError(f"activation du mode développeur impossible : {exc}") from exc
    finally:
        await lockdown.close()


class Pmd3Backend:
    """`LocationBackend` réel. Synchrone vu de l'extérieur, asyncio à l'intérieur.

    Non réentrant et mono-appareil : la pile réseau userspace de pymobiledevice3 est un
    singleton de processus, donc **un tunnel par processus**. C'est cohérent avec le
    périmètre V1 (un seul appareil à la fois, §1.3) ; le multi-appareils demanderait un
    processus par appareil, pas un refactoring de cette classe.
    """

    def __init__(self) -> None:
        self._loop: AsyncLoopThread | None = None
        self._stack: AsyncExitStack | None = None
        self._simulation: LocationSimulation | None = None
        self._dvt: DvtProvider | None = None
        self._device: DeviceInfo | None = None
        self._closed = False

    # -- contrat LocationBackend -------------------------------------------------------

    def connect(self, udid: str | None = None) -> DeviceInfo:
        self._loop = AsyncLoopThread()
        self._closed = False
        try:
            self._device = self._loop.run(self._connect(udid), timeout=CONNECT_TIMEOUT_S)
        except TimeoutError as exc:
            self.close()
            raise LocationBackendError(
                f"connexion trop longue (> {CONNECT_TIMEOUT_S:.0f} s) — vérifier la "
                "connexion réseau (le montage du DDI contacte les serveurs Apple) et que "
                "l'appareil n'attend pas une confirmation à l'écran."
            ) from exc
        except BaseException:
            self.close()
            raise
        return self._device

    def set_location(self, lat: float, lon: float) -> None:
        if self._simulation is None or self._loop is None:
            raise SimulationLostError("session non ouverte")
        try:
            self._loop.run(self._simulation.set(lat, lon), timeout=CALL_TIMEOUT_S)
        except PyMobileDevice3Exception as exc:
            raise SimulationLostError(f"injection de position refusée : {exc}") from exc
        except (OSError, TimeoutError) as exc:
            raise SimulationLostError(f"canal DVT perdu : {exc}") from exc

    def clear(self) -> None:
        if self._simulation is None or self._loop is None:
            raise SimulationLostError("session non ouverte")
        try:
            self._loop.run(self._simulation.clear(), timeout=CALL_TIMEOUT_S)
        except (PyMobileDevice3Exception, OSError, TimeoutError) as exc:
            raise SimulationLostError(f"clear() a échoué : {exc}") from exc

    def is_alive(self) -> bool:
        """Ne lève jamais : c'est un prédicat de boucle de surveillance, pas une commande.

        Vérifie l'état de la connexion DTX plutôt que de sonder l'appareil : un aller-retour
        réseau à 1 Hz alourdirait le battement sans rien apprendre de plus. Une rupture non
        encore observée ici sera de toute façon vue au `set_location` suivant, qui lève
        `SimulationLostError` — le battement répare dans les deux cas.
        """
        if self._closed or self._simulation is None or self._dvt is None:
            return False
        try:
            dtx = self._dvt.dtx
            return dtx is not None and not getattr(dtx, "_closed", False)
        except Exception:  # noqa: BLE001 — prédicat, jamais une source d'erreur
            return False

    def close(self) -> None:
        """Idempotent, ne lève jamais. Appelée aussi sur le chemin d'erreur de `connect`."""
        if self._loop is not None:
            if self._stack is not None:
                try:
                    self._loop.run(self._stack.aclose(), timeout=CALL_TIMEOUT_S)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("fermeture partielle de la session : %s", exc)
            self._loop.close()
        self._loop = None
        self._stack = None
        self._simulation = None
        self._dvt = None
        self._closed = True

    # -- interne, côté asyncio ---------------------------------------------------------

    async def _connect(self, udid: str | None) -> DeviceInfo:
        stack = AsyncExitStack()
        self._stack = stack

        lockdown = await self._open_lockdown(udid)
        stack.push_async_callback(lockdown.close)
        info = _device_info(lockdown, getattr(self, "_transport_label", "USB"))
        self._check_version(info)

        await self._ensure_ddi(lockdown, info)

        # Le tunnel doit être établi APRÈS le montage du DDI : c'est le DDI qui fait
        # apparaître `com.apple.instruments.dtservicehub` du côté RSD.
        rsd = await self._open_tunnel(stack, info)

        self._dvt = await stack.enter_async_context(DvtProvider(rsd))
        self._simulation = await stack.enter_async_context(LocationSimulation(self._dvt))
        logger.info("session de simulation ouverte sur %s", info)
        return info

    async def _open_lockdown(self, udid: str | None) -> Any:
        try:
            candidates = await _candidate_devices(udid)
            if not candidates:
                raise Pmd3DeviceNotFoundError()
            chosen = candidates[0]
            self._transport_label = _transport_label(chosen)
            return await create_using_usbmux(
                serial=chosen.serial, connection_type=chosen.connection_type, autopair=True
            )
        except (Pmd3DeviceNotFoundError, NoDeviceConnectedError) as exc:
            raise DeviceNotFoundError(
                f"aucun appareil joignable{_LINK_SUFFIX[_transport]}"
                f"{f' avec l’UDID {udid}' if udid else ''}. "
                "Vérifier : appareil déverrouillé, câble data (beaucoup de câbles ne font que "
                "la charge), ou — en sans-fil — iPhone réveillé et sur le même réseau."
            ) from exc
        except (NotTrustedError, NotPairedError, UserDeniedPairingError) as exc:
            raise DeviceNotTrustedError(
                "appareil non appairé. Le déverrouiller et accepter « Faire confiance à cet ordinateur »."
            ) from exc
        except (PasscodeRequiredError, PasswordRequiredError) as exc:
            raise DeviceNotTrustedError(
                "l’appareil est verrouillé. Le déverrouiller avec son code, puis relancer la commande."
            ) from exc
        except PyMobileDevice3Exception as exc:
            raise LocationBackendError(f"connexion lockdown impossible : {_describe(exc)}") from exc

    @staticmethod
    def _check_version(info: DeviceInfo) -> None:
        version = Version(info.product_version)
        if version < MIN_IOS_VERSION:
            raise LocationBackendError(
                f"iOS {info.product_version} non pris en charge — plancher produit iOS {MIN_IOS_VERSION} (D1.3)."
            )
        if version < TUNNEL_MIN_VERSION:
            raise LocationBackendError(
                f"iOS {info.product_version} : le tunnel sans privilèges demande iOS {TUNNEL_MIN_VERSION}+. "
                "Sur 17.0–17.3, il faut un tunnel noyau lancé en root "
                "(`sudo pymobiledevice3 remote tunneld`) — non pris en charge par ce POC."
            )

    async def _ensure_ddi(self, lockdown: Any, info: DeviceInfo) -> None:
        """Monte le DDI si besoin (cause C5). Sans lui, aucun service DVT n'existe.

        Le mode développeur est vérifié **par lockdown**, et pas en interrogeant le service
        `mobile_image_mounter` : mesuré sur iPhone 14 / iOS 26.6, ouvrir une session de ce
        service (ne serait-ce que pour un `is_image_mounted`) fait **bloquer indéfiniment**
        le montage qui suit sur la même connexion lockdown. Le service ne tolère
        manifestement qu'une session à la fois, et la seconde attend sans jamais expirer.

        D'où la règle ici : **une seule session `mobile_image_mounter` par connexion**, et
        toute pré-vérification passe par lockdown, qui lui répond instantanément. C'est
        aussi ce qui transforme un cas très courant (mode développeur jamais activé) en
        message actionnable immédiat au lieu d'un gel de plusieurs minutes.
        """
        if not await lockdown.get_developer_mode_status():
            # On rend le menu visible AVANT de demander à l'utilisateur d'y aller : sur un
            # iPhone neuf, l'entrée « Mode développeur » n'existe tout simplement pas dans
            # les Réglages, et lui demander de la trouver est une impasse. L'opération est
            # inoffensive (elle ne fait qu'afficher un menu), donc elle n'a pas à être
            # demandée : c'est de la friction gratuite.
            revealed = True
            try:
                await AmfiService(lockdown).reveal_developer_mode_option_in_ui()
            except PyMobileDevice3Exception as exc:
                revealed = False
                logger.debug("révélation du menu Mode développeur impossible : %s", exc)

            raise DeveloperDiskImageError(
                "Mode développeur désactivé sur l’appareil.\n"
                + (
                    "  → L’entrée vient d’être rendue visible dans les Réglages.\n"
                    if revealed
                    else ""
                )
                + "  1. Sur l’iPhone : Réglages → Confidentialité et sécurité → Mode développeur → activer.\n"
                "  2. Redémarrer l’iPhone, puis confirmer « Activer » après le redémarrage.\n"
                "  3. Relancer cette commande.\n"
                "Alternative automatique (redémarre l’appareil, refusée par Apple si un code "
                "de déverrouillage est défini) : `locspoof enable-devmode`."
            )

        logger.info("montage du DDI pour iOS %s (peut prendre un moment au premier lancement)", info.product_version)
        try:
            await auto_mount(lockdown)
        except AlreadyMountedError:
            logger.debug("DDI déjà monté")
        except DeveloperModeIsNotEnabledError as exc:
            # Filet de sécurité : le mode a pu être désactivé entre la vérification et ici.
            raise DeveloperDiskImageError(
                "Mode développeur désactivé sur l’appareil (Réglages → Confidentialité et sécurité)."
            ) from exc
        except PyMobileDevice3Exception as exc:
            raise DeveloperDiskImageError(f"montage du DDI impossible : {exc}") from exc

    async def _open_tunnel(self, stack: AsyncExitStack, info: DeviceInfo) -> Any:
        # Import tardif : la pile TCP userspace (pmd-pytcp) est coûteuse à importer, et
        # `list_devices` n'en a pas besoin.
        from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel

        tunnel = UserspaceRsdTunnel(serial=info.udid, autopair=True)
        try:
            return await stack.enter_async_context(tunnel)
        except PyMobileDevice3Exception as exc:
            raise LocationBackendError(f"tunnel RSD impossible à établir : {exc}") from exc


__all__ = [
    "Pmd3Backend",
    "transport",
    "set_transport",
    "present_udids",
    "prepare_wireless",
    "diagnose_wireless",
    "TRANSPORTS",
    "list_devices",
    "reveal_developer_mode",
    "enable_developer_mode",
    "MIN_IOS_VERSION",
    "TUNNEL_MIN_VERSION",
]
