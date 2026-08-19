// LocSpoof Pro — interface Tauri.
//
// Ce processus ne parle jamais à l'iPhone : il relaie des appels JSON-RPC vers le serveur
// Python (`locspoof serve`), qui détient l'état désiré et garde la session DVT ouverte.
// C'est la frontière du §3.1 — une rupture de protocole iOS ne touche pas à ce code.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde_json::{json, Value};
use tauri::Manager;
use tauri_plugin_shell::process::CommandChild;
use tauri_plugin_shell::ShellExt;
use std::io::{BufRead, BufReader, Read, Write};
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Mutex;
use std::time::Duration;

#[cfg(unix)]
use std::os::unix::net::UnixStream;
#[cfg(windows)]
use std::net::TcpStream;

static REQUEST_ID: AtomicU64 = AtomicU64::new(0);

/// Point d'entrée du serveur, aligné sur `locspoof.rpc.transport`.
///
/// Deux transports, parce que Windows n'a pas de socket Unix exploitable ici : socket Unix
/// protégé par ses permissions ailleurs, et sur Windows un port sur 127.0.0.1 gardé par un
/// jeton. Le jeton rétablit la frontière de confiance que les permissions du socket
/// assurent : sans lui, n'importe quel processus de la machine pourrait piloter la
/// position de l'appareil.
#[cfg(unix)]
fn endpoint_path() -> PathBuf {
    let base = std::env::var("XDG_RUNTIME_DIR").unwrap_or_else(|_| "/tmp".to_string());
    PathBuf::from(base).join("locspoof.sock")
}

#[cfg(windows)]
fn endpoint_path() -> PathBuf {
    let base = std::env::var("LOCALAPPDATA").unwrap_or_else(|_| ".".to_string());
    PathBuf::from(base).join("LocSpoof").join("endpoint.json")
}

/// Flux ouvert vers le serveur, quel que soit le transport.
trait Channel: Read + Write + Send {}
#[cfg(unix)]
impl Channel for UnixStream {}
#[cfg(windows)]
impl Channel for TcpStream {}

#[cfg(unix)]
fn open_channel() -> Result<Box<dyn Channel>, String> {
    let path = endpoint_path();
    let stream = UnixStream::connect(&path).map_err(|e| {
        format!("serveur injoignable sur {} ({e}).", path.display())
    })?;
    stream
        .set_read_timeout(Some(Duration::from_secs(180)))
        .map_err(|e| e.to_string())?;
    Ok(Box::new(stream))
}

#[cfg(windows)]
fn open_channel() -> Result<Box<dyn Channel>, String> {
    let path = endpoint_path();
    let raw = std::fs::read_to_string(&path)
        .map_err(|e| format!("serveur injoignable ({} : {e}).", path.display()))?;
    let details: Value = serde_json::from_str(&raw).map_err(|e| e.to_string())?;
    let port = details["port"].as_u64().ok_or("port absent du point d'entrée")?;
    let token = details["token"].as_str().ok_or("jeton absent du point d'entrée")?;

    let mut stream = TcpStream::connect(("127.0.0.1", port as u16))
        .map_err(|e| format!("serveur injoignable sur le port {port} ({e}).", ))?;
    stream
        .set_read_timeout(Some(Duration::from_secs(180)))
        .map_err(|e| e.to_string())?;
    // Le jeton d'abord : le serveur ferme la connexion sans lui.
    writeln!(stream, "{token}").map_err(|e| e.to_string())?;
    stream.flush().map_err(|e| e.to_string())?;
    Ok(Box::new(stream))
}

/// Un aller-retour JSON-RPC. Une connexion par appel : le coût est négligeable sur un
/// socket local, et ça évite d'avoir à gérer la reconnexion d'un flux persistant côté UI.
fn rpc_call(method: &str, params: Value) -> Result<Value, String> {
    let mut channel = open_channel().map_err(|e| format!("{e} Démarrer `locspoof serve`."))?;

    let id = REQUEST_ID.fetch_add(1, Ordering::Relaxed);
    let request = json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params});
    writeln!(channel, "{request}").map_err(|e| e.to_string())?;
    channel.flush().map_err(|e| e.to_string())?;

    let mut line = String::new();
    BufReader::new(channel)
        .read_line(&mut line)
        .map_err(|e| e.to_string())?;
    if line.trim().is_empty() {
        return Err("réponse vide du serveur".into());
    }

    let response: Value = serde_json::from_str(&line).map_err(|e| e.to_string())?;
    if let Some(error) = response.get("error") {
        // Le message du serveur est déjà actionnable (« déverrouillez l'iPhone ») : on le
        // remonte tel quel plutôt que de le reformuler en perdant l'information.
        return Err(error
            .get("message")
            .and_then(Value::as_str)
            .unwrap_or("erreur inconnue")
            .to_string());
    }
    Ok(response.get("result").cloned().unwrap_or(Value::Null))
}

#[tauri::command]
fn status() -> Result<Value, String> {
    rpc_call("status", json!({}))
}

#[tauri::command]
fn list_devices(force: Option<bool>) -> Result<Value, String> {
    rpc_call("list_devices", json!({ "force": force.unwrap_or(false) }))
}

#[tauri::command]
fn connect(lat: Option<f64>, lon: Option<f64>, udid: Option<String>) -> Result<Value, String> {
    // Coordonnées facultatives : sans elles, on n'ouvre que le lien.
    rpc_call("connect", json!({"lat": lat, "lon": lon, "udid": udid}))
}

#[tauri::command]
fn set_location(lat: f64, lon: f64) -> Result<Value, String> {
    rpc_call("set_location", json!({"lat": lat, "lon": lon}))
}

#[tauri::command]
fn clear() -> Result<Value, String> {
    rpc_call("clear", json!({}))
}

#[tauri::command]
fn disconnect() -> Result<Value, String> {
    rpc_call("disconnect", json!({}))
}

#[tauri::command]
fn geocode(query: String) -> Result<Value, String> {
    rpc_call("geocode", json!({ "query": query }))
}

#[tauri::command]
fn plan_route(from: String, to: String, profile: String, jitter: String) -> Result<Value, String> {
    // Le calcul d'itinéraire interroge le géocodeur puis le moteur de routage : c'est de
    // loin l'appel le plus lent, d'où le timeout généreux du transport.
    rpc_call(
        "plan_route",
        json!({"from": from, "to": to, "profile": profile, "jitter": jitter}),
    )
}

#[tauri::command]
fn play(speed_factor: f64) -> Result<Value, String> {
    rpc_call("play", json!({ "speed_factor": speed_factor }))
}

#[tauri::command]
fn list_profiles() -> Result<Value, String> {
    rpc_call("list_profiles", json!({}))
}

#[tauri::command]
fn plan_waypoints(waypoints: Vec<Vec<f64>>, profile: String, jitter: String) -> Result<Value, String> {
    rpc_call(
        "plan_waypoints",
        json!({"waypoints": waypoints, "profile": profile, "jitter": jitter}),
    )
}

#[tauri::command]
fn nudge(heading: f64, distance_m: f64) -> Result<Value, String> {
    rpc_call("nudge", json!({"heading": heading, "distance_m": distance_m}))
}

#[tauri::command]
fn add_favorite(name: String, lat: f64, lon: f64) -> Result<Value, String> {
    rpc_call("add_favorite", json!({"name": name, "lat": lat, "lon": lon}))
}

#[tauri::command]
fn list_favorites() -> Result<Value, String> {
    rpc_call("list_favorites", json!({}))
}

#[tauri::command]
fn delete_favorite(id: i64) -> Result<Value, String> {
    rpc_call("delete_favorite", json!({ "id": id }))
}

#[tauri::command]
fn list_history(limit: Option<i64>) -> Result<Value, String> {
    rpc_call("list_history", json!({ "limit": limit.unwrap_or(50) }))
}

#[tauri::command]
fn clear_history() -> Result<Value, String> {
    rpc_call("clear_history", json!({}))
}

#[tauri::command]
fn diagnose_wireless() -> Result<Value, String> {
    rpc_call("diagnose_wireless", json!({}))
}

#[tauri::command]
fn prepare_wireless() -> Result<Value, String> {
    rpc_call("prepare_wireless", json!({}))
}

#[tauri::command]
fn set_transport(transport: String) -> Result<Value, String> {
    rpc_call("set_transport", json!({ "transport": transport }))
}

#[tauri::command]
fn pause() -> Result<Value, String> {
    rpc_call("pause", json!({}))
}

/// Poignée sur le serveur embarqué, pour pouvoir l'arrêter à la fermeture.
struct Sidecar(Mutex<Option<CommandChild>>);

/// Le serveur écoute-t-il déjà ?
///
/// Un développeur peut avoir lancé `locspoof serve` à la main. Dans ce cas, démarrer le
/// serveur embarqué échouerait sur un socket déjà pris — et surtout, tuerait la session en
/// cours au moment où l'application se ferme. On réutilise donc l'instance existante.
fn server_already_running() -> bool {
    open_channel().is_ok()
}

fn spawn_sidecar(app: &tauri::AppHandle) -> Option<CommandChild> {
    if server_already_running() {
        eprintln!("serveur déjà en écoute, réutilisé tel quel");
        return None;
    }
    match app.shell().sidecar("locspoofd") {
        Ok(command) => match command.spawn() {
            Ok((_rx, child)) => Some(child),
            Err(error) => {
                eprintln!("impossible de démarrer le serveur embarqué : {error}");
                None
            }
        },
        Err(error) => {
            eprintln!("serveur embarqué introuvable : {error}");
            None
        }
    }
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_shell::init())
        .setup(|app| {
            let child = spawn_sidecar(app.handle());
            app.manage(Sidecar(Mutex::new(child)));
            Ok(())
        })
        .on_window_event(|window, event| {
            if let tauri::WindowEvent::Destroyed = event {
                // Arrêter le serveur rend la position réelle à l'appareil. Le laisser
                // tourner après la fermeture de la fenêtre laisserait une simulation
                // active sans aucune interface pour l'arrêter.
                if let Some(state) = window.app_handle().try_state::<Sidecar>() {
                    if let Some(child) = state.0.lock().unwrap().take() {
                        let _ = child.kill();
                    }
                }
            }
        })
        .invoke_handler(tauri::generate_handler![
            status,
            list_devices,
            connect,
            set_location,
            clear,
            disconnect,
            geocode,
            plan_route,
            play,
            pause,
            set_transport,
            prepare_wireless,
            diagnose_wireless,
            nudge,
            plan_waypoints,
            list_profiles,
            add_favorite,
            list_favorites,
            delete_favorite,
            list_history,
            clear_history
        ])
        .run(tauri::generate_context!())
        .expect("échec du démarrage de l'interface");
}
