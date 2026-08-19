"""CLI Phase 0 — le livrable « POC protocole » du cahier des charges §5.

    locspoof devices                                  liste les appareils USB
    locspoof mount-ddi                                monte l'image disque développeur
    locspoof set --lat .. --lon .. --hold 30m         fixe une position et la tient
    locspoof clear                                    rend la position réelle
    locspoof selftest                                 valide la logique sans appareil

`set` reste au premier plan pendant tout le maintien : la simulation est liée à la session
ouverte (cause C1). Fermer le processus rend la position réelle — c'est le comportement
attendu, pas un bug. Le passage en arrière-plan est le sujet de la Phase 1bis (`locspoofd`).
"""

from __future__ import annotations

import logging
import re
import signal
import sys
import time
from pathlib import Path
from types import FrameType

import click

from locspoof import __version__
from locspoof.backend import LocationBackendError
from locspoof.fakes import FakeBackend
from locspoof.session import HoldSession, State

DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([smh]?)$", re.IGNORECASE)
_UNIT_SECONDS = {"": 1, "s": 1, "m": 60, "h": 3600}


def parse_duration(text: str) -> float:
    """« 30m », « 90s », « 8h », « 45 » (secondes) → secondes."""
    match = DURATION_RE.match(text.strip())
    if match is None:
        raise ValueError(f"durée invalide : {text!r} (attendu : 30s, 30m, 8h)")
    value, unit = match.groups()
    return float(value) * _UNIT_SECONDS[unit.lower()]


class Duration(click.ParamType):
    name = "durée"

    def convert(self, value: object, param: object, ctx: object) -> float:
        if isinstance(value, (int, float)):
            return float(value)
        try:
            return parse_duration(str(value))
        except ValueError as exc:
            self.fail(str(exc), param, ctx)  # type: ignore[arg-type]


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, prog_name="locspoof")
@click.option("-v", "--verbose", is_flag=True, help="Journal détaillé (couche protocole incluse).")
def main(verbose: bool) -> None:
    """LocSpoof Pro — simulation de localisation iOS par USB (POC Phase 0)."""
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    if not verbose:
        # pymobiledevice3 est très bavard en INFO ; on ne garde que ce qui compte.
        logging.getLogger("pymobiledevice3").setLevel(logging.WARNING)


@main.command()
def devices() -> None:
    """Liste les appareils iOS branchés en USB."""
    from locspoof.protocol import list_devices

    found = list_devices()
    if not found:
        click.echo("Aucun appareil détecté.", err=True)
        click.echo(
            "Vérifier : appareil déverrouillé, « Faire confiance à cet ordinateur » accepté, "
            "et selon le lien — câble data (beaucoup ne font que la charge) ou iPhone réveillé "
            "sur le même réseau Wi-Fi.",
            err=True,
        )
        raise SystemExit(1)
    for device in found:
        click.echo(str(device))


@main.command("enable-devmode")
@click.option("--udid", default=None, help="Appareil ciblé (défaut : le premier appareil USB).")
@click.option("--yes", is_flag=True, help="Ne pas demander de confirmation (usage CI).")
def enable_devmode(udid: str | None, yes: bool) -> None:
    """Active le mode développeur sur l'appareil. REDÉMARRE l'iPhone.

    Chemin sans friction quand il fonctionne. Apple le refuse si l'appareil a un code de
    déverrouillage — c'est-à-dire presque toujours ; dans ce cas la commande le dit et
    renvoie vers l'activation manuelle, dont elle a déjà rendu le menu visible.
    """
    from locspoof.protocol import enable_developer_mode, reveal_developer_mode

    # Rendre le menu visible est inoffensif : on le fait dans tous les cas, y compris si
    # l'utilisateur refuse le redémarrage juste après.
    try:
        _guard(lambda: reveal_developer_mode(udid))
        click.echo("Entrée « Mode développeur » rendue visible dans les Réglages de l'appareil.")
    except SystemExit:
        raise

    if not yes:
        click.echo("\nL'activation automatique va REDÉMARRER l'iPhone.")
        click.echo("(Alternative sans redémarrage piloté : le faire à la main dans les Réglages,")
        click.echo(" l'entrée est désormais visible.)")
        if not click.confirm("Redémarrer l'appareil maintenant ?", default=False):
            click.echo("Annulé. Activation manuelle : Réglages → Confidentialité et sécurité → Mode développeur.")
            return

    _guard(lambda: enable_developer_mode(udid))
    click.echo("Mode développeur activé.")


@main.command("mount-ddi")
@click.option("--udid", default=None, help="Appareil ciblé (défaut : le premier appareil USB).")
def mount_ddi(udid: str | None) -> None:
    """Monte l'image disque développeur, sans rien simuler.

    Utile pour isoler l'étape la plus lente et la plus fragile (C5) du reste du POC : si
    cette commande passe, `set` ne peut plus échouer pour cause de DDI.
    """
    from locspoof.protocol import Pmd3Backend

    backend = Pmd3Backend()
    try:
        info = _guard(lambda: backend.connect(udid))
        click.echo(f"DDI monté et canal DVT disponible sur {info}")
    finally:
        backend.close()


@main.command()
@click.option("--lat", type=float, required=True, help="Latitude en degrés décimaux.")
@click.option("--lon", type=float, required=True, help="Longitude en degrés décimaux.")
@click.option("--hold", "hold", type=Duration(), default="30m", show_default=True, help="Durée de maintien.")
@click.option("--udid", default=None, help="Appareil ciblé (défaut : le premier appareil USB).")
def set(lat: float, lon: float, hold: float, udid: str | None) -> None:
    """Fixe une position et la maintient jusqu'à expiration du délai (ou Ctrl-C)."""
    from locspoof.protocol import Pmd3Backend

    session = HoldSession(backend=Pmd3Backend(), udid=udid)
    _install_sigint(session)

    info = _guard(lambda: session.start(lat, lon))
    click.echo(f"Position {lat}, {lon} imposée à {info}")
    click.echo(f"Maintien pendant {_human(hold)} — Ctrl-C pour libérer. Ne pas fermer ce terminal.")
    try:
        session.hold(hold)
    except KeyboardInterrupt:
        click.echo("\nInterruption demandée.")
    finally:
        session.stop()
        _report(session)


@main.command("play")
@click.option("--gpx", "gpx_path", type=click.Path(exists=True, dir_okay=False, path_type=Path), required=True,
              help="Fichier GPX à rejouer.")
@click.option("--profile", "profile_name", default="walk", show_default=True,
              type=click.Choice(["walk", "bike", "car", "boat"]), help="Profil de mouvement.")
@click.option("--jitter", "jitter_name", default="off", show_default=True,
              type=click.Choice(["off", "urban", "canyon", "open_sky"]), help="Bruit capteur GNSS.")
@click.option("--seed", type=int, default=None, help="Graine aléatoire — rend le trajet reproductible (CI).")
@click.option("--dry-run", is_flag=True, help="Génère et valide le trajet sans appareil ni injection.")
@click.option("--udid", default=None, help="Appareil ciblé (défaut : le premier appareil USB).")
def play(
    gpx_path: Path,
    profile_name: str,
    jitter_name: str,
    seed: int | None,
    dry_run: bool,
    udid: str | None,
) -> None:
    """Rejoue un trajet GPX avec une cinématique réaliste — livrable persona A (§1.2).

    `--dry-run` fait tourner toute la chaîne (parsing, cinématique, jitter) sans iPhone :
    c'est la forme utilisable en CI, et le moyen de vérifier un trajet avant de le jouer.
    """
    import random

    from locspoof.motion.jitter import PRESETS, apply_jitter
    from locspoof.motion.profiles import load_profiles
    from locspoof.motion.route import TeleportRejected, generate_route

    waypoints = _read_gpx(gpx_path)
    if len(waypoints) < 2:
        click.echo(f"Erreur : {gpx_path} contient moins de deux points.", err=True)
        raise SystemExit(2)

    profile = load_profiles()[profile_name]
    rng = random.Random(seed)
    try:
        samples = list(generate_route(waypoints, profile, rng=rng))
    except TeleportRejected as exc:
        click.echo(f"Erreur : {exc}", err=True)
        click.echo(
            "Le GPX doit être suffisamment dense (points espacés de moins de 25 m). "
            "Un itinéraire calculé sur route donnera cette densité.",
            err=True,
        )
        raise SystemExit(2) from exc

    samples = list(apply_jitter(samples, PRESETS[jitter_name], rng=rng))
    duration = samples[-1].t if samples else 0.0
    click.echo(f"{len(samples)} positions générées, durée simulée {_human(duration)} (profil {profile_name}).")

    if dry_run:
        click.echo("--dry-run : aucun appareil sollicité.")
        return

    from locspoof.protocol import Pmd3Backend

    session = HoldSession(backend=Pmd3Backend(), udid=udid)
    _install_sigint(session)
    info = _guard(lambda: session.start(samples[0].lat, samples[0].lon))
    click.echo(f"Lecture du trajet sur {info} — Ctrl-C pour libérer.")
    try:
        _play_samples(session, samples)
    except KeyboardInterrupt:
        click.echo("\nInterruption demandée.")
    finally:
        session.stop()
        _report(session)


def _play_samples(session: HoldSession, samples: list) -> None:
    """Injecte le trajet en respectant ses horodatages.

    La position désirée de la session est réaffirmée à chaque point : une rupture de lien
    en plein trajet est donc réparée par le même mécanisme qu'en position fixe (§2.4),
    sans logique de reprise séparée à maintenir.
    """
    start = time.monotonic()
    for sample in samples:
        delay = sample.t - (time.monotonic() - start)
        if delay > 0:
            time.sleep(delay)
        session.desired = (sample.lat, sample.lon)
        session.tick()


def _read_gpx(path: Path) -> list[tuple[float, float]]:
    """Extrait les points d'un GPX, sans dépendance externe.

    Le GPX est du XML simple ; les points de trace (`trkpt`), d'itinéraire (`rtept`) et les
    waypoints (`wpt`) portent tous `lat`/`lon` en attributs. Le namespace variant selon le
    producteur du fichier, on filtre sur le nom local de la balise plutôt que sur un
    namespace figé.
    """
    import xml.etree.ElementTree as ET

    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as exc:
        raise click.ClickException(f"GPX illisible : {exc}") from exc

    points: list[tuple[float, float]] = []
    for element in root.iter():
        tag = element.tag.rsplit("}", 1)[-1]
        if tag in {"trkpt", "rtept", "wpt"} and "lat" in element.attrib and "lon" in element.attrib:
            points.append((float(element.attrib["lat"]), float(element.attrib["lon"])))
    return points


@main.command()
@click.option("--socket", "socket_path", type=click.Path(path_type=Path), default=None,
              help="Chemin du socket (défaut : $XDG_RUNTIME_DIR/locspoof.sock ou /tmp).")
def serve(socket_path: Path | None) -> None:
    """Démarre le serveur JSON-RPC local que pilote l'interface graphique.

    Garde la session de simulation ouverte et réaffirme la position à 1 Hz. C'est
    indispensable : une UI qui lancerait un appel CLI par action rouvrirait la session à
    chaque fois, et la position retomberait à la réalité entre deux (cause C1, §2.4).

    Germe de `locspoofd` (Phase 1bis), qui y ajoutera la machine à états complète, le
    watchdog et le journal de santé de session.
    """
    from locspoof.rpc import DEFAULT_SOCKET_PATH, serve as run_server

    target = socket_path or DEFAULT_SOCKET_PATH
    click.echo(f"Serveur JSON-RPC sur {target} — Ctrl-C pour arrêter.")
    try:
        run_server(target)
    except ValueError as exc:
        click.echo(f"Erreur : {exc}", err=True)
        raise SystemExit(2) from exc
    click.echo("Serveur arrêté, position réelle rendue à l'appareil.")


@main.command("routing-check")
@click.option("--valhalla-url", default=None, help="Valhalla auto-hébergé (défaut : localhost:8002).")
@click.option("--nominatim-url", default=None, help="Nominatim auto-hébergé (défaut : localhost:8080).")
def routing_check(valhalla_url: str | None, nominatim_url: str | None) -> None:
    """Vérifie que Valhalla et Nominatim répondent, avant de lancer un vrai trajet.

    Les deux services mettent de longues minutes à devenir utilisables au premier
    démarrage (téléchargement des données, construction des index) alors que le conteneur,
    lui, est « démarré » tout de suite. Sans cette commande, cet écart se manifeste par des
    erreurs déroutantes en plein milieu d'un calcul d'itinéraire.
    """
    from locspoof.routing import Router, RoutingError

    kwargs = {}
    if valhalla_url:
        kwargs["valhalla_url"] = valhalla_url
    if nominatim_url:
        kwargs["nominatim_url"] = nominatim_url
    router = Router(**kwargs)

    ok = True
    try:
        place = router.geocode("Paris")
        click.echo(f"Nominatim : OK — « Paris » → {place.lat:.4f}, {place.lon:.4f}")
    except RoutingError as exc:
        ok = False
        click.echo(f"Nominatim : ÉCHEC — {exc}", err=True)

    try:
        shape = router.route((48.8584, 2.2945), (48.8606, 2.3376), "walk")
        click.echo(f"Valhalla  : OK — itinéraire de test en {len(shape)} points")
    except RoutingError as exc:
        ok = False
        click.echo(f"Valhalla  : ÉCHEC — {exc}", err=True)

    if not ok:
        click.echo(
            "\nDémarrer les services : `cd deploy && docker compose up -d`, puis attendre "
            "l'état « healthy » (`docker compose ps`) — le premier démarrage est long.",
            err=True,
        )
        raise SystemExit(2)
    click.echo("\nLes deux services sont prêts : `locspoof trip` est utilisable.")


@main.command("trip")
@click.option("--from", "origin", required=True, help="Adresse de départ (ou « lat,lon »).")
@click.option("--to", "destination", required=True, help="Adresse d'arrivée (ou « lat,lon »).")
@click.option("--profile", "profile_name", default="walk", show_default=True,
              type=click.Choice(["walk", "bike", "car"]),
              help="Profil de mouvement. « boat » n'a pas d'itinéraire routier (§2.1).")
@click.option("--jitter", "jitter_name", default="off", show_default=True,
              type=click.Choice(["off", "urban", "canyon", "open_sky"]), help="Bruit capteur GNSS.")
@click.option("--seed", type=int, default=None, help="Graine aléatoire — rend le trajet reproductible.")
@click.option("--export-gpx", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="Écrit l'itinéraire en GPX — le rejouer avec `play` le rend déterministe.")
@click.option("--dry-run", is_flag=True, help="Calcule le trajet sans appareil ni injection.")
@click.option("--valhalla-url", default=None, help="Valhalla auto-hébergé (défaut : localhost:8002).")
@click.option("--nominatim-url", default=None, help="Nominatim auto-hébergé (défaut : localhost:8080).")
@click.option("--udid", default=None, help="Appareil ciblé (défaut : le premier appareil USB).")
def trip(
    origin: str,
    destination: str,
    profile_name: str,
    jitter_name: str,
    seed: int | None,
    export_gpx: Path | None,
    dry_run: bool,
    valhalla_url: str | None,
    nominatim_url: str | None,
    udid: str | None,
) -> None:
    """Suit un itinéraire réel entre deux adresses, sur les vraies routes.

    Nécessite Valhalla et Nominatim auto-hébergés (§4 : aucun service tiers facturé à la
    requête). `--export-gpx` fige l'itinéraire calculé : le rejouer ensuite avec `play`
    donne un trajet rigoureusement déterministe, ce que le recalcul d'itinéraire ne
    garantit pas si le graphe routier est mis à jour entre deux exécutions.
    """
    import random

    from locspoof.motion.jitter import PRESETS, apply_jitter
    from locspoof.motion.profiles import load_profiles
    from locspoof.motion.route import TeleportRejected, generate_route
    from locspoof.routing import Router, RoutingError, densify

    kwargs = {}
    if valhalla_url:
        kwargs["valhalla_url"] = valhalla_url
    if nominatim_url:
        kwargs["nominatim_url"] = nominatim_url
    router = Router(**kwargs)

    try:
        start = _resolve_place(router, origin)
        end = _resolve_place(router, destination)
        click.echo(f"Départ  : {start.label}")
        click.echo(f"Arrivée : {end.label}")
        polyline = router.route((start.lat, start.lon), (end.lat, end.lon), profile_name)
    except RoutingError as exc:
        click.echo(f"Erreur : {exc}", err=True)
        raise SystemExit(2) from exc

    waypoints = densify(polyline)
    profile = load_profiles()[profile_name]
    rng = random.Random(seed)
    try:
        samples = list(generate_route(waypoints, profile, rng=rng))
    except TeleportRejected as exc:  # pragma: no cover - densify doit l'empêcher
        click.echo(f"Erreur : {exc}", err=True)
        raise SystemExit(2) from exc

    samples = list(apply_jitter(samples, PRESETS[jitter_name], rng=rng))
    click.echo(
        f"{len(polyline)} points d'itinéraire densifiés en {len(waypoints)} — "
        f"{len(samples)} positions, durée simulée {_human(samples[-1].t)}."
    )

    if export_gpx is not None:
        _write_gpx(export_gpx, waypoints)
        click.echo(f"Itinéraire écrit dans {export_gpx} (rejouable avec `locspoof play`).")

    if dry_run:
        click.echo("--dry-run : aucun appareil sollicité.")
        return

    from locspoof.protocol import Pmd3Backend

    session = HoldSession(backend=Pmd3Backend(), udid=udid)
    _install_sigint(session)
    info = _guard(lambda: session.start(samples[0].lat, samples[0].lon))
    click.echo(f"Trajet en cours sur {info} — Ctrl-C pour libérer.")
    try:
        _play_samples(session, samples)
    except KeyboardInterrupt:
        click.echo("\nInterruption demandée.")
    finally:
        session.stop()
        _report(session)


def _resolve_place(router, value: str):
    """Accepte une adresse, ou des coordonnées brutes « lat,lon ».

    Les coordonnées court-circuitent le géocodeur : pratique pour un point sans adresse
    (milieu d'un parc), et ça évite un appel réseau inutile.
    """
    from locspoof.routing import GeocodeResult

    parts = value.split(",")
    if len(parts) == 2:
        try:
            lat, lon = float(parts[0]), float(parts[1])
        except ValueError:
            pass
        else:
            return GeocodeResult(lat=lat, lon=lon, label=f"{lat}, {lon}")
    return router.geocode(value)


def _write_gpx(path: Path, waypoints: list[tuple[float, float]]) -> None:
    points = "\n".join(f'      <trkpt lat="{lat:.6f}" lon="{lon:.6f}"/>' for lat, lon in waypoints)
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1" creator="locspoof" xmlns="http://www.topografix.com/GPX/1/1">\n'
        "  <trk><name>locspoof</name><trkseg>\n"
        f"{points}\n"
        "  </trkseg></trk>\n"
        "</gpx>\n",
        encoding="utf-8",
    )


@main.command()
@click.option("--udid", default=None, help="Appareil ciblé (défaut : le premier appareil USB).")
def clear(udid: str | None) -> None:
    """Rend la position réelle à l'appareil.

    Note : si un `locspoof set` tourne encore ailleurs, il réimposera sa position au
    battement suivant — c'est l'invariant d'état désiré qui fait son travail. Arrêter ce
    processus-là est la bonne façon de libérer durablement.
    """
    from locspoof.protocol import Pmd3Backend

    backend = Pmd3Backend()
    try:
        _guard(lambda: backend.connect(udid))
        backend.clear()
        click.echo("Position réelle rendue à l'appareil.")
    finally:
        backend.close()


@main.command()
@click.option("--hold", "hold", type=Duration(), default="8h", show_default=True, help="Durée simulée.")
def selftest(hold: float) -> None:
    """Rejoue un maintien complet contre `FakeBackend`, sans appareil ni attente réelle.

    Sert de vérification de bout en bout de la logique de session (état désiré, reprise,
    backoff) sur une machine sans iPhone — y compris en CI.
    """
    virtual = {"t": 0.0}

    def clock() -> float:
        return virtual["t"]

    def sleep(seconds: float) -> None:
        virtual["t"] += seconds

    backend = FakeBackend(clock=clock, fail_after=120, dead_for=3)
    session = HoldSession(backend=backend, sleep=sleep, clock=clock)
    session.start(48.8584, 2.2945)
    session.hold(hold)
    session.stop()

    click.echo(f"Maintien simulé de {_human(hold)} : {session.asserts} positions injectées")
    click.echo(f"Ruptures réparées : {len(session.outages)}, pire coupure {session.worst_outage_s:.2f} s")
    ok = session.state is State.STOPPED and session.worst_outage_s < 3.0 and backend.close_calls >= 1
    click.echo("OK" if ok else "ÉCHEC", err=not ok)
    raise SystemExit(0 if ok else 1)


# -- utilitaires ----------------------------------------------------------------------


def _guard(action):  # type: ignore[no-untyped-def]
    """Traduit une erreur de la couche protocole en message actionnable, pas en trace."""
    try:
        return action()
    except LocationBackendError as exc:
        click.echo(f"Erreur : {exc}", err=True)
        raise SystemExit(2) from exc


def _install_sigint(session: HoldSession) -> None:
    """Ctrl-C doit libérer la position proprement, pas tuer le processus au milieu."""

    def handler(signum: int, frame: FrameType | None) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, handler)


def _report(session: HoldSession) -> None:
    click.echo(f"Session terminée : {session.asserts} positions injectées.")
    if session.outages:
        click.echo(f"{len(session.outages)} rupture·s réparée·s, pire coupure {session.worst_outage_s:.2f} s :")
        for outage in session.outages:
            click.echo(f"  t+{outage.started_at:.0f}s — {outage.duration_s:.2f}s, {outage.attempts} tentative·s — {outage.cause}")
    else:
        click.echo("Aucune rupture de lien.")


def _human(seconds: float) -> str:
    if seconds >= 3600:
        return f"{seconds / 3600:.1f} h"
    if seconds >= 60:
        return f"{seconds / 60:.0f} min"
    return f"{seconds:.0f} s"


if __name__ == "__main__":
    sys.exit(main())
