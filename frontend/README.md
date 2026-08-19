# Interface LocSpoof Pro (Tauri)

## Architecture

```
[ Interface Tauri ]  src/ (HTML/JS/MapLibre) + src-tauri/ (Rust)
        │  JSON-RPC 2.0, lignes JSON sur socket Unix
[ locspoof serve ]   Python — détient l'état désiré, garde la session DVT ouverte
        │  interface LocationBackend (5 méthodes, §3.1)
[ pymobiledevice3 ]  couche fragile
```

**Le serveur n'est pas optionnel.** Une UI qui lancerait un appel CLI par action rouvrirait
la session DVT à chaque fois, et la position retomberait à la réalité entre deux (cause C1,
§2.4). Le processus persistant est une condition d'existence de l'interface, pas un
raffinement — c'est pourquoi `locspoof serve` existe dès la Phase 2, avant le daemon
complet de la Phase 1bis.

Le code Rust ne connaît ni iOS ni `pymobiledevice3` : il relaie du JSON. Une rupture de
protocole iOS ne le touche pas.

## Construire l'application macOS

```bash
./tools/build_app.sh
```

Produit et installe `/Applications/LocSpoof Pro.app`. **L'application est autonome** : elle
embarque le serveur et le démarre elle-même, aucun terminal n'est requis.

Trois étapes enchaînées, dans cet ordre — le bundle embarque les deux premières, les
régénérer après serait sans effet :

1. `tools/make_icon.py` — icône dessinée par code (épingle + ondes), déclinée en `.icns`,
   `.ico` et PNG. Régénérable à l'identique, retouchable sans logiciel graphique.
2. `tools/build_sidecar.py` — le serveur compilé en binaire autonome par PyInstaller
   (~45 Mio), nommé selon le triplet de la cible comme Tauri l'exige.
3. `cargo tauri build` — le bundle.

**Signature** : le script applique une signature *ad hoc*, suffisante pour lancer
l'application sur la machine qui l'a construite. Ce n'est ni la signature Developer ID ni
la notarisation nécessaires à une distribution — sujet de la Phase 4 (§5), avec le
certificat EV Windows.

### Le serveur embarqué, et la session déjà ouverte

Au démarrage, l'application vérifie si un serveur écoute déjà sur le socket. Si oui, elle
le réutilise au lieu d'en lancer un second — un `locspoof serve` lancé à la main pour du
développement continue donc de fonctionner, et surtout l'application ne tue pas une session
en cours en se fermant.

À la fermeture de la fenêtre, l'application arrête **le serveur qu'elle a démarré**, ce qui
rend la position réelle à l'appareil. Laisser tourner une simulation sans interface pour
l'arrêter serait le pire des deux mondes.

## Lancer (développement)

Deux processus. Le serveur d'abord :

```bash
uv run locspoof serve
```

Puis l'interface :

```bash
cd frontend/src-tauri && cargo run
```

L'interface reste utilisable sans appareil branché : elle affiche « aucun iPhone détecté »
et le panneau de santé indique `idle`.

## Dépendances vendorisées

La CSP de l'application interdit tout script externe (`script-src 'self'`) : rien n'est
chargé depuis un CDN à l'exécution. MapLibre GL JS est donc copié dans `src/vendor/`.

Ce dossier est un artefact généré (non versionné, reproductible via `package-lock.json`),
recréé automatiquement par le `postinstall` — un `npm install` suffit avant la première
compilation :

```bash
cd frontend && npm install
```

## Fonds de carte et exploitation commerciale — décision à prendre

Trois fonds sont disponibles (Plan, Satellite, Hybride). **Tous reposent sur des tuiles
tierces et ne conviennent qu'au développement.**

| Fond | Source | Obstacle commercial |
|---|---|---|
| Plan | OpenStreetMap | Politique d'usage excluant l'exploitation commerciale des serveurs de tuiles |
| Satellite / Hybride (France) | IGN Orthophotos, Géoplateforme | Données sous Licence Ouverte (usage commercial permis avec attribution) ; conditions du *service* `data.geopf.fr` à confirmer |
| Satellite / Hybride (monde) | Esri World Imagery | Conditions d'utilisation à vérifier avant distribution commerciale |

**Empilement plutôt que basculement** : l'IGN est posée *au-dessus* d'Esri. Là où elle a de
la donnée elle la masque ; ailleurs ses tuiles manquent et Esri reste visible dessous.
Aucune détection de pays à écrire, la couverture se résout tuile par tuile. Conséquence à
connaître : hors de France, chaque tuile IGN est un 404 attendu — c'est pourquoi les
erreurs de source sont filtrées avant d'atteindre l'utilisateur.

**Plafond de zoom** : les deux services s'arrêtent à z19 (mesuré). Sans `maxzoom` déclaré,
MapLibre demande au-delà et reçoit des images vides d'Esri ou des 404 de l'IGN, ce qui
donne une carte délavée en zoom fort. Déclaré, il agrandit la dernière tuile disponible.

**Le point dur, à savoir avant de bâtir une promesse produit dessus** : il n'existe pas
d'imagerie satellite haute résolution, mondiale, à la fois libre et exploitable
commercialement. Ce n'est pas un manque de recherche, c'est la structure du marché de
l'imagerie aérienne — elle est coûteuse à produire et licenciée en conséquence. Les
imageries réellement libres (Sentinel-2, Copernicus) plafonnent autour de 10 m par pixel :
correct pour une vue régionale, inutilisable pour situer une position à l'échelle d'une rue.

Conséquence : le fond **Plan** est le seul dont la V1 peut se passer d'un budget imagerie,
via des PMTiles auto-hébergées (D4.2) — un fichier statique servi depuis le CDN d'update
déjà prévu, sans coût variable par utilisateur. **Satellite et hybride imposent un arbitrage
explicite** : soit licencier une imagerie (coût récurrent, ce que D4.3 excluait), soit les
présenter comme une commodité de développement absente de la version vendue.

## Recherche d'adresse : la seule donnée qui quitte la machine

Le géocodage interroge une instance Nominatim, par défaut publique. **C'est la seule
entorse à la promesse du §4** (« aucune position ne quitte la machine »), d'où son
affichage explicite sous la barre de recherche plutôt qu'un envoi silencieux.

`LOCSPOOF_NOMINATIM_URL` permet de pointer une instance auto-hébergée (cf. `deploy/`) et de
rétablir la promesse intégralement :

```bash
LOCSPOOF_NOMINATIM_URL=http://localhost:8080 uv run locspoof serve
```

À trancher pour la V1 : géocodage auto-hébergé (fidèle à la promesse, mais impose
l'infrastructure), consentement explicite de l'utilisateur au premier usage, ou recherche
d'adresse hors périmètre. Le géocodage seul est **beaucoup plus léger que le routage** —
pas de graphe à construire — donc l'arbitrage n'est pas le même que celui de `trip`.

## Limites connues de cet aperçu

- **Fond de carte** : tuiles raster OpenStreetMap, **développement uniquement** — leur
  politique d'usage exclut l'exploitation commerciale. La production impose des tuiles
  PMTiles auto-hébergées (D4.2). Le style est isolé dans la constante `RASTER_STYLE` de
  `src/app.js` pour que le remplacement ne touche qu'un endroit.
- **Windows** : porté, mais **jamais exécuté**. L'exécutable est produit par la CI
  (`windows-app`, artefact `LocSpoof-Pro-Windows`) ; ni le build ni le fonctionnement n'ont
  été vérifiés sur une vraie machine Windows. Le premier à le lancer en sera le premier
  testeur. Deux inconnues distinctes : le portage lui-même, et surtout la chaîne usbmuxd
  d'Apple sous Windows — que le cahier des charges désigne comme le point le plus incertain
  du projet (R3). Prérequis côté poste : **Apple Mobile Device Support**, installé avec
  iTunes.
- **Transport selon le système** : socket Unix sur macOS/Linux, protégé par ses
  permissions ; sur Windows, port sur 127.0.0.1 gardé par un jeton écrit dans le profil
  utilisateur. Le jeton rétablit la frontière de confiance qu'assurent les permissions du
  socket : sans lui, tout processus de la machine pourrait piloter la position.
- **Tuiles externes, couverture mondiale.** L'auto-hébergement a été abandonné (D4.2
  révisée) : les fonds viennent de sources gratuites, sans stockage ni préparation de
  données. Reste à vérifier leurs conditions d'utilisation avant distribution commerciale —
  point juridique, non technique.
- **Le serveur ne suit pas automatiquement le code** : après une modification du backend
  Python, `locspoof serve` doit être redémarré, sinon l'interface reçoit « méthode
  inconnue » sur toute méthode nouvelle. Le message d'erreur nomme désormais cette cause
  et liste les méthodes réellement servies.
- **Le serveur ne se lance pas tout seul** : il faut deux terminaux. L'empaquetage en
  *sidecar* Tauri (un seul binaire qui démarre le serveur) est un sujet de la Phase 4.
