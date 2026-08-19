# LocSpoof Pro

Simulation de position GPS pour appareils iOS connectés à un ordinateur, via le canal
développeur d'Apple (`lockdownd` / `usbmuxd` / service DVT `DVTSimulateLocation`) — le même
que celui qu'utilisent Xcode et Instruments. **Aucun jailbreak, aucune faille.**

macOS et Windows. Position fixe, joystick analogique, trajets suivant les routes réelles,
avec une cinématique bornée (vitesse, accélération, jerk) et un bruit capteur corrélé.

## Construire

```bash
uv sync
```

**macOS** — produit et installe l'application :

```bash
./tools/build_app.sh
```

**Windows** — l'exécutable est construit par l'intégration continue (`windows-app`) et
publié en artefact. Le poste doit avoir **Apple Mobile Device Support**, installé avec
iTunes.

## Utiliser en ligne de commande

```bash
uv run locspoof devices
uv run locspoof set --lat 48.8584 --lon 2.2945 --hold 30m
uv run locspoof play --gpx trajet.gpx --profile walk --jitter urban --dry-run
```

`serve` démarre le serveur JSON-RPC que pilote l'interface graphique. Une session doit
rester ouverte : le service de simulation est lié à la connexion qui l'a ouverte, la fermer
rend la position réelle.

## Tests

```bash
uv run pytest -m "not device"        # tout, sans appareil
uv run pytest -m device              # nécessite un iPhone branché
```

La logique métier (`motion/`, `risk/`, `session.py`, `routing/`) n'importe jamais
`protocol/` : un test le vérifie. C'est ce qui permet de réparer une rupture de protocole
iOS sans toucher au reste, et de tout tester sans matériel.

## Prérequis sur l'appareil

- iOS 17.4 ou plus récent
- Mode développeur activé (Réglages → Confidentialité et sécurité) — l'application guide
  l'activation au premier lancement
- Pour le sans-fil : « Adresse Wi-Fi privée » désactivée pour le réseau concerné

## Limites connues

L'outil modifie la position rapportée par les services de localisation d'iOS. Il ne modifie
ni l'accéléromètre, ni le gyroscope, ni l'environnement Wi-Fi/Bluetooth de l'appareil : une
application qui croise ces signaux peut détecter une incohérence.

La simulation ne survit pas à une déconnexion : elle est pilotée depuis l'ordinateur, rien
ne persiste sur le téléphone. Dès que le lien se ferme, iOS revient à la position réelle en
quelques secondes.

L'utilisation de ce type d'outil peut contrevenir aux conditions générales de certains
services tiers ; cette responsabilité incombe à l'utilisateur final.
