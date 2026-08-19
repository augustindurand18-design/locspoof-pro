// Interface LocSpoof Pro — implémentation de la maquette « LocSpoof Pro.dc.html ».
//
// Deux écarts délibérés avec la maquette, tous deux dans le même sens :
//
// 1. **Aucune valeur n'est décorative.** La maquette affiche « 10 Hz », « iPhone 15 Pro »,
//    « 24 738 positions » — des valeurs de démonstration. Ici tout vient du serveur : la
//    cadence réelle du battement, l'appareil réellement branché, le compteur réel. Un
//    panneau de santé qui inventerait ses chiffres serait pire qu'absent.
// 2. **Le sélecteur « État de démonstration » n'est pas porté.** C'est un outil de
//    maquette pour parcourir les six états ; dans le produit, l'état vient de l'appareil.
//    Les six états eux-mêmes sont bien implémentés, mais atteints pour de vrai.
//
// L'UI n'est jamais la source de vérité de ce qui est simulé (§2.4) : elle envoie une
// intention, puis affiche l'état que le serveur renvoie.

const invoke = window.__TAURI__?.core?.invoke;

const PARIS = [2.2945, 48.8584];
const STATUS_POLL_MS = 1000;
const ESRI = "https://server.arcgisonline.com/ArcGIS/rest/services";

const el = (id) => document.getElementById(id);

const ui = {
  gpx: null,
  follow: false,
  profiles: null,
  joy: { dx: 0, dy: 0 },
  joyTimer: null,
  draw: [],
  drawing: false,
  basemap: "hybride",
  profile: "car",
  speed: 1,
  sessionOpen: false,
  simulating: false,
  devicesSeen: 0,
  diagnosing: false,
  diagnosedAbsence: false,
  planned: null,
  lastError: null,
};

let map;
let marker;

// -- fonds de carte ---------------------------------------------------------------------

function rasterStyle(layers) {
  return {
    version: 8,
    sources: Object.fromEntries(
      layers.map((l) => [
        l.id,
        {
          type: "raster",
          tiles: [l.url],
          tileSize: 256,
          attribution: l.credit,
          // Sans `maxzoom`, MapLibre demande des tuiles au-delà de ce que le service
          // possède : Esri renvoie alors une image quasi vide (mesuré : 2,5 Kio à z20
          // contre 14 Kio à z19), l'IGN un 404. La carte paraît « cassée » ou délavée en
          // zoom fort. Déclaré, MapLibre agrandit la dernière tuile disponible — flou,
          // mais continu et honnête.
          maxzoom: l.maxzoom ?? 22,
        },
      ])
    ),
    layers: layers.map((l) => ({ id: l.id, type: "raster", source: l.id })),
  };
}

const IGN_ORTHO =
  "https://data.geopf.fr/wmts?SERVICE=WMTS&REQUEST=GetTile&VERSION=1.0.0" +
  "&LAYER=ORTHOIMAGERY.ORTHOPHOTOS&STYLE=normal&TILEMATRIXSET=PM&FORMAT=image/jpeg" +
  "&TILEMATRIX={z}&TILEROW={y}&TILECOL={x}";

// Imagerie : l'IGN par-dessus Esri, et non à la place.
//
// Les orthophotos de l'IGN sont nettement plus fines que l'imagerie mondiale d'Esri
// (comparaison faite sur Cahors : détails visibles à l'IGN qu'Esri noie dans les ombres),
// mais elles ne couvrent que la France. Les empiler règle les deux problèmes d'un coup :
// là où l'IGN a de la donnée, elle masque Esri ; ailleurs ses tuiles manquent simplement
// et Esri reste visible dessous. Aucune détection de pays à écrire, aucun basculement à
// gérer — la couverture se résout d'elle-même, tuile par tuile.
const SAT_ESRI = {
  id: "sat",
  url: `${ESRI}/World_Imagery/MapServer/tile/{z}/{y}/{x}`,
  credit: "© Esri, Maxar",
  // 20 et non 19 : Esri sert bien le z20 partout. Là où l'imagerie native existe (mesuré
  // à New York, Sydney) elle est réellement plus fine ; ailleurs le service renvoie un
  // agrandissement — soit exactement ce que MapLibre produirait de lui-même en dépassant
  // le plafond. Rien à perdre, du détail à gagner dans les zones denses.
  maxzoom: 20,
};
// L'IGN, lui, renvoie un 404 au-delà de 19 : le plafond doit rester exact, sinon MapLibre
// réclame des tuiles inexistantes au lieu d'agrandir celles qu'il a.
const SAT_IGN = { id: "ign", url: IGN_ORTHO, credit: "© IGN", maxzoom: 19 };

const BASEMAPS = {
  plan: rasterStyle([
    { id: "osm", url: "https://tile.openstreetmap.org/{z}/{x}/{y}.png", credit: "© OpenStreetMap", maxzoom: 19 },
  ]),
  satellite: rasterStyle([SAT_ESRI, SAT_IGN]),
  hybride: rasterStyle([
    SAT_ESRI,
    SAT_IGN,
    { id: "roads", url: `${ESRI}/Reference/World_Transportation/MapServer/tile/{z}/{y}/{x}`, credit: "© Esri" },
    { id: "labels", url: `${ESRI}/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}`, credit: "© Esri" },
  ]),
};

// -- utilitaires ------------------------------------------------------------------------

function toast(text, kind = "", meta = "") {
  el("toast-text").textContent = text;
  el("toast-meta").textContent = meta;
  el("toast").className = `toast ${kind}`;
  el("toast").hidden = false;
  clearTimeout(toast.timer);
  // Les erreurs restent plus longtemps : elles portent souvent une consigne à suivre.
  toast.timer = setTimeout(() => (el("toast").hidden = true), kind === "error" ? 10000 : 4000);
}

async function call(method, args = {}) {
  if (!invoke) throw new Error("interface hors Tauri : les commandes ne sont pas disponibles");
  return invoke(method, args);
}

function setPressed(container, attribute, value) {
  for (const button of container.querySelectorAll("button")) {
    button.setAttribute("aria-pressed", String(button.dataset[attribute] === value));
  }
}

function coords() {
  const lat = Number.parseFloat(el("lat").value.replace(",", "."));
  const lon = Number.parseFloat(el("lon").value.replace(",", "."));
  const valid = Number.isFinite(lat) && Number.isFinite(lon)
    && lat >= -90 && lat <= 90 && lon >= -180 && lon <= 180;
  el("lat").classList.toggle("invalid", !Number.isFinite(lat) || lat < -90 || lat > 90);
  el("lon").classList.toggle("invalid", !Number.isFinite(lon) || lon < -180 || lon > 180);
  if (!valid) throw new Error("coordonnées hors bornes (latitude −90…90, longitude −180…180)");
  return { lat, lon };
}

function showCoords(lat, lon) {
  el("lat").value = lat.toFixed(6);
  el("lon").value = lon.toFixed(6);
  el("lat").classList.remove("invalid");
  el("lon").classList.remove("invalid");
  marker?.setLngLat([lon, lat]);
  el("r-lat").textContent = lat.toFixed(6);
  el("r-lon").textContent = lon.toFixed(6);
}

// -- carte ------------------------------------------------------------------------------

function markerElement() {
  const node = document.createElement("div");
  node.className = "lsp-marker";
  node.innerHTML = '<div class="halo"></div><div class="core"></div>';
  return node;
}

function setBasemap(name) {
  ui.basemap = name;
  // `setStyle` remplace toutes les sources ; le marqueur est un élément DOM indépendant
  // du style, il survit donc au changement sans être recréé.
  map.setStyle(BASEMAPS[name]);
  setPressed(el("basemaps"), "basemap", name);
}

function initMap() {
  map = new maplibregl.Map({ container: "map", style: BASEMAPS[ui.basemap], center: PARIS, zoom: 12 });
  map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "bottom-right");

  marker = new maplibregl.Marker({ element: markerElement(), draggable: true })
    .setLngLat(PARIS)
    .addTo(map);

  marker.on("dragend", () => {
    const { lat, lng } = marker.getLngLat();
    showCoords(lat, lng);
    // Déplace la position simulée si elle l'est déjà ; sinon on ne fait que viser.
    if (ui.simulating) apply();
  });
  map.on("click", (event) => {
    showCoords(event.lngLat.lat, event.lngLat.lng);
    if (ui.simulating) apply();
  });
  // `setStyle` (changement de fond) efface nos couches : on les réinstalle à chaque fois.
  // **`style.load` et surtout pas `styledata`** : ce dernier se déclenche à chaque
  // modification de données du style, or la réinstallation appelle `setData`, qui émet
  // précisément un `styledata`. La boucle qui en résultait saturait le fil principal et
  // gelait toute l'interface — gestes et boutons compris.
  // Réinstallation après chaque changement de fond, `setStyle` effaçant nos couches.
  map.on("style.load", () => {
    ensureRouteLayer();
    applyRoute();
  });
  // Et une fois le style initial prêt, au cas où il le serait déjà.
  map.once("load", () => {
    ensureRouteLayer();
    applyRoute();
  });
  map.on("zoom", () => (el("r-zoom").textContent = `z${map.getZoom().toFixed(1)}`));

  // Un fond bloqué (CSP, réseau, source changée) laisse sinon une zone vide silencieuse :
  // contrôles et marqueur s'affichent normalement, seules les tuiles manquent.
  map.on("error", (event) => {
    // Une tuile manquante n'est pas une panne : l'IGN ne couvre que la France, donc
    // chaque tuile hors de France est un 404 attendu. Seules les erreurs sans `sourceId`
    // (style illisible, script bloqué par la CSP) méritent d'alerter l'utilisateur.
    if (event?.sourceId) return;
    toast(`Fond de carte indisponible : ${event?.error?.message ?? "?"}`, "error");
  });

  // Un geste de l'utilisateur reprend la main sur le suivi : la carte ne doit jamais
  // lutter contre lui.
  map.on("dragstart", () => setFollow(false));

  installTrackpadGestures();
}

// macOS envoie un pincement trackpad comme un `wheel` avec `ctrlKey`, et un défilement à
// deux doigts comme un `wheel` ordinaire. MapLibre fait zoomer *tout* `wheel` — donc deux
// doigts zoomeraient au lieu de déplacer, l'inverse de Localiser et Plans.
function installTrackpadGestures() {
  map.scrollZoom.disable();
  map.getCanvasContainer().addEventListener(
    "wheel",
    (event) => {
      event.preventDefault(); // sinon macOS ajoute son rebond élastique par-dessus
      if (event.ctrlKey) {
        // Zoomer autour du curseur, pas du centre : sinon le point visé s'échappe.
        map.easeTo({
          zoom: map.getZoom() - event.deltaY * 0.012,
          around: map.unproject([event.offsetX, event.offsetY]),
          duration: 0,
        });
      } else {
        // Le déplacement passe par notre propre gestionnaire, qui n'émet pas `dragstart` :
        // sans cet appel, le suivi resterait actif et la carte lutterait contre le geste,
        // exactement ce qu'il évite lors d'un glisser à la souris.
        setFollow(false);
        map.panBy([event.deltaX, event.deltaY], { duration: 0 });
      }
    },
    { passive: false }
  );
}

// -- actions position -------------------------------------------------------------------

/** Ouvre le lien sans imposer de position — l'étape lente, à déclencher explicitement. */
async function connectDevice() {
  const button = el("connect");
  button.disabled = true;
  button.textContent = "Connexion…";
  // La première connexion télécharge l'image développeur d'Apple et demande un ticket à
  // ses serveurs : plusieurs minutes possibles. Sans ce message, l'utilisateur croit
  // l'application figée et la relance — ce qui recommence tout.
  const slow = setTimeout(
    () => toast("Première connexion : préparation de l'appareil, cela peut prendre quelques minutes.", ""),
    4000
  );
  try {
    const device = await call("connect", {});
    toast(`Connecté à ${device.name} en ${device.link}.`, "ok");
  } catch (error) {
    toast(String(error), "error");
    handleDeviceError(String(error));
  } finally {
    clearTimeout(slow);
    button.textContent = "Connecter l'iPhone";
    refreshStatus();
  }
}

/** Rétablit l'association Wi-Fi de macOS. Seulement proposé quand le câble est là :
 *  c'est la seule situation où l'opération est possible. */
/** Diagnostique l'invisibilité en sans-fil et nomme la cause.
 *
 *  Sans ça, la panne est indiscernable d'un problème de réseau : l'appareil est là, le
 *  Wi-Fi marche, et rien n'apparaît. C'est ce qui a été le plus long à identifier.
 */
async function diagnoseWireless() {
  try {
    const result = await call("diagnose_wireless", {});
    if (result.association_lost) {
      showOverlay(
        "iPhone visible sur le réseau, mais pas associé",
        "Le téléphone s'annonce bien, mais le système ne l'a pas associé. Brancher le câble " +
          "une fois, puis utiliser « Réparer le sans-fil » — l'association ne peut être " +
          "rétablie que depuis une connexion filaire.",
        "",
        { label: "Fermer", run: hideOverlay }
      );
      return;
    }
    if (result.private_address) {
      showOverlay(
        "Connexion sans fil indisponible",
        "Sur l'iPhone : Réglages → Wi-Fi → le (i) du réseau → « Adresse Wi-Fi privée » → " +
          "Désactivé, puis brancher le câble une fois et utiliser « Réparer le sans-fil ».",
        "",
        { label: "J'ai fait le réglage", run: () => { hideOverlay(); refreshDevices(); } }
      );
    } else {
      toast(result.verdict, result.announced_macs.length ? "ok" : "");
    }
  } catch (error) {
    toast(String(error), "error");
  }
}

async function prepareWireless() {
  const button = el("prepare-wifi");
  button.disabled = true;
  button.textContent = "Réparation…";
  try {
    const result = await call("prepare_wireless", {});
    toast("Connexion sans fil rétablie.", "ok");
    applyDeviceState(result.devices ?? [], null, ui.sessionOpen);
  } catch (error) {
    toast(String(error), "error");
  } finally {
    button.disabled = false;
    button.textContent = "Réparer le sans-fil";
  }
}

/** Action principale : démarrer la simulation, ou l'arrêter si elle tourne.
 *
 *  Un seul bouton, dont l'intention est dictée par l'état — et l'état lui-même est affiché
 *  à part. Deux boutons aux libellés figés (« Simuler » / « Rendre au réel ») ne disaient
 *  pas laquelle des deux situations on était en train de vivre.
 */
async function primaryAction() {
  // Arrêter seulement si une position est réellement imposée. Se fier à « la session est
  // ouverte » faisait déconnecter l'appareil au lieu de lancer la simulation, puisque le
  // lien est ouvert dès la connexion.
  if (ui.simulating) {
    await release();
    return;
  }
  await apply();
}

async function apply() {
  let target;
  try {
    target = coords();
  } catch (error) {
    toast(error.message, "error");
    return;
  }
  try {
    if (ui.sessionOpen) {
      await call("set_location", target);
    } else {
      await call("connect", { ...target, udid: null });
      toast("Session ouverte — la position est maintenue.", "ok");
    }
    map.flyTo({ center: [target.lon, target.lat], speed: 0.8 });
  } catch (error) {
    toast(String(error), "error");
    handleDeviceError(String(error));
  }
  refreshStatus();
}

async function release() {
  try {
    await call("disconnect");
    toast("Position réelle rendue à l'appareil.", "ok");
  } catch (error) {
    toast(String(error), "error");
  }
  refreshStatus();
}

// -- accueil au premier lancement ------------------------------------------------------------

const WELCOME_KEY = "locspoof.welcomed";

/** Écran d'accueil, une seule fois.
 *
 *  Sans lui, un nouvel utilisateur découvre les prérequis un par un, sous forme d'erreurs :
 *  l'appareil n'est pas vu, puis la connexion échoue, puis il faut redémarrer le téléphone.
 *  Les annoncer d'emblée transforme trois échecs successifs en une liste à suivre.
 */
function showWelcomeIfFirstRun() {
  try {
    if (localStorage.getItem(WELCOME_KEY)) return;
  } catch {
    return; // stockage indisponible : ne pas réafficher l'accueil à chaque lancement
  }
  showOverlay(
    "Bienvenue",
    "Trois choses à préparer sur l'iPhone, une seule fois. LocSpoof utilise le canal " +
      "prévu par Apple pour les développeurs : rien n'est installé sur le téléphone.",
    "",
    {
      label: "Commencer",
      run: () => {
        try {
          localStorage.setItem(WELCOME_KEY, "1");
        } catch {}
        hideOverlay();
        refreshDevices();
      },
    },
    [
      { text: "Brancher l'iPhone et le déverrouiller",
        aside: "Un câble de données — beaucoup de câbles ne font que la charge." },
      { text: "Accepter « Faire confiance à cet ordinateur » sur le téléphone",
        aside: "La demande apparaît sur l'écran de l'iPhone." },
      { text: "Autoriser le Mode développeur quand l'application le demandera",
        aside: "Elle affichera le chemin exact ; l'iPhone redémarre une fois." },
    ]
  );
}

// -- tracé de l'itinéraire -----------------------------------------------------------------

const ROUTE_SOURCE = "lsp-route";

/** Installe la source et les couches du tracé, si elles manquent.
 *
 *  Appelée à la demande *et* sur `style.load`, jamais seulement sur l'événement : si le
 *  style est déjà chargé au moment où l'on attache l'écouteur, l'événement ne reviendra
 *  pas et la couche ne serait jamais posée — le tracé restait alors invisible sans la
 *  moindre erreur.
 *
 *  `style.load` et surtout pas `styledata` : ce dernier se déclenche à chaque modification
 *  de données du style, or l'application des données appelle `setData`, qui émet
 *  précisément un `styledata`. La boucle qui en résultait figeait toute l'interface.
 */
function ensureRouteLayer() {
  if (!map.isStyleLoaded() || map.getSource(ROUTE_SOURCE)) return false;
  map.addSource(ROUTE_SOURCE, { type: "geojson", data: { type: "FeatureCollection", features: [] } });
  // Liseré sombre sous le trait bleu : sans lui, le tracé se perd sur une vue satellite
  // claire ou sur une route déjà bleutée.
  map.addLayer({
    id: `${ROUTE_SOURCE}-casing`,
    type: "line",
    source: ROUTE_SOURCE,
    paint: { "line-color": "#0b1220", "line-width": 8, "line-opacity": 0.6 },
    layout: { "line-cap": "round", "line-join": "round" },
  });
  map.addLayer({
    id: `${ROUTE_SOURCE}-line`,
    type: "line",
    source: ROUTE_SOURCE,
    paint: { "line-color": "#4a9eff", "line-width": 4 },
    layout: { "line-cap": "round", "line-join": "round" },
  });
  return true;
}

/** Applique `ui.route` à la source. Sans effet tant que la couche n'existe pas — elle sera
 *  réappliquée à son installation. */
function applyRoute() {
  const source = map.getSource(ROUTE_SOURCE);
  if (!source) return;
  source.setData(
    ui.route.length < 2
      ? { type: "FeatureCollection", features: [] }
      : {
          type: "Feature",
          geometry: { type: "LineString", coordinates: ui.route.map(([lat, lon]) => [lon, lat]) },
          properties: {},
        }
  );
}

function drawRoute(polyline) {
  ui.route = polyline ?? [];
  ensureRouteLayer();
  applyRoute();
}

/** Cadre la carte sur l'itinéraire entier, pour qu'on le voie d'un coup. */
function fitRoute(polyline) {
  if (polyline.length < 2) return;
  const bounds = polyline.reduce(
    (box, [lat, lon]) => box.extend([lon, lat]),
    new maplibregl.LngLatBounds([polyline[0][1], polyline[0][0]], [polyline[0][1], polyline[0][0]])
  );
  setFollow(false); // cadrer sur le trajet et suivre la position sont contradictoires
  map.fitBounds(bounds, { padding: 60, duration: 700 });
}

// -- joystick analogique -------------------------------------------------------------------

const JOY_TICK_MS = 200;
const JOY_DEADZONE = 0.12;

/** Joystick analogique : direction *et* vitesse.
 *
 *  L'inclinaison du palet donne la fraction de la vitesse de croisière du profil courant —
 *  les constantes viennent du serveur (`list_profiles`) plutôt que d'être recopiées ici,
 *  `data/profiles.yaml` faisant autorité et pouvant être mis à jour hors du binaire (§3.3).
 *
 *  Chaque battement déplace de `vitesse × durée`, ce qui rend le mouvement physiquement
 *  cohérent : tenir le palet à fond en profil « marche » avance à 1,4 m/s, pas à une
 *  vitesse arbitraire d'interface.
 */
/** Déplace la position d'un cap et d'une distance.
 *
 *  Passe par `nudge`, qui décale l'état *désiré* côté serveur plutôt que d'imposer une
 *  position absolue calculée ici : la source de vérité reste unique (§2.4), et une rupture
 *  de lien pendant le déplacement est réparée par le mécanisme habituel.
 */
async function nudge(heading, distanceM) {
  if (!ui.sessionOpen) return;
  try {
    const moved = await call("nudge", { heading, distanceM });
    showCoords(moved.lat, moved.lon);
    followIfNeeded();
  } catch (error) {
    toast(String(error), "error");
    stopJoystick();
  }
}

function joyRadius() {
  return el("joypad").getBoundingClientRect().width / 2;
}

function setKnob(dx, dy) {
  el("joypad-knob").style.transform = `translate(calc(-50% + ${dx}px), calc(-50% + ${dy}px))`;
}

function showSpeed(mps) {
  el("joypad-speed").textContent = `${(mps * 3.6).toFixed(1).replace(".", ",")} km/h`;
}

function cruiseSpeed() {
  return ui.profiles?.[ui.profile]?.v_cruise_mps ?? 1.4;
}

function startJoystick(dx, dy) {
  stopJoystick(false);
  const radius = joyRadius();
  ui.joy = { dx, dy };
  ui.joyTimer = setInterval(() => {
    const magnitude = Math.min(1, Math.hypot(ui.joy.dx, ui.joy.dy) / radius);
    if (magnitude < JOY_DEADZONE) {
      showSpeed(0);
      return;
    }
    // atan2(x, -y) : 0° au nord, sens horaire — la convention des caps, pas celle du
    // repère écran où y croît vers le bas.
    const heading = (Math.atan2(ui.joy.dx, -ui.joy.dy) * 180) / Math.PI;
    const speed = magnitude * cruiseSpeed();
    showSpeed(speed);
    nudge(heading, Math.max(0.2, speed * (JOY_TICK_MS / 1000)));
  }, JOY_TICK_MS);
}

function stopJoystick(recentre = true) {
  clearInterval(ui.joyTimer);
  ui.joyTimer = null;
  if (recentre) {
    setKnob(0, 0);
    showSpeed(0);
    el("joypad").classList.remove("active");
  }
}

function installJoystick() {
  const pad = el("joypad");

  pad.addEventListener("pointerdown", (event) => {
    if (!ui.sessionOpen) {
      toast("Connecter l'iPhone et poser une position d'abord.", "error");
      return;
    }
    // Capture du pointeur : le geste continue même si le curseur sort du palet, ce qui
    // est le comportement attendu d'une manette — sans ça, tirer à fond le relâcherait.
    pad.setPointerCapture(event.pointerId);
    pad.classList.add("active");
    moveJoystick(event);
  });

  pad.addEventListener("pointermove", (event) => {
    if (!pad.hasPointerCapture(event.pointerId)) return;
    moveJoystick(event);
  });

  for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
    pad.addEventListener(type, () => stopJoystick());
  }

  document.addEventListener("keydown", (event) => {
    const heading = KEY_HEADINGS[event.key];
    // Ignoré pendant une saisie : les flèches y déplacent le curseur, pas l'iPhone.
    if (heading === undefined || event.repeat) return;
    if (["INPUT", "SELECT", "TEXTAREA"].includes(document.activeElement?.tagName)) return;
    event.preventDefault();
    nudge(heading, Math.max(0.5, cruiseSpeed() * (JOY_TICK_MS / 1000)));
  });
}

function moveJoystick(event) {
  const rect = el("joypad").getBoundingClientRect();
  const radius = rect.width / 2;
  let dx = event.clientX - (rect.left + radius);
  let dy = event.clientY - (rect.top + radius);
  const distance = Math.hypot(dx, dy);
  if (distance > radius) {
    // Borné au disque : au-delà, l'inclinaison n'aurait plus de sens et la vitesse
    // dépasserait celle du profil.
    dx *= radius / distance;
    dy *= radius / distance;
  }
  setKnob(dx, dy);
  if (ui.joyTimer) ui.joy = { dx, dy };
  else startJoystick(dx, dy);
}

const KEY_HEADINGS = { ArrowUp: 0, ArrowRight: 90, ArrowDown: 180, ArrowLeft: 270 };

async function loadProfiles() {
  try {
    ui.profiles = await call("list_profiles");
  } catch {
    // Sans les constantes, le joystick retombe sur la vitesse de marche : dégradé, mais
    // utilisable, plutôt qu'inerte.
  }
}

// -- favoris -------------------------------------------------------------------------------

async function refreshFavorites() {
  try {
    const favorites = await call("list_favorites");
    const container = el("favorites");
    container.replaceChildren();
    for (const favorite of favorites) {
      const chip = document.createElement("button");
      chip.className = "fav";
      chip.textContent = favorite.name;
      chip.title = `${favorite.lat.toFixed(5)}, ${favorite.lon.toFixed(5)}`;
      chip.addEventListener("click", () => {
        showCoords(favorite.lat, favorite.lon);
        map.flyTo({ center: [favorite.lon, favorite.lat], zoom: 16, speed: 1.2 });
        if (ui.simulating) apply();
      });

      const remove = document.createElement("span");
      remove.className = "remove";
      remove.textContent = "×";
      remove.title = "Supprimer";
      remove.addEventListener("click", async (event) => {
        event.stopPropagation(); // sinon le clic sélectionne aussi le favori qu'on supprime
        await call("delete_favorite", { id: favorite.id });
        refreshFavorites();
      });
      chip.appendChild(remove);
      container.appendChild(chip);
    }
  } catch {
    // Serveur absent : le panneau de santé le signale déjà, inutile d'en rajouter.
  }
}

async function addFavorite() {
  let target;
  try {
    target = coords();
  } catch (error) {
    toast(error.message, "error");
    return;
  }
  try {
    await call("add_favorite", { ...target, name: el("favorite-name").value });
    el("favorite-name").value = "";
    refreshFavorites();
  } catch (error) {
    toast(String(error), "error");
  }
}

// -- historique ----------------------------------------------------------------------------

function formatWhen(epochSeconds) {
  return new Date(epochSeconds * 1000).toLocaleString("fr-FR", {
    day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit",
  });
}

async function refreshHistory() {
  try {
    const entries = await call("list_history", { limit: 20 });
    const list = el("history");
    list.replaceChildren();
    for (const entry of entries) {
      const row = document.createElement("div");
      row.className = "dl-row";
      const when = document.createElement("dt");
      when.textContent = formatWhen(entry.started_at);
      const leader = document.createElement("div");
      leader.className = "leader";
      const value = document.createElement("dd");
      value.textContent = entry.duration_s === null
        ? "en cours"
        : `${humanDuration(entry.duration_s)} · ${entry.outages} rupture(s)`;
      if (entry.outages > 0) value.style.color = "var(--warn)";
      row.append(when, leader, value);
      list.appendChild(row);
    }
  } catch {
    // idem : l'absence de serveur est déjà signalée ailleurs.
  }
}

async function clearHistory() {
  try {
    const result = await call("clear_history", {});
    toast(`${result.deleted} entrée(s) supprimée(s).`, "ok");
    refreshHistory();
  } catch (error) {
    toast(String(error), "error");
  }
}

// -- GPX -----------------------------------------------------------------------------------



// -- recherche --------------------------------------------------------------------------

async function search(event) {
  event.preventDefault();
  const query = el("search").value.trim();
  if (!query) return;
  try {
    const place = await call("geocode", { query });
    showCoords(place.lat, place.lon);
    map.flyTo({ center: [place.lon, place.lat], zoom: 16, speed: 1.2 });
    // On place le marqueur sans simuler : déplacer l'appareil reste un geste explicite.
    toast(place.label, "ok");
  } catch (error) {
    toast(String(error), "error");
  }
}

// -- suivi de la position ------------------------------------------------------------------

/** Recentre la carte sur la position simulée et l'y maintient.
 *
 *  Utile dès que la position bouge seule — joystick tenu, trajet en lecture — où
 *  recentrer à la main à chaque instant serait intenable. Le suivi se coupe dès que
 *  l'utilisateur déplace la carte lui-même : lutter contre son geste serait le pire
 *  comportement possible.
 */
function toggleFollow() {
  setFollow(!ui.follow);
  if (ui.follow) recentre({ speed: 1.4 });
}

function setFollow(on) {
  ui.follow = on;
  el("follow").setAttribute("aria-pressed", String(on));
  el("follow").title = on ? "Suivi actif — cliquer pour libérer la carte" : "Suivre la position simulée";
}

function recentre(options = {}) {
  const lat = Number.parseFloat(el("lat").value);
  const lon = Number.parseFloat(el("lon").value);
  if (!Number.isFinite(lat) || !Number.isFinite(lon)) return;
  map.easeTo({ center: [lon, lat], duration: 300, ...options });
}

/** Suit la position si le suivi est actif. Appelé à chaque déplacement. */
function followIfNeeded() {
  if (ui.follow) recentre({ duration: 200 });
}

// -- trajet -----------------------------------------------------------------------------

async function planRoute() {
  const to = el("trip-to").value.trim();
  if (!to) {
    toast("Renseigner une arrivée.", "error");
    return;
  }
  // Départ vide : on part de là où l'on est déjà. Obliger à ressaisir une position qu'on
  // vient de poser sur la carte n'apporte rien, et c'est le cas le plus courant.
  let from = el("trip-from").value.trim();
  if (!from) {
    try {
      const here = coords();
      from = `${here.lat.toFixed(6)},${here.lon.toFixed(6)}`;
    } catch (error) {
      toast("Renseigner un départ, ou poser une position sur la carte.", "error");
      return;
    }
  }
  el("plan").disabled = true;
  el("plan").textContent = "Calcul…";
  try {
    const plan = await call("plan_route", {
      from,
      to,
      profile: ui.profile,
      jitter: el("jitter").value,
    });
    ui.planned = plan;
    el("play").disabled = false;
    el("trip-progress").hidden = false;
    drawRoute(plan.polyline ?? []);
    fitRoute(plan.polyline ?? []);
    toast(
      plan.direct ? "Trajet direct, en ligne droite." : "Itinéraire tracé.",
      plan.direct ? "" : "ok",
      humanDuration(plan.duration_s)
    );
  } catch (error) {
    ui.planned = null;
    el("play").disabled = true;
    drawRoute([]);
    toast(String(error), "error");
  } finally {
    el("plan").disabled = false;
    el("plan").textContent = "Calculer et tracer";
  }
}


async function togglePlay() {
  const playing = el("play").dataset.playing === "true";
  try {
    if (playing) {
      await call("pause");
    } else {
      if (!ui.sessionOpen) await apply(); // la lecture exige une session ouverte
      await call("play", { speedFactor: ui.speed });
    }
  } catch (error) {
    toast(String(error), "error");
  }
  refreshStatus();
}

/** Choisit la vitesse de lecture.
 *
 *  Contrôle segmenté et non bascule : un bouton « ×2 » seul ne disait pas si
 *  l'accélération était active ou si le clic allait l'activer. Ici l'option en surbrillance
 *  est l'état courant, sans ambiguïté possible.
 */
async function setSpeedFactor(factor) {
  ui.speed = factor;
  setPressed(el("speeds"), "speed", String(factor));
  // Appliqué à chaud si la lecture tourne : changer de vitesse ne doit pas obliger à
  // relancer le trajet depuis le début.
  if (el("play").dataset.playing !== "true") return;
  try {
    await call("play", { speedFactor: factor });
  } catch (error) {
    toast(String(error), "error");
  }
}

function humanDuration(seconds) {
  if (!Number.isFinite(seconds)) return "—";
  const m = Math.floor(seconds / 60);
  const s = Math.round(seconds % 60);
  return m > 0 ? `${m} min ${String(s).padStart(2, "0")} s` : `${s} s`;
}

// -- transport ---------------------------------------------------------------------------

const TRANSPORT_LABELS = {
  usb: "Connexion par câble uniquement.",
  wifi: "Connexion sans fil uniquement.",
  auto: "Câble s'il est branché, sans fil sinon.",
};

const DEVICE_HINT_ABSENT_WIFI =
  "Aucun iPhone joignable. En sans-fil, l'appareil doit être réveillé et sur le même réseau.";

/** Préférence de lien. Distincte du lien *effectif*, affiché en pastille sur l'appareil :
 *  tant qu'on n'est pas connecté, une préférence n'est qu'un souhait. */
async function setTransport(value) {
  try {
    const result = await call("set_transport", { transport: value });
    showTransport(result.transport);
    // La liste est relue immédiatement côté serveur : on l'affiche sans attendre le
    // prochain battement. Seule une session *déjà ouverte* garde son lien — on ne le
    // signale donc que dans ce cas, au lieu d'un avertissement systématique.
    applyDeviceState(result.devices ?? [], null, ui.sessionOpen);
    toast(TRANSPORT_LABELS[result.transport] ?? result.transport, "ok");
  } catch (error) {
    toast(String(error), "error");
  }
}

function showTransport(value) {
  setPressed(el("transports"), "transport", value);
}

function showLink(link) {
  const badge = el("device-link");
  if (!link) {
    badge.hidden = true;
    return;
  }
  badge.hidden = false;
  badge.textContent = link;
  badge.classList.toggle("wireless", link !== "USB");
}

// -- appareil et statut ------------------------------------------------------------------

const DEVICE_HINT_DEFAULT = "Branchez un iPhone et déverrouillez-le.";

/** Reflète l'appareil et la session dans un seul endroit, pour que les boutons ne
 *  puissent pas se contredire. */
function applyDeviceState(devices, connected, sessionOpen) {
  const present = devices.length > 0;
  const device = connected ?? devices[0] ?? null;

  // Proposé uniquement quand un lien USB existe : l'association ne se rétablit que par là.
  el("prepare-wifi").hidden = !devices.some((d) => d.link === "USB");
  el("connect").hidden = sessionOpen;
  el("connect").disabled = !present || sessionOpen;
  el("disconnect").hidden = !sessionOpen;

  if (sessionOpen && connected) {
    setDevice({
      dot: "var(--ok)",
      name: connected.name,
      os: `iOS ${connected.product_version}`,
      hint: ui.simulating ? "Position simulée maintenue." : "Connecté — aucune position imposée.",
    });
    showLink(connected.link);
    hideOverlay();
    return;
  }
  if (present) {
    setDevice({
      dot: "var(--warn)",
      name: device.name,
      os: `iOS ${device.product_version}`,
      hint: `Appareil détecté en ${device.link}, pas encore connecté.`,
    });
    showLink(device.link);
    hideOverlay();
    return;
  }
  setDevice({
    dot: "var(--text-3)",
    name: "Aucun iPhone détecté",
    os: "—",
    hint: el("transports").querySelector('[data-transport="usb"][aria-pressed="true"]')
      ? DEVICE_HINT_DEFAULT
      : DEVICE_HINT_ABSENT_WIFI,
  });
  showLink(null);
  maybeDiagnoseWireless();
}

/** Lance le diagnostic sans fil de lui-même après une absence prolongée.
 *
 *  L'utilisateur ne pensera pas à cliquer « Diagnostiquer » : de son point de vue, son
 *  téléphone est allumé et l'application dit simplement « aucun appareil ». Un seul
 *  déclenchement par période d'absence, sinon on relancerait une sonde réseau chaque
 *  seconde pour rien.
 */
function maybeDiagnoseWireless() {
  if (ui.diagnosing || ui.diagnosedAbsence) return;
  if (el("transports").querySelector('[data-transport="usb"][aria-pressed="true"]')) return;
  ui.diagnosing = true;
  setTimeout(async () => {
    ui.diagnosing = false;
    // Rien n'est apparu entre-temps : c'est le moment d'expliquer pourquoi.
    if ((ui.devicesSeen ?? 0) > 0) return;
    ui.diagnosedAbsence = true;
    try {
      await diagnoseWireless();
    } catch {
      // Le diagnostic est une aide, pas une fonction : son échec ne regarde personne.
    }
  }, 6000);
}

async function refreshDevices() {
  try {
    const devices = await call("list_devices", { force: true });
    if (!devices.length) {
      setDevice({ dot: "var(--text-3)", name: "Aucun iPhone détecté", os: "—", hint: DEVICE_HINT_DEFAULT });
      showLink(null);
      showOverlay(
        "Aucun appareil connecté",
        "Branchez un iPhone, déverrouillez-le, puis autorisez cet ordinateur.",
        ""
      );
      return;
    }
    const device = devices[0];
    setDevice({
      dot: "var(--ok)",
      name: device.name,
      os: `iOS ${device.product_version}`,
      hint: `Appareil joignable en ${device.link}. La position sera maintenue par le serveur tant que la session reste ouverte.`,
    });
    showLink(device.link);
    hideOverlay();
  } catch (error) {
    setDevice({ dot: "var(--bad)", name: "Serveur injoignable", os: "—", hint: String(error) });
    showOverlay("Serveur injoignable", String(error), "");
  }
}

function setDevice({ dot, name, os, hint }) {
  el("device-dot").style.background = dot;
  el("device-name").textContent = name;
  el("device-os").textContent = os;
  el("device-hint").textContent = hint;
}

function showOverlay(title, body, meta, action, steps) {
  el("overlay-title").textContent = title;
  el("overlay-body").textContent = body;
  el("overlay-meta").textContent = meta ?? "";

  // Les étapes sont l'action attendue de l'utilisateur : elles vont dans le corps, pas en
  // note de bas de page. Rendues jusqu'ici avec le style « meta » — petit, grisé — elles
  // se lisaient comme un détail technique.
  const list = el("overlay-steps");
  list.replaceChildren();
  list.hidden = !steps?.length;
  for (const step of steps ?? []) {
    const item = document.createElement("li");
    if (typeof step === "string") {
      item.textContent = step;
    } else {
      item.textContent = step.text;
      const aside = document.createElement("span");
      aside.className = "aside";
      aside.textContent = step.aside;
      item.appendChild(aside);
    }
    list.appendChild(item);
  }
  const button = el("overlay-action");
  if (action) {
    button.textContent = action.label;
    button.onclick = action.run;
    button.hidden = false;
  } else {
    button.hidden = true;
  }
  el("overlay").hidden = false;
}

function hideOverlay() {
  el("overlay").hidden = true;
}

/** Le mode développeur désactivé est l'obstacle réel n°1 : guider, pas gronder.
 *
 * Appelé depuis le chemin d'erreur de `connect`, et non depuis un écouteur global de
 * rejets de promesses : n'importe quelle erreur sans rapport y déclencherait le guide.
 */
function handleDeviceError(message) {
  if (ui.lastError === message) return;
  ui.lastError = message;
  if (/développeur/i.test(message)) {
    el("device-guide").hidden = false;
    setDevice({
      dot: "var(--warn)",
      name: el("device-name").textContent,
      os: el("device-os").textContent,
      hint: "Appareil reconnu, mais le Mode développeur est désactivé. C'est un réglage iOS, à activer une seule fois.",
    });
    showOverlay(
      "Un réglage à activer sur l'iPhone",
      "iOS demande d'autoriser le Mode développeur pour accepter une position simulée. " +
        "C'est à faire une seule fois.",
      "",
      { label: "J'ai activé le réglage", run: () => { hideOverlay(); ui.lastError = null; refreshDevices(); } },
      [
        { text: "Sur l'iPhone : Réglages → Confidentialité et sécurité → Mode développeur",
          aside: "L'entrée vient d'être rendue visible : elle est absente tant qu'un ordinateur ne l'a pas demandée." },
        "Activer le réglage, puis redémarrer l'iPhone",
        { text: "Après le redémarrage, confirmer « Activer »",
          aside: "Revenir ensuite ici et relancer la connexion." },
      ]
    );
  }
}

// [libellé d'état, style, libellé du bouton, le bouton arrête-t-il la simulation ?]
const SIM_STATES = {
  idle: ["Position réelle", "", "Simuler cette position", false],
  connecting: ["Connexion…", "warn", "Connexion…", false],
  // Connecté n'est pas simulé : le lien est ouvert, l'appareil garde sa vraie position
  // tant qu'on ne lui en impose pas une autre.
  connected: ["Connecté — position réelle", "", "Simuler cette position", false],
  simulating: ["Simulation active", "live", "Arrêter la simulation", true],
  recovering: ["Reprise du lien…", "warn", "Arrêter la simulation", true],
  stopped: ["Position réelle", "", "Simuler cette position", false],
  busy: ["Connexion…", "warn", "Connexion…", false],
};

function showSimulationState(state, hasDevice) {
  const [label, kind, action, stopping] = SIM_STATES[state] ?? SIM_STATES.idle;
  el("sim-state").className = `sim-state ${kind}`;
  el("sim-state-text").textContent = label;
  el("apply").textContent = action;
  el("apply").classList.toggle("stop", stopping);
  el("apply").disabled = !hasDevice && !stopping;
  el("apply-hint").textContent = stopping
    ? "Cliquer sur la carte déplace la position simulée."
    : "Cliquer sur la carte place le marqueur.";
}

const CHIP = {
  busy: ["Connexion en cours", "warn"],
  idle: ["Inactive", ""],
  connecting: ["Connexion", "warn"],
  simulating: ["Position tenue", "ok"],
  recovering: ["Reprise en cours", "warn"],
  stopped: ["Terminée", ""],
};

async function refreshStatus() {
  try {
    const status = await call("status");
    // « busy » signifie que le serveur travaille (connexion, montage du DDI) et n'a pas pu
    // répondre dans le délai court que `status` s'impose. Ce n'est pas un état de session :
    // on affiche l'activité sans écraser ce qu'on savait, et surtout sans figer l'interface.
    if (status.busy) {
      el("health-chip").textContent = CHIP.busy[0];
      el("health-chip").className = `chip ${CHIP.busy[1]}`;
      el("r-state").textContent = "connexion…";
      showSimulationState("busy", true);
      return;
    }
    ui.sessionOpen = status.state !== "idle" && status.state !== "stopped";
    ui.simulating = status.state === "simulating" || status.state === "recovering";

    const [label, kind] = CHIP[status.state] ?? [status.state, ""];
    el("health-chip").textContent = label;
    el("health-chip").className = `chip ${kind}`;

    el("h-state").textContent = status.state;
    el("h-asserts").textContent = status.asserts.toLocaleString("fr-FR");
    el("h-outages").textContent = status.outages;
    el("h-worst").textContent = status.outages ? `${status.worst_outage_s.toFixed(2)} s` : "—";
    el("h-outages").style.color = status.outages ? "var(--ok)" : "";

    el("r-state").textContent = label.toLowerCase();
    el("r-hz").textContent = `${status.heartbeat_hz} Hz`;
    showSimulationState(status.state, (status.devices ?? []).length > 0 || ui.sessionOpen);

    if (status.transport) showTransport(status.transport);
    // La liste vient de la veille du serveur : brancher ou débrancher se voit sans que
    // l'interface n'ait rien à interroger elle-même.
    ui.devicesSeen = (status.devices ?? []).length;
    if (ui.devicesSeen > 0) ui.diagnosedAbsence = false; // réarmé pour la prochaine absence
    applyDeviceState(status.devices ?? [], status.device, ui.sessionOpen);

    const playback = status.playback ?? {};
    const playing = playback.state === "playing";
    el("play").dataset.playing = String(playing);
    el("play").textContent = playing ? "Mettre en pause" : "Lancer le trajet";
    el("play").disabled = !playback.samples;
    if (playback.samples) {
      el("trip-progress").hidden = false;
      el("trip-progress-value").textContent =
        `${Math.round((playback.progress ?? 0) * 100)} % · ${humanDuration(playback.elapsed_s)}`;
    }
    if (status.desired) {
      showCoordsQuiet(status.desired.lat, status.desired.lon);
      // Suit aussi la lecture d'un trajet, où la position avance sans geste de l'utilisateur.
      followIfNeeded();
    }
  } catch (error) {
    el("health-chip").textContent = "Serveur absent";
    el("health-chip").className = "chip bad";
    el("r-state").textContent = "serveur absent";
    ui.sessionOpen = false;
    showSimulationState("idle", false);
  }
}

/** Reflète la position que le serveur impose, sans écraser une saisie en cours. */
function showCoordsQuiet(lat, lon) {
  if (document.activeElement === el("lat") || document.activeElement === el("lon")) return;
  showCoords(lat, lon);
}

// -- thème -------------------------------------------------------------------------------

function setTheme(name) {
  document.documentElement.dataset.theme = name;
  for (const button of document.querySelectorAll("[data-theme-set]")) {
    button.setAttribute("aria-pressed", String(button.dataset.themeSet === name));
  }
  try {
    localStorage.setItem("locspoof.theme", name);
  } catch {
    // Stockage indisponible : le thème vaut pour la session, ce n'est pas bloquant.
  }
}

// -- démarrage ---------------------------------------------------------------------------

window.addEventListener("DOMContentLoaded", () => {
  let stored = "dark";
  try {
    stored = localStorage.getItem("locspoof.theme") || "dark";
  } catch {}
  setTheme(stored);

  initMap();
  showCoords(48.8584, 2.2945);

  el("search-form").addEventListener("submit", search);
  el("apply").addEventListener("click", primaryAction);
  el("connect").addEventListener("click", connectDevice);
  el("disconnect").addEventListener("click", release);
  el("prepare-wifi").addEventListener("click", prepareWireless);
  el("diagnose-wifi").addEventListener("click", diagnoseWireless);
  el("recheck").addEventListener("click", () => { ui.lastError = null; refreshDevices(); });
  for (const button of el("transports").querySelectorAll("button")) {
    button.addEventListener("click", () => setTransport(button.dataset.transport));
  }
  el("plan").addEventListener("click", planRoute);
  el("play").addEventListener("click", togglePlay);
  for (const button of el("speeds").querySelectorAll("button")) {
    button.addEventListener("click", () => setSpeedFactor(Number(button.dataset.speed)));
  }

  for (const button of el("basemaps").querySelectorAll("button")) {
    button.addEventListener("click", () => setBasemap(button.dataset.basemap));
  }
  for (const button of el("profiles").querySelectorAll("button")) {
    button.addEventListener("click", () => {
      ui.profile = button.dataset.profile;
      setPressed(el("profiles"), "profile", ui.profile);
    });
  }
  for (const button of document.querySelectorAll("[data-theme-set]")) {
    button.addEventListener("click", () => setTheme(button.dataset.themeSet));
  }

  installJoystick();
  el("favorite-add").addEventListener("click", addFavorite);
  el("history-clear").addEventListener("click", clearHistory);
  el("follow").addEventListener("click", toggleFollow);

  showWelcomeIfFirstRun();
  refreshDevices();
  refreshStatus();
  refreshFavorites();
  refreshHistory();
  loadProfiles();
  setInterval(refreshStatus, STATUS_POLL_MS);
  // L'historique change à chaque session : rafraîchi plus lentement que le statut, mais
  // sans obliger l'utilisateur à rouvrir l'application pour le voir.
  setInterval(refreshHistory, 10000);
});
