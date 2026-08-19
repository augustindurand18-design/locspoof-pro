#!/usr/bin/env python3
"""Mesure la tenue d'une session de simulation, USB ou Wi-Fi.

    uv run python tools/soak_wifi.py --transport wifi --minutes 30

Sert à trancher une question produit précise : le sans-fil peut-il porter les promesses P1
(8 h de tenue) et P2 (< 3 s de reprise), ou seulement un confort ?

**L'appareil n'est volontairement pas maintenu éveillé.** C'est la mise en veille de sa
radio qu'on cherche à caractériser : la contrarier fausserait la mesure. Le soak enregistre
chaque rupture, sa durée et le nombre de tentatives, puis rend un verdict chiffré.
"""

from __future__ import annotations

import argparse
import time
from datetime import datetime

from locspoof.protocol import Pmd3Backend, present_udids, set_transport
from locspoof.session import HoldSession, State

PARIS = (48.8584, 2.2945)


def wait_for_device(timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if present_udids():
            return True
        time.sleep(2.0)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transport", default="wifi", choices=["usb", "wifi", "auto"])
    parser.add_argument("--minutes", type=float, default=30.0)
    parser.add_argument("--wait", type=float, default=300.0, help="attente de l'appareil, en secondes")
    args = parser.parse_args()

    set_transport(args.transport)
    print(f"[{datetime.now():%H:%M:%S}] transport={args.transport}, attente de l'appareil…", flush=True)
    if not wait_for_device(args.wait):
        print("aucun appareil joignable — soak non démarré.", flush=True)
        return 2

    session = HoldSession(backend=Pmd3Backend())
    device = session.start(*PARIS)
    print(f"[{datetime.now():%H:%M:%S}] session ouverte : {device}", flush=True)
    print(f"[{datetime.now():%H:%M:%S}] maintien {args.minutes:g} min — l'appareil peut s'endormir.", flush=True)

    duration = args.minutes * 60
    started = time.monotonic()
    reported = 0
    try:
        while time.monotonic() - started < duration:
            session.sleep(1.0)
            session.tick()
            # Journaliser les ruptures au fil de l'eau : un soak qui ne parle qu'à la fin
            # ne dit pas *quand* le lien tombe, or c'est ce qui distingue une veille de
            # radio d'une instabilité continue.
            while len(session.outages) > reported:
                outage = session.outages[reported]
                reported += 1
                print(
                    f"[{datetime.now():%H:%M:%S}] rupture #{reported} : {outage.duration_s:.1f} s, "
                    f"{outage.attempts} tentative·s, à t+{outage.started_at - started:.0f} s",
                    flush=True,
                )
    except KeyboardInterrupt:
        print("interrompu", flush=True)
    finally:
        elapsed = time.monotonic() - started
        session.stop()

    print(f"\n=== bilan après {elapsed / 60:.1f} min en {args.transport} ===", flush=True)
    print(f"positions injectées : {session.asserts}", flush=True)
    print(f"ruptures            : {len(session.outages)}", flush=True)
    print(f"pire coupure        : {session.worst_outage_s:.2f} s", flush=True)
    total_lost = sum(o.duration_s for o in session.outages)
    print(f"temps cumulé perdu  : {total_lost:.1f} s ({100 * total_lost / max(elapsed, 1):.2f} %)", flush=True)
    print(f"état final          : {session.state.value}", flush=True)

    verdict = "P2 tenu (< 3 s)" if session.worst_outage_s < 3.0 else "P2 NON tenu"
    if session.state is not State.STOPPED:
        verdict += " — session non arrêtée proprement"
    print(f"verdict             : {verdict}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
