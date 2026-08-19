# Windows — installation et diagnostic

Le portage Windows **n'a jamais été exécuté** au moment d'écrire ces lignes : il compile et
les tests passent en intégration continue, mais aucune session réelle n'y a été menée. Ce
document sert donc autant à installer qu'à diagnostiquer.

## Prérequis

**Apple Mobile Device Support**, installé avec iTunes (la version depuis le site d'Apple,
pas celle du Microsoft Store, qui n'inclut pas toujours le pilote). Sans lui, Windows ne
verra jamais l'appareil, et rien d'autre ne peut fonctionner.

Vérifier que le service tourne :

```powershell
Get-Service "Apple Mobile Device Service"
```

## Installer

L'exécutable n'est **pas signé** : SmartScreen affiche un avertissement. Cliquer
« Informations complémentaires » puis « Exécuter quand même ».

## Diagnostiquer, du plus simple au plus complet

L'application est faite de deux processus : une interface, et un serveur qui parle à
l'appareil. Les tester séparément indique tout de suite lequel est en cause.

### 1. Le système voit-il l'appareil ?

C'est le point le plus incertain de tout le projet : la chaîne usbmuxd d'Apple sous
Windows. Il se teste sans l'application, en quelques secondes.

```powershell
git clone https://github.com/augustindurand18-design/locspoof-pro
cd locspoof-pro
uv sync
uv run locspoof devices
```

- **Un appareil listé** → la chaîne fonctionne, le problème est en aval.
- **« Aucun appareil détecté »** → vérifier le câble (beaucoup ne transmettent que le
  courant), le déverrouillage, et « Faire confiance à cet ordinateur ». Si le service Apple
  tourne et que rien n'apparaît, c'est le risque R3 qui se matérialise.

### 2. Le serveur démarre-t-il ?

```powershell
$env:LOCSPOOF_DEBUG=1
uv run locspoof serve
```

Laisser tourner, et lancer l'application : elle réutilise un serveur déjà en écoute au lieu
d'en démarrer un second. Les erreurs de la couche protocole apparaissent alors à l'écran.

### 3. Le journal du serveur embarqué

Quand l'application démarre son propre serveur, celui-ci n'a pas de console. Il écrit donc
son journal dans un fichier, réécrit à chaque démarrage :

```
%LOCALAPPDATA%\LocSpoof\locspoofd.log
```

C'est le premier endroit à regarder si la fenêtre s'ouvre sans rien détecter.

### 4. Le point d'entrée

Sur Windows, l'interface joint le serveur par un port local gardé par un jeton, décrit dans
`%LOCALAPPDATA%\LocSpoof\endpoint.json`. Ce fichier existe tant qu'un serveur écoute ; son
absence signifie que le serveur n'a pas démarré — voir le journal ci-dessus.

## Construire depuis les sources

Nécessite Python (via `uv`), Node 22 et Rust.

```powershell
uv sync
uv run --with pyinstaller python tools/build_sidecar.py
cd frontend; npm install; cd src-tauri
cargo tauri build --bundles nsis
```

Pour itérer sans reconstruire l'installeur, lancer le serveur d'un côté et
`cargo tauri dev` de l'autre.

## Différences connues avec macOS

| | macOS | Windows |
|---|---|---|
| Transport interface ↔ serveur | socket Unix (permissions du fichier) | port local + jeton |
| Veille du système suspendue | `caffeinate` | `SetThreadExecutionState` |
| Données et journal | `~/Library/Application Support/LocSpoof` | `%LOCALAPPDATA%\LocSpoof` |
| Diagnostic sans fil | disponible (`dns-sd`) | indisponible |

Le diagnostic sans fil s'appuie sur un outil propre à macOS ; sous Windows il se déclare
indisponible. Il éclaire une panne, il ne conditionne aucune fonction.
