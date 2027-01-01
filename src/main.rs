#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]
//! CoreGauge — Windows companion GUI for the CoreGauge PC-monitor agent.
//! Rust + Slint: single small exe, minimal RAM footprint.
//! Talks HTTP to the agent (default 127.0.0.1:8770), auto-discovers agent config.

slint::include_modules!();

mod api;
mod cputemp;
mod discover;
mod lan;
mod pairing;
mod store;
mod update;
mod viewlink;

use api::{AgentClient, Gpu, Premium, Snapshot};
use lan::lan_ip;
use std::collections::VecDeque;
use std::os::windows::process::CommandExt;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use slint::{Color, Model, ModelRc, SharedString, Timer, TimerMode, VecModel};
// The app theme is a user choice independent of the OS, but the Fluent widget
// palette follows the context color scheme that the winit backend syncs from
// the OS theme. This is the same write path the backend itself uses
// (WindowInner::from_pub(..).context().set_color_scheme(..)). It lives in
// slint's private_unstable_api — a version bump may move it, and the build
// then fails loudly (fallback: custom-drawn controls).
use slint::private_unstable_api::re_exports::{ColorScheme, WindowInner};

/// Settings the user can edit in the Setup dialog; persisted next to the exe.
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
#[serde(default)]
struct Settings {
    host: String,
    port: u16,
    token: String,
    poll_ms: u64,
    /// Mirrors the agent's config flags (read-only, from config.json) so the
    /// UI can hide controls the agent would refuse anyway. The agent remains
    /// the source of truth — a remote agent still answers 403 when disabled.
    enable_kill: bool,
    enable_power: bool,
    /// True when the HKCU Run key points at this exe (registry = source of truth).
    start_with_windows: bool,
    /// Light interface palette (Setup toggle; persisted in pulsewin.json).
    light_theme: bool,
    /// "Monitor another PC" opt-in (Setup toggle; persisted in pulsewin.json).
    /// When false the app ALWAYS talks to the local agent (127.0.0.1) — any
    /// remote host in a discovered config is ignored until it is enabled.
    remote: bool,
    /// Installed copies only: install new releases without asking.
    auto_update: bool,
    #[serde(default)]
    last_update_check: Option<u64>,
    /// The CPU temperature pop-up was answered; Setup keeps offering it.
    cpu_temp_asked: bool,
    /// Optional inline relay credentials returned by LAN `POST /pair` when the
    /// remote host agent has a registered relay (remote mode only).
    #[serde(default)]
    relay_url: Option<String>,
    #[serde(default)]
    relay_device_token: Option<String>,
    #[serde(default)]
    relay_agent_id: Option<String>,
}

impl Default for Settings {
    fn default() -> Self {
        Self {
            host: "127.0.0.1".into(),
            port: 8770,
            token: String::new(),
            // 3 s default (raised from 2 s, 2026-12-13 RAM pass): the agent
            // samples at ~1.2 s internally, so a 3 s UI refresh is still fresh
            // while cutting poller allocations + gauge re-renders by a third.
            poll_ms: 3000,
            enable_kill: true,
            enable_power: true,
            start_with_windows: false,
            light_theme: false,
            remote: false,
            auto_update: true,
            last_update_check: None,
            cpu_temp_asked: false,
            relay_url: None,
            relay_device_token: None,
            relay_agent_id: None,
        }
    }
}

/// State shared between the poller thread and the UI timer.
#[derive(Default)]
struct Shared {
    /// Wrapped in Arc so the 1 Hz UI timer can read it without deep-cloning
    /// ~100 process entries every tick (allocation churn grew the heap).
    latest: Option<Arc<Snapshot>>,
    connected: bool,
    /// Agent's relay link from /health; None = no relay or agent offline.
    relay: Option<bool>,
    /// Last Premium state the relay pushed to the agent (via /health).
    premium: Option<Premium>,
    last_error: String,
    /// One-shot message for the setup dialog (set from poller/test thread).
    notice: Option<String>,
    /// Transient toast (kill/power result) + expiry instant.
    action_msg: Option<(String, Instant)>,
    /// Bumped by the poller on every new snapshot; the UI timer re-renders
    /// gauges only when it changes (see gen-gating in the timer).
    gen: u64,
    /// Release behind the current update badge.
    update: Option<update::ReleaseInfo>,
    /// Guards against overlapping update checks and installs.
    checking_update: bool,
    cpu_temp: CpuTemp,
}

/// What Setup and the pop-up say about the CPU temperature.
#[derive(Clone, Default)]
struct CpuTemp {
    status: cputemp::Status,
    /// Why there is no reading although it is on.
    detail: String,
    /// Windows is asking for permission.
    busy: bool,
    /// Missing long enough to bring it up.
    prompt: bool,
}

/// Set a string property only when its text actually changed. Slint re-runs
/// layout/render on every assignment; the 1 Hz timer was assigning ~15
/// strings per second even when nothing moved, which showed up as steady
/// private-bytes growth (RAM investigation 2026-12-13).
macro_rules! set_str_if_changed {
    ($ui:expr, $getter:ident, $setter:ident, $val:expr) => {{
        let v: SharedString = $val.into();
        if $ui.$getter().as_str() != v.as_str() {
            $ui.$setter(v);
        }
    }};
}

/// Put `text` on the clipboard.
fn copy_text(text: &str) -> bool {
    use std::io::Write;
    let Ok(mut child) = std::process::Command::new("clip")
        .creation_flags(0x0800_0000)
        .stdin(std::process::Stdio::piped())
        .spawn()
    else {
        return false;
    };
    if let Some(mut stdin) = child.stdin.take() {
        let _ = stdin.write_all(text.as_bytes());
    }
    let _ = child.wait();
    true
}

/// Show a transient toast in the main window for ~8 s.
fn toast(shared: &Arc<Mutex<Shared>>, msg: impl Into<String>) {
    shared.lock().unwrap().action_msg =
        Some((msg.into(), Instant::now() + Duration::from_secs(8)));
}

/// SVG arc path for UsageRing (118x118 viewbox, center 59,59, radius 53.5).
fn gauge_arc_svg(pct: f64) -> String {
    let clamped = pct.clamp(0.0, 100.0);
    if clamped < 0.5 {
        return String::new();
    }
    let frac = (clamped / 100.0).min(0.995);
    let r = 53.5_f64;
    let cx = 59.0_f64;
    let cy = 59.0_f64;
    let start_rad = -std::f64::consts::FRAC_PI_2;
    let end_rad = start_rad + frac * 2.0 * std::f64::consts::PI;
    let x0 = cx + r * start_rad.cos();
    let y0 = cy + r * start_rad.sin();
    let x1 = cx + r * end_rad.cos();
    let y1 = cy + r * end_rad.sin();
    let large_arc = if frac > 0.5 { 1 } else { 0 };
    format!("M {x0:.2} {y0:.2} A {r:.1} {r:.1} 0 {large_arc} 1 {x1:.2} {y1:.2}")
}

/// SVG polyline path for Sparkline (200x34 viewbox).
fn sparkline_svg(vals: &VecDeque<f64>, min_max: f64) -> String {
    if vals.len() < 2 {
        return String::new();
    }
    let w = 200.0_f64;
    let h = 34.0_f64;
    let pad = 3.0_f64;
    let max_v = vals.iter().copied().fold(min_max, f64::max).max(1.0);
    let n = (vals.len() - 1) as f64;
    let mut out = String::new();
    for (i, &v) in vals.iter().enumerate() {
        let x = (i as f64 / n) * w;
        let norm = (v / max_v).clamp(0.0, 1.0);
        let y = (h - pad) - norm * (h - 2.0 * pad);
        if i == 0 {
            out.push_str(&format!("M {x:.1} {y:.1}"));
        } else {
            out.push_str(&format!(" L {x:.1} {y:.1}"));
        }
    }
    out
}

/// Temperature pill color matching theme.json thresholds (<55, <72, <82).
fn temp_color(celsius: f64, light: bool) -> Color {
    if celsius < 55.0 {
        if light { Color::from_rgb_u8(4, 120, 87) } else { Color::from_rgb_u8(52, 211, 153) }
    } else if celsius < 72.0 {
        if light { Color::from_rgb_u8(146, 64, 14) } else { Color::from_rgb_u8(251, 191, 36) }
    } else if celsius < 82.0 {
        if light { Color::from_rgb_u8(194, 65, 12) } else { Color::from_rgb_u8(247, 140, 41) }
    } else if light {
        Color::from_rgb_u8(185, 28, 28)
    } else {
        Color::from_rgb_u8(248, 113, 113)
    }
}

/// Deterministic avatar badge color from process name (matches iOS/Linux).
fn badge_color(name: &str, light: bool) -> Color {
    let palette_dark = [
        Color::from_rgb_u8(34, 211, 238),
        Color::from_rgb_u8(59, 130, 246),
        Color::from_rgb_u8(167, 139, 250),
        Color::from_rgb_u8(52, 211, 153),
        Color::from_rgb_u8(251, 191, 36),
        Color::from_rgb_u8(244, 114, 182),
    ];
    let palette_light = [
        Color::from_rgb_u8(8, 145, 178),
        Color::from_rgb_u8(37, 99, 235),
        Color::from_rgb_u8(124, 58, 237),
        Color::from_rgb_u8(5, 150, 105),
        Color::from_rgb_u8(217, 119, 6),
        Color::from_rgb_u8(219, 39, 119),
    ];
    let hash: usize = name.bytes().fold(0usize, |acc, b| acc.wrapping_mul(31).wrapping_add(b as usize));
    if light {
        palette_light[hash % palette_light.len()]
    } else {
        palette_dark[hash % palette_dark.len()]
    }
}

fn update_model<T: Clone + PartialEq + 'static>(model: &VecModel<T>, rows: &[T]) {
    let have = model.row_count();
    let need = rows.len();
    if have > need {
        for i in (need..have).rev() {
            model.remove(i);
        }
    } else if have < need {
        for r in &rows[have..] {
            model.push(r.clone());
        }
    }
    for (i, r) in rows.iter().enumerate() {
        if model.row_data(i).as_ref() != Some(r) {
            model.set_row_data(i, r.clone());
        }
    }
}

/// Point the Fluent widget palette (buttons, inputs, switches) at dark/light.
/// The winit backend normally syncs this from the OS theme via ThemeChanged
/// events; the app's explicit choice overrides it until the next OS theme
/// change, and is re-applied on every launch from pulsewin.json.
fn apply_color_scheme(ui: &AppWindow, light: bool) {
    let ctx = WindowInner::from_pub(ui.window()).context();
    ctx.set_color_scheme(if light { ColorScheme::Light } else { ColorScheme::Dark });
}

/// Re-apply the user's theme choice if the context scheme drifted from it.
/// The winit backend OVERWRITES the context scheme with the OS theme when the
/// window is mapped (which happens after our startup apply) and on every OS
/// theme change — this read-back guard is the self-healing backstop (run from
/// a short one-shot at launch and on every UI tick).
fn sync_color_scheme(ui: &AppWindow) {
    let want_light = ui.get_light_theme();
    let ctx = WindowInner::from_pub(ui.window()).context();
    let have_light = matches!(ctx.color_scheme(None), ColorScheme::Light);
    if want_light != have_light {
        ctx.set_color_scheme(if want_light { ColorScheme::Light } else { ColorScheme::Dark });
    }
}

fn main() {
    // Headless smoke mode for automated verification: discover config, probe
    // the agent, print results, exit. No window, no timer.
    if std::env::args().any(|a| a == "--smoke") {
        smoke();
        return;
    }
    // Headless poll diagnostic: poll the agent with no window, printing the
    // process private-bytes every 10 s. Isolates whether heap growth comes
    // from the HTTP/JSON path or the Slint UI (flat here => UI-side churn).
    if std::env::args().any(|a| a == "--poll-only") {
        poll_only();
        return;
    }
    // Headless wire probes for the destructive endpoints (safe targets only).
    if std::env::args().any(|a| a == "--probe-kill") {
        probe_kill();
        return;
    }
    if std::env::args().any(|a| a == "--probe-power") {
        probe_power();
        return;
    }
    // Headless autostart (HKCU Run key) controls — test hooks, no window.
    if std::env::args().any(|a| a == "--autostart-check") {
        autostart_check();
        return;
    }
    if std::env::args().any(|a| a == "--autostart-on") {
        match set_autostart(true) {
            Ok(()) => println!("autostart ON: {}", autostart_value().unwrap_or_default()),
            Err(e) => {
                println!("autostart-on FAILED: {e}");
                std::process::exit(1);
            }
        }
        return;
    }
    if std::env::args().any(|a| a == "--autostart-off") {
        match set_autostart(false) {
            Ok(()) => println!("autostart OFF"),
            Err(e) => {
                println!("autostart-off FAILED: {e}");
                std::process::exit(1);
            }
        }
        return;
    }
    // CPU temperature through PawnIO, see src/cputemp.rs. The first two run as
    // administrator, the last one as a scheduled task.
    for (flag, run) in [
        ("--install-cpu-temp", cputemp::install as fn() -> Result<(), String>),
        ("--remove-cpu-temp", cputemp::remove),
        ("--cpu-temp-helper", cputemp::run_helper),
    ] {
        if std::env::args().any(|a| a == flag) {
            if let Err(e) = run() {
                eprintln!("{flag}: {e}");
                std::process::exit(1);
            }
            return;
        }
    }
    if std::env::args().any(|a| a == "--check-update") {
        check_update_cli();
        return;
    }

    // Filled in once the window exists; a second launch then shows it.
    let window: Arc<Mutex<Option<slint::Weak<AppWindow>>>> = Arc::default();
    {
        let window = window.clone();
        let first = store::claim_single_instance(move || {
            if let Some(ui) = window.lock().unwrap().as_ref() {
                let _ = ui.upgrade_in_event_loop(|ui| {
                    let _ = ui.window().show();
                });
            }
        });
        if !first {
            return;
        }
    }

    let settings = Arc::new(Mutex::new(discover_settings()));
    let shared = Arc::new(Mutex::new(Shared::default()));

    // ---- 2-in-1 local host auto-start ----
    {
        let s = settings.lock().unwrap().clone();
        if !s.remote {
            std::thread::spawn(move || {
                ensure_local_host_running(&s.host, s.port, &s.token);
            });
        }
    }

    // ---- poller thread: snapshot every `poll_ms` ----
    {
        let settings = settings.clone();
        let shared = shared.clone();
        std::thread::spawn(move || {
            let mut client: Option<AgentClient> = None;
            let mut key = (String::new(), 0u16, String::new());
            let mut last_ok = false;
            let mut last_premium: Option<Premium> = None;
            loop {
                let (remote, host, port, token, poll_ms) = {
                    let mut s = settings.lock().unwrap();
                    // Local mode: re-read the agent config whenever we are not
                    // connected, so a regenerated agent token is picked up (no 401 loop).
                    if !s.remote && (s.token.is_empty() || !last_ok) {
                        let (lport, ltoken) = local_conn_defaults();
                        if !ltoken.is_empty() {
                            s.port = lport;
                            s.token = ltoken;
                        }
                    }
                    (
                        s.remote,
                        s.host.clone(),
                        s.port,
                        s.token.clone(),
                        s.poll_ms.max(250),
                    )
                };
                if key != (host.clone(), port, token.clone()) {
                    client = Some(AgentClient::new(&host, port, token.clone()));
                    key = (host, port, token);
                }
                let result = client.as_ref().unwrap().snapshot();
                last_ok = result.is_ok();
                let relay = if last_ok { client.as_ref().unwrap().relay() } else { None };
                let premium = relay.as_ref().and_then(|r| r.premium.clone());
                {
                    let mut sh = shared.lock().unwrap();
                    sh.relay = relay.map(|r| r.connected);
                    // Toast only on a real change between two known states, so
                    // startup and offline blips (premium None) stay quiet.
                    if premium.is_some() {
                        if let Some(msg) = premium_change_msg(last_premium.as_ref(), premium.as_ref()) {
                            sh.action_msg = Some((msg.to_string(), Instant::now() + Duration::from_secs(10)));
                        }
                        last_premium = premium.clone();
                    }
                    sh.premium = premium;
                    match result {
                        Ok(snap) => {
                            sh.latest = Some(Arc::new(snap));
                            sh.connected = true;
                            sh.last_error.clear();
                            sh.gen = sh.gen.wrapping_add(1);
                        }
                        Err(e) => {
                            sh.connected = false;
                            // The token comes from our own agent's config, so a
                            // refusal means some other copy holds the port.
                            sh.last_error = if !remote && e.contains("(401)") {
                                "Another copy is running. Close it, then reopen CoreGauge.".into()
                            } else {
                                e
                            };
                        }
                    }
                }
                std::thread::sleep(Duration::from_millis(poll_ms));
            }
        });
    }

    // ---- UI ----
    let ui = AppWindow::new().expect("failed to create window");
    *window.lock().unwrap() = Some(ui.as_weak());

    // seed setup form from discovered settings
    {
        let s = settings.lock().unwrap();
        ui.set_cfg_host(s.host.clone().into());
        ui.set_cfg_port(s.port.to_string().into());
        // Never pre-fill the token into the UI (screenshot / screen-share
        // leak); an empty field on save means "keep the current token".
        ui.set_token_set(!s.token.is_empty());
        ui.set_cfg_interval(s.poll_ms.to_string().into());
        ui.set_power_enabled(s.enable_power);
        ui.set_cfg_start_with_windows(s.start_with_windows);
        ui.set_light_theme(s.light_theme);
        ui.set_cfg_light_theme(s.light_theme);
        ui.set_cfg_remote(s.remote);
        ui.set_store_install(store::is_packaged());
        ui.set_self_updating(update::is_installed());
        ui.set_cfg_auto_update(s.auto_update);
        ui.set_app_version(format!("v{}", update::CURRENT_VERSION).into());
    }
    apply_color_scheme(&ui, settings.lock().unwrap().light_theme);

    // callbacks
    {
        let ui_w = ui.as_weak();
        let settings = settings.clone();
        ui.on_save_setup(move || {
            let Some(ui) = ui_w.upgrade() else { return };
            let host = ui.get_cfg_host().to_string();
            let Some(port) = ui.get_cfg_port().to_string().trim().parse::<u16>().ok().filter(|&p| p > 0) else {
                ui.set_setup_msg("Invalid port (1\u{2013}65535).".into());
                return;
            };
            let token_typed = ui.get_cfg_token().to_string();
            let poll_ms: u64 = ui.get_cfg_interval().to_string().trim().parse().unwrap_or(3000);
            let want_autostart = ui.get_cfg_start_with_windows();
            let want_light = ui.get_cfg_light_theme();
            let want_remote = ui.get_cfg_remote();
            let want_auto_update = ui.get_cfg_auto_update();
            let auto_msg = if want_autostart != autostart_enabled() {
                match set_autostart(want_autostart) {
                    Ok(()) => format!(
                        " \u{00b7} starts with Windows: {}",
                        if want_autostart { "ON" } else { "OFF" }
                    ),
                    Err(e) => format!(" \u{00b7} autostart change failed: {e}"),
                }
            } else {
                String::new()
            };
            {
                let mut s = settings.lock().unwrap();
                s.remote = want_remote;
                if want_remote {
                    let conn_changed = s.host != host
                        || s.port != port
                        || !token_typed.trim().is_empty();
                    s.host = host;
                    s.port = port;
                    // empty field = keep the currently saved token
                    if !token_typed.trim().is_empty() {
                        s.token = token_typed;
                    }
                    if conn_changed {
                        s.relay_url = None;
                        s.relay_device_token = None;
                        s.relay_agent_id = None;
                    }
                } else {
                    // LOCAL mode: host forced to loopback, port/token from the
                    // local agent's config.json — a stale remote value must
                    // never leak into the local connection.
                    let (lport, ltoken) = local_conn_defaults();
                    s.host = "127.0.0.1".to_string();
                    s.port = lport;
                    if !token_typed.trim().is_empty() {
                        s.token = token_typed;
                    } else if !ltoken.is_empty() {
                        s.token = ltoken;
                    }
                    s.relay_url = None;
                    s.relay_device_token = None;
                    s.relay_agent_id = None;
                }
                s.poll_ms = poll_ms;
                s.start_with_windows = want_autostart;
                s.light_theme = want_light;
                s.auto_update = want_auto_update;
            }
            let snap_settings = s_snapshot(&settings);
            let save_err = persist_settings(&snap_settings).err();
            ui.set_token_set(!snap_settings.token.is_empty());
            ui.set_cfg_token("".into());
            // registry is the source of truth — show what it actually says now
            ui.set_cfg_start_with_windows(autostart_enabled());
            ui.set_light_theme(want_light);
            apply_color_scheme(&ui, want_light);
            if let Some(e) = save_err {
                ui.set_setup_msg(
                    format!("Applied in memory, but failed to save: {e}{auto_msg}").into(),
                );
            } else {
                ui.set_setup_msg(format!("Saved \u{2014} reconnecting\u{2026}{auto_msg}").into());
            }
        });
    }
    {
        let ui_w = ui.as_weak();
        let settings = settings.clone();
        let shared = shared.clone();
        ui.on_test_connection(move || {
            let Some(ui) = ui_w.upgrade() else { return };
            let remote = ui.get_cfg_remote();
            let host_in = ui.get_cfg_host().to_string();
            let port_in = ui.get_cfg_port().to_string();
            let token_in = ui.get_cfg_token().to_string();
            let (saved_port, saved_token) = {
                let s = settings.lock().unwrap();
                (s.port, s.token.clone())
            };
            let host = if remote {
                let h = host_in.trim();
                if h.is_empty() { "127.0.0.1".to_string() } else { h.to_string() }
            } else {
                "127.0.0.1".to_string()
            };
            let port = if remote {
                match port_in.trim().parse::<u16>().ok().filter(|&p| p > 0) {
                    Some(p) => p,
                    None => {
                        ui.set_setup_msg("Invalid port (1\u{2013}65535).".into());
                        return;
                    }
                }
            } else {
                port_in
                    .trim()
                    .parse::<u16>()
                    .ok()
                    .filter(|&p| p > 0)
                    .unwrap_or(saved_port)
            };
            let token = if token_in.trim().is_empty() {
                saved_token
            } else {
                token_in
            };
            let shared2 = shared.clone();
            std::thread::spawn(move || {
                let client = AgentClient::new(&host, port, token);
                let msg = match client.health() {
                    Ok(h) => {
                        // confirm auth too
                        match client.snapshot() {
                            Ok(_) => format!("Agent reachable and token accepted. {h}"),
                            Err(e) => format!("Agent reachable but: {e}"),
                        }
                    }
                    Err(e) => format!("Cannot reach {host}:{port} — {e}"),
                };
                shared2.lock().unwrap().notice = Some(msg);
            });
        });
    }
    let host_pin = Arc::new(Mutex::new(HostPinState::default()));
    let selected_pc = Arc::new(Mutex::new(SelectedDiscoveredPc::default()));
    {
        let ui_w = ui.as_weak();
        let settings = settings.clone();
        let host_pin = host_pin.clone();
        let selected_pc = selected_pc.clone();
        ui.on_toggle_setup(move |show| {
            if let Some(ui) = ui_w.upgrade() {
                if show {
                    // registry is the source of truth — re-sync the switch
                    ui.set_cfg_start_with_windows(autostart_enabled());
                    selected_pc.lock().unwrap().clear();
                    // revert toggles and clear any unsubmitted token when the
                    // dialog opens (close-without-save keeps current settings)
                    {
                        let s = settings.lock().unwrap();
                        ui.set_cfg_light_theme(s.light_theme);
                        ui.set_cfg_remote(s.remote);
                        ui.set_cfg_auto_update(s.auto_update);
                        ui.set_token_set(!s.token.is_empty());
                        ui.set_cfg_token("".into());
                        ui.set_pair_input("".into());
                        ui.set_pair_match_code("".into());
                        ui.set_pin_pair_code("".into());
                        ui.set_pin_pair_status("".into());
                        ui.set_pin_pair_error(false);
                        if ui.get_pin_pair_port().trim().is_empty() {
                            ui.set_pin_pair_port("8770".into());
                        }
                        viewlink::reset(&ui);
                    }
                    // Seed host QR without code= until /pair/start returns the active PIN.
                    let active_code = host_pin.lock().unwrap().active_code();
                    if !refresh_host_pair_qr(&ui, &settings, active_code.as_deref()) && lan_ip().is_empty() {
                        ui.set_setup_msg("No LAN address \u{2014} connect to a network to pair a device.".into());
                    }
                    start_host_pin_request(&ui, &settings, &host_pin, true);
                }
                ui.set_show_setup(show);
            }
        });
    }
    {
        let ui_w = ui.as_weak();
        let settings = settings.clone();
        let host_pin = host_pin.clone();
        ui.on_start_host_pin(move || {
            if let Some(ui) = ui_w.upgrade() {
                start_host_pin_request(&ui, &settings, &host_pin, true);
            }
        });
    }
    {
        let ui_w = ui.as_weak();
        let settings = settings.clone();
        ui.on_revoke_paired_device(move |id| {
            let Some(ui) = ui_w.upgrade() else { return };
            if ui.get_host_pin_busy() {
                return;
            }
            let id = id.trim().to_string();
            if id.is_empty() {
                return;
            }
            let (port, token) = local_agent_conn(&settings);
            if token.is_empty() {
                ui.set_host_pin_status("Local agent is not configured on this PC.".into());
                return;
            }
            ui.set_host_pin_busy(true);
            ui.set_host_pin_status("Revoking device\u{2026}".into());
            let ui_w = ui.as_weak();
            std::thread::spawn(move || {
                let client = AgentClient::new("127.0.0.1", port, token);
                let result = client.revoke(&id).map(|()| client.devices());
                let _ = slint::invoke_from_event_loop(move || {
                    let Some(ui) = ui_w.upgrade() else { return };
                    ui.set_host_pin_busy(false);
                    match result {
                        Ok(Ok(devs)) => {
                            let rows: Vec<PairedDeviceRow> =
                                devs.iter().map(paired_device_row).collect();
                            ui.set_paired_devices(ModelRc::new(VecModel::from(rows)));
                            ui.set_host_pin_status("Device revoked.".into());
                        }
                        Ok(Err(e)) => {
                            ui.set_host_pin_status(
                                format!("Device revoked, but could not refresh list: {e}").into(),
                            );
                        }
                        Err(e) => {
                            ui.set_host_pin_status(format!("Could not revoke device: {e}").into());
                        }
                    }
                });
            });
        });
    }
    {
        let ui_w = ui.as_weak();
        let selected_pc = selected_pc.clone();
        ui.on_scan_lan(move || {
            let Some(ui) = ui_w.upgrade() else { return };
            if ui.get_lan_scanning() {
                return;
            }
            selected_pc.lock().unwrap().clear();
            ui.set_lan_scanning(true);
            ui.set_lan_scan_has_duplicates(false);
            ui.set_lan_scan_status("Scanning your local network\u{2026}".into());
            let ui_w = ui.as_weak();
            let _ = discover::scan_lan_async(move |res| {
                let _ = slint::invoke_from_event_loop(move || {
                    let Some(ui) = ui_w.upgrade() else { return };
                    ui.set_lan_scanning(false);
                    match res {
                        Ok(rows) => {
                            let total = rows.len();
                            let ready = rows.iter().filter(|r| r.ready).count();
                            let has_dups = rows.iter().any(|r| r.duplicate_agent_id);
                            let ui_rows: Vec<DiscoveredPcRow> =
                                rows.iter().map(discovered_pc_row).collect();
                            ui.set_lan_scan_has_duplicates(has_dups);
                            ui.set_discovered_pcs(ModelRc::new(VecModel::from(ui_rows)));
                            ui.set_lan_scan_status(lan_scan_status_text(total, ready).into());
                        }
                        Err(e) => {
                            ui.set_lan_scan_has_duplicates(false);
                            ui.set_discovered_pcs(ModelRc::new(VecModel::from(Vec::new())));
                            ui.set_lan_scan_status(e.into());
                        }
                    }
                });
            });
        });
    }
    {
        let ui_w = ui.as_weak();
        let selected_pc = selected_pc.clone();
        ui.on_select_discovered_pc(move |host, port, agent_id, duplicate_agent_id| {
            let Some(ui) = ui_w.upgrade() else { return };
            let parsed_port = port.trim().parse::<u16>().unwrap_or(0);
            selected_pc
                .lock()
                .unwrap()
                .set(host.as_str(), parsed_port, agent_id.as_str());
            ui.set_pin_pair_host(host);
            ui.set_pin_pair_port(port);
            ui.set_pin_pair_error(false);
            let status = if duplicate_agent_id {
                "PC selected \u{2014} warning: another IP reported the same PC ID. Verify this IP on the PC screen before entering the 4-digit code."
            } else {
                "PC selected \u{2014} enter the 4-digit code shown on that PC."
            };
            ui.set_pin_pair_status(status.into());
        });
    }
    {
        let ui_w = ui.as_weak();
        let settings = settings.clone();
        let selected_pc = selected_pc.clone();
        ui.on_pair_by_pin(move || {
            let Some(ui) = ui_w.upgrade() else { return };
            if ui.get_pin_pair_busy() {
                return;
            }
            let host = ui.get_pin_pair_host().trim().to_string();
            let port_raw = ui.get_pin_pair_port().to_string();
            let code_raw = ui.get_pin_pair_code().to_string();
            let label_raw = ui.get_pin_pair_label().trim().to_string();
            if host.is_empty() {
                ui.set_pin_pair_error(true);
                ui.set_pin_pair_status("Enter a LAN host or IP address.".into());
                return;
            }
            let Some(port) = port_raw.trim().parse::<u16>().ok().filter(|&p| p > 0) else {
                ui.set_pin_pair_error(true);
                ui.set_pin_pair_status("Invalid port (1\u{2013}65535).".into());
                return;
            };
            if !api::is_lan_host(&host) {
                ui.set_pin_pair_error(true);
                ui.set_pin_pair_status("Pairing is only allowed on your local network.".into());
                return;
            }
            if api::normalize_pair_code(&code_raw).is_none() {
                ui.set_pin_pair_error(true);
                ui.set_pin_pair_status("Enter the 4-digit pairing code.".into());
                return;
            }
            let label = if label_raw.is_empty() {
                std::env::var("COMPUTERNAME").unwrap_or_default()
            } else {
                label_raw
            };
            let expected_agent_id = selected_pc
                .lock()
                .unwrap()
                .expected_agent_id_for(&host, port);
            ui.set_pin_pair_busy(true);
            ui.set_pin_pair_error(false);
            ui.set_pin_pair_status("Pairing\u{2026}".into());
            let ui_w = ui.as_weak();
            let settings = settings.clone();
            let selected_pc = selected_pc.clone();
            std::thread::spawn(move || {
                let res = api::pair_with_expected_agent(
                    &host,
                    port,
                    &code_raw,
                    &label,
                    expected_agent_id.as_deref(),
                );
                match res {
                    Ok(paired) => {
                        selected_pc.lock().unwrap().clear();
                        let snap_settings = {
                            let mut s = settings.lock().unwrap();
                            apply_paired_to_settings(&mut s, &host, port, &paired);
                            s.clone()
                        };
                        let save_err = persist_settings(&snap_settings).err();
                        let status = pair_success_status(&host, &paired, save_err.as_deref());
                        let saved_ok = save_err.is_none();
                        let _ = slint::invoke_from_event_loop(move || {
                            let Some(ui) = ui_w.upgrade() else { return };
                            ui.set_pin_pair_busy(false);
                            ui.set_pin_pair_code("".into());
                            ui.set_cfg_remote(true);
                            ui.set_cfg_host(snap_settings.host.into());
                            ui.set_cfg_port(snap_settings.port.to_string().into());
                            ui.set_cfg_token("".into());
                            ui.set_token_set(true);
                            ui.set_pin_pair_error(!saved_ok);
                            ui.set_pin_pair_status(status.clone().into());
                            ui.set_setup_msg(status.into());
                        });
                    }
                    Err(err) => {
                        let _ = slint::invoke_from_event_loop(move || {
                            let Some(ui) = ui_w.upgrade() else { return };
                            ui.set_pin_pair_busy(false);
                            ui.set_pin_pair_error(true);
                            ui.set_pin_pair_status(err.into());
                        });
                    }
                }
            });
        });
    }
    {
        let ui_w = ui.as_weak();
        ui.on_copy_pair_link(move || {
            let Some(ui) = ui_w.upgrade() else { return };
            let uri = ui.get_pair_uri().to_string();
            if uri.is_empty() {
                return;
            }
            if copy_text(&uri) {
                ui.set_setup_msg("Pairing link copied — paste it on the other device.".into());
            } else {
                ui.set_setup_msg("Failed to copy pairing link.".into());
            }
        });
    }
    {
        let ui_w = ui.as_weak();
        ui.on_apply_pair_link(move || {
            let Some(ui) = ui_w.upgrade() else { return };
            let raw = ui.get_pair_input().to_string();
            match pairing::parse_pair_uri(&raw) {
                Ok(info) => {
                    ui.set_cfg_remote(true);
                    ui.set_cfg_host(info.host.into());
                    ui.set_cfg_port(info.port.to_string().into());
                    ui.set_cfg_token(info.token.into());
                    if info.code.is_empty() {
                        ui.set_pair_match_code("".into());
                        ui.set_setup_msg("Pairing link applied — click Save to connect.".into());
                    } else {
                        ui.set_pair_match_code(pairing::format_code_spaced(&info.code).into());
                        ui.set_setup_msg("Pairing link applied — confirm the 4 digits match, then click Save.".into());
                    }
                }
                Err(msg) => {
                    ui.set_pair_match_code("".into());
                    ui.set_setup_msg(msg.into());
                }
            }
        });
    }

    viewlink::hook(&ui, &settings);

    // ---- process kill: confirm dialog, then POST /processes/kill ----
    {
        let ui_w = ui.as_weak();
        ui.on_kill_requested(move |pid, name| {
            if let Some(ui) = ui_w.upgrade() {
                ui.set_kill_pid(pid);
                ui.set_kill_name(name);
                ui.set_show_kill_confirm(true);
            }
        });
    }
    {
        let ui_w = ui.as_weak();
        let settings = settings.clone();
        let shared = shared.clone();
        ui.on_confirm_kill(move || {
            let Some(ui) = ui_w.upgrade() else { return };
            let pid = ui.get_kill_pid();
            let name = ui.get_kill_name().to_string();
            ui.set_show_kill_confirm(false);
            let (host, port, token) = {
                let s = settings.lock().unwrap();
                (s.host.clone(), s.port, s.token.clone())
            };
            let shared2 = shared.clone();
            std::thread::spawn(move || {
                let latest = shared2.lock().unwrap().latest.clone();
                if let Err(reason) = verify_kill_target(latest.as_deref(), pid, &name) {
                    toast(&shared2, reason);
                    return;
                }
                let client = AgentClient::new(&host, port, token);
                let msg = match client.kill(pid as i64) {
                    Ok(body) => match serde_json::from_str::<serde_json::Value>(&body) {
                        Ok(v) => format!(
                            "Killed {} (PID {})",
                            v["killed"]["name"].as_str().unwrap_or(&name),
                            pid
                        ),
                        Err(_) => format!("Kill response: {body}"),
                    },
                    Err(e) => {
                        if e.contains("403") {
                            format!("Kill denied — {name} is protected or kill is disabled in the agent config")
                        } else {
                            format!("Kill failed — {e}")
                        }
                    }
                };
                toast(&shared2, msg);
            });
        });
    }
    {
        let ui_w = ui.as_weak();
        ui.on_cancel_kill(move || {
            if let Some(ui) = ui_w.upgrade() {
                ui.set_show_kill_confirm(false);
            }
        });
    }

    // ---- power controls: menu → confirm (shutdown/restart) or direct (cancel) ----
    {
        let ui_w = ui.as_weak();
        ui.on_open_power(move || {
            if let Some(ui) = ui_w.upgrade() {
                ui.set_pending_power_action("".into());
                ui.set_show_power(true);
            }
        });
    }
    {
        let ui_w = ui.as_weak();
        ui.on_close_power(move || {
            if let Some(ui) = ui_w.upgrade() {
                ui.set_show_power(false);
                ui.set_pending_power_action("".into());
            }
        });
    }
    {
        let ui_w = ui.as_weak();
        ui.on_back_power(move || {
            if let Some(ui) = ui_w.upgrade() {
                ui.set_pending_power_action("".into());
            }
        });
    }
    {
        // cancel is harmless per protocol → send right away;
        // shutdown/restart switch the overlay to a confirmation step first.
        let ui_w = ui.as_weak();
        let settings = settings.clone();
        let shared = shared.clone();
        ui.on_power_action_requested(move |action| {
            let action = action.to_string();
            let Some(ui) = ui_w.upgrade() else { return };
            if action != "cancel" {
                ui.set_pending_power_action(action.into());
                return;
            }
            let (host, port, token) = {
                let s = settings.lock().unwrap();
                (s.host.clone(), s.port, s.token.clone())
            };
            ui.set_show_power(false);
            let shared2 = shared.clone();
            std::thread::spawn(move || {
                let client = AgentClient::new(&host, port, token);
                toast(&shared2, power_msg(&client, "cancel"));
            });
        });
    }
    {
        let ui_w = ui.as_weak();
        let settings = settings.clone();
        let shared = shared.clone();
        ui.on_confirm_power(move || {
            let Some(ui) = ui_w.upgrade() else { return };
            let action = ui.get_pending_power_action().to_string();
            if action.is_empty() {
                return;
            }
            ui.set_show_power(false);
            ui.set_pending_power_action("".into());
            let (host, port, token) = {
                let s = settings.lock().unwrap();
                (s.host.clone(), s.port, s.token.clone())
            };
            let shared2 = shared.clone();
            std::thread::spawn(move || {
                let client = AgentClient::new(&host, port, token);
                toast(&shared2, power_msg(&client, &action));
            });
        });
    }
    {
        ui.on_quit_app(move || {
            slint::quit_event_loop().ok();
        });
    }
    {
        let ui_w = ui.as_weak();
        let shared = shared.clone();
        ui.on_open_update(move || {
            let Some(info) = shared.lock().unwrap().update.clone() else { return };
            match info.installer {
                Some(installer) if update::is_installed() => {
                    if begin_update_work(&shared) {
                        let ui_w = ui_w.clone();
                        let shared = shared.clone();
                        std::thread::spawn(move || {
                            install_update(&ui_w, &shared, &info.version, &installer);
                        });
                    }
                }
                _ => update::open_release_url(&info.url),
            }
        });
    }
    {
        let ui_w = ui.as_weak();
        let settings = settings.clone();
        let shared = shared.clone();
        ui.on_check_updates(move || {
            if !begin_update_work(&shared) {
                return;
            }
            if let Some(ui) = ui_w.upgrade() {
                ui.set_update_status("Checking for updates\u{2026}".into());
            }
            let ui_w = ui_w.clone();
            let settings = settings.clone();
            let shared = shared.clone();
            std::thread::spawn(move || check_and_update(&ui_w, &settings, &shared, false));
        });
    }
    if !store::is_packaged() {
        let ui_w = ui.as_weak();
        let settings = settings.clone();
        let shared = shared.clone();
        // The app can sit in the tray for weeks, so keep looking while it runs.
        std::thread::spawn(move || {
            update::clean_up_download();
            loop {
                let last_check = settings.lock().unwrap().last_update_check;
                if update::should_auto_check(last_check, update::now_unix_secs())
                    && begin_update_work(&shared)
                {
                    check_and_update(&ui_w, &settings, &shared, true);
                }
                std::thread::sleep(Duration::from_secs(60 * 60));
            }
        });
    }

    hook_cpu_temp(&ui, &settings, &shared);

    // ---- system tray icon ----
    // Closing the main window HIDES it (Slint's default close response); the
    // visible tray icon keeps the event loop alive, so polling continues while
    // hidden. Windows: left-click toggles the window, right-click opens the
    // menu (Show Pulse / Quit). If tray creation fails (rare), X quits instead
    // of leaving an invisible process behind.
    let tray = match TrayIcon::new() {
        Ok(t) => Some(t),
        Err(e) => {
            eprintln!("Pulse: tray icon unavailable ({e}) — the close button will quit instead");
            None
        }
    };
    if let Some(tray) = &tray {
        let ui_w = ui.as_weak();
        tray.on_tray_activated(move || {
            let Some(ui) = ui_w.upgrade() else { return };
            let win = ui.window();
            if win.is_visible() {
                let _ = win.hide();
            } else {
                let _ = win.show();
            }
        });
        let ui_w = ui.as_weak();
        tray.on_show_window(move || {
            let Some(ui) = ui_w.upgrade() else { return };
            let _ = ui.window().show();
        });
        tray.on_quit_app(move || {
            slint::quit_event_loop().ok();
        });
    } else {
        let win = ui.window();
        win.on_close_requested(|| {
            slint::quit_event_loop().ok();
            slint::CloseRequestResponse::KeepWindowShown
        });
    }

    // ---- UI timer: reflect shared state into widgets @1 Hz ----
    // NOTE: a started slint Timer is STOPPED when dropped (impl Drop for Timer),
    // so it must live in main's scope for the whole run — never block-scoped.
    //
    // The process list lives in ONE persistent VecModel, updated in place by
    // the timer (only changed rows notify). Replacing the whole ModelRc every
    // tick re-instantiated all 12 repeater rows per second — component churn
    // that showed up as steady heap growth.
    let proc_model = std::rc::Rc::new(VecModel::<ProcessRow>::default());
    let top_proc_model = std::rc::Rc::new(VecModel::<ProcessRow>::default());
    ui.set_processes(ModelRc::new(proc_model.clone()));
    ui.set_top_processes(ModelRc::new(top_proc_model.clone()));
    let more_gpus_model = std::rc::Rc::new(VecModel::<GaugeLine>::default());
    ui.set_more_gpus(ModelRc::new(more_gpus_model.clone()));
    let sort_mode = Arc::new(Mutex::new(String::from("cpu")));
    let force_rerender = Arc::new(std::sync::atomic::AtomicBool::new(false));
    {
        let sort_mode = sort_mode.clone();
        let force_rerender = force_rerender.clone();
        ui.on_sort_changed(move |s| {
            *sort_mode.lock().unwrap() = s.to_string();
            force_rerender.store(true, std::sync::atomic::Ordering::Relaxed);
        });
    }
    let mut cpu_hist: VecDeque<f64> = VecDeque::with_capacity(60);
    let mut gpu_hist: VecDeque<f64> = VecDeque::with_capacity(60);
    let mut net_hist: VecDeque<f64> = VecDeque::with_capacity(60);
    let ui_w = ui.as_weak();
    let shared_for_hooks = shared.clone();
    let shared = shared.clone();
    let settings_for_pin = settings.clone();
    let settings = settings.clone();
    // Generation of the last rendered snapshot; gauges re-render only when
    // the poller stores a NEW snapshot. With the default 3 s poll, re-rendering
    // identical data at 1 Hz doubled UI churn for nothing.
    let mut last_gen: u64 = u64::MAX;
    // LAN IP of this PC, resolved once and cached. Retried lazily by the timer
    // when empty (offline at launch).
    let mut lan_ip_cached: String = lan_ip();
    let mut lan_ip_resolved_at = Instant::now();
    let ui_timer = Timer::default();
    // Diagnostic (RAM study 2026-12-13): --no-timer opens the window but never
    // starts the UI timer. Poller keeps running. If private bytes go flat here
    // but grow with the timer, growth is per-wakeup; if it still grows, it is
    // per-frame render/event-loop cost.
    let no_timer = std::env::args().any(|a| a == "--no-timer");
    if !no_timer {
    ui_timer.start(TimerMode::Repeated, Duration::from_millis(1000), move || {
            let Some(ui) = ui_w.upgrade() else { return };
            // Theme guard: OS theme changes overwrite the context scheme at
            // any time; re-apply the user's choice when it drifted.
            sync_color_scheme(&ui);
            let mut sh = shared.lock().unwrap();

            // one-shot notice from the test-connection thread
            if let Some(msg) = sh.notice.take() {
                ui.set_setup_msg(msg.into());
            }

            // transient toast (kill / power results)
            if let Some((msg, until)) = sh.action_msg.clone() {
                if Instant::now() < until {
                    set_str_if_changed!(ui, get_action_msg, set_action_msg, msg);
                } else {
                    sh.action_msg = None;
                    set_str_if_changed!(ui, get_action_msg, set_action_msg, "");
                }
            }

            show_cpu_temp(&ui, &sh.cpu_temp);

            // Header address line: local mode shows THIS PC's LAN address (the
            // one the phone connects to); remote mode shows the watched PC.
            if !settings.lock().unwrap().remote
                && (lan_ip_cached.is_empty()
                    || lan_ip_resolved_at.elapsed() >= Duration::from_secs(30))
            {
                lan_ip_cached = lan_ip();
                lan_ip_resolved_at = Instant::now();
            }
            let (addr, phone_host, phone_port, kill_enabled) = {
                let s = settings.lock().unwrap();
                if s.remote {
                    (
                        format!("{}:{} · another PC", s.host, s.port),
                        s.host.clone(),
                        s.port.to_string(),
                        s.enable_kill,
                    )
                } else {
                    (
                        format!("{}:{} · this PC", lan_ip_cached, s.port),
                        lan_ip_cached.clone(),
                        s.port.to_string(),
                        s.enable_kill,
                    )
                }
            };
            set_str_if_changed!(ui, get_agent_url, set_agent_url, addr);
            set_str_if_changed!(ui, get_phone_host, set_phone_host, phone_host);
            set_str_if_changed!(ui, get_phone_port, set_phone_port, phone_port);

            let (relay_text, relay_ok) = relay_pill(sh.relay, sh.premium.as_ref());
            set_str_if_changed!(ui, get_relay_text, set_relay_text, relay_text);
            if ui.get_relay_on() != relay_ok {
                ui.set_relay_on(relay_ok);
            }
            let has_premium = has_premium(sh.premium.as_ref());
            if ui.get_premium_active() != has_premium {
                ui.set_premium_active(has_premium);
            }
            if !sh.connected {
                set_str_if_changed!(ui, get_conn_state, set_conn_state, "PC offline");
                if ui.get_connected() {
                    ui.set_connected(false);
                }
                let err = sh.last_error.clone();
                set_str_if_changed!(ui, get_cpu_sub, set_cpu_sub, err);
                return;
            }
            set_str_if_changed!(ui, get_conn_state, set_conn_state, "PC online");
            if !ui.get_connected() {
                ui.set_connected(true);
            }

            let Some(snap) = sh.latest.clone() else { return };
            let force = force_rerender.swap(false, std::sync::atomic::Ordering::Relaxed);
            // No new snapshot since the last render: skip gauges + process list.
            if sh.gen == last_gen && !force {
                return;
            }
            let new_sample = sh.gen != last_gen;
            last_gen = sh.gen;
            let light = ui.get_light_theme();
            if let Some(name) = &snap.pc_name {
                set_str_if_changed!(ui, get_pc_name, set_pc_name, name.clone());
            }

            // CPU
            let cpu_sub = if let Some(cpu) = &snap.cpu {
                let usage = cpu.usage.unwrap_or(0.0);
                set_str_if_changed!(ui, get_cpu_value, set_cpu_value, fmt_pct(cpu.usage));
                set_str_if_changed!(ui, get_cpu_arc, set_cpu_arc, gauge_arc_svg(usage));
                if new_sample {
                    if cpu_hist.len() >= 60 {
                        cpu_hist.pop_front();
                    }
                    cpu_hist.push_back(usage);
                }
                set_str_if_changed!(ui, get_cpu_spark, set_cpu_spark, sparkline_svg(&cpu_hist, 100.0));
                if let Some(t) = cpu.temperature {
                    set_str_if_changed!(ui, get_cpu_temp, set_cpu_temp, format!("{t:.0}°C"));
                    ui.set_cpu_temp_color(temp_color(t, light));
                } else {
                    set_str_if_changed!(ui, get_cpu_temp, set_cpu_temp, "");
                }
                let mut parts: Vec<String> = Vec::new();
                if let Some(c) = cpu.clock_speed {
                    parts.push(format!("{:.2} GHz", c / 1000.0));
                }
                if let Some(n) = cpu.cores {
                    parts.push(format!("{n} cores"));
                }
                parts.join(" · ")
            } else {
                set_str_if_changed!(ui, get_cpu_value, set_cpu_value, "—");
                set_str_if_changed!(ui, get_cpu_arc, set_cpu_arc, "");
                set_str_if_changed!(ui, get_cpu_temp, set_cpu_temp, "");
                String::new()
            };
            set_str_if_changed!(ui, get_cpu_sub, set_cpu_sub, cpu_sub);
            // GPU
            let gpus = snap.all_gpus();
            if let Some(gpu) = gpus.first() {
                let usage = gpu.usage.unwrap_or(0.0);
                set_str_if_changed!(ui, get_gpu_value, set_gpu_value, fmt_pct(gpu.usage));
                set_str_if_changed!(ui, get_gpu_arc, set_gpu_arc, gauge_arc_svg(usage));
                if new_sample {
                    if gpu_hist.len() >= 60 {
                        gpu_hist.pop_front();
                    }
                    gpu_hist.push_back(usage);
                }
                set_str_if_changed!(ui, get_gpu_spark, set_gpu_spark, sparkline_svg(&gpu_hist, 100.0));
                if let Some(t) = gpu.temperature {
                    set_str_if_changed!(ui, get_gpu_temp, set_gpu_temp, format!("{t:.0}°C"));
                    ui.set_gpu_temp_color(temp_color(t, light));
                } else {
                    set_str_if_changed!(ui, get_gpu_temp, set_gpu_temp, "");
                }
                let mut parts: Vec<String> = gpu_memory(gpu).into_iter().collect();
                if let Some(w) = gpu.power_w {
                    parts.push(format!("{w:.0} W"));
                }
                if let Some(n) = &gpu.name {
                    parts.push(n.clone());
                }
                set_str_if_changed!(ui, get_gpu_sub, set_gpu_sub, parts.join(" · "));
            } else {
                set_str_if_changed!(ui, get_gpu_value, set_gpu_value, "—");
                set_str_if_changed!(ui, get_gpu_arc, set_gpu_arc, "");
                set_str_if_changed!(ui, get_gpu_temp, set_gpu_temp, "");
                set_str_if_changed!(ui, get_gpu_sub, set_gpu_sub, "");
                gpu_hist.clear();
                set_str_if_changed!(ui, get_gpu_spark, set_gpu_spark, "");
            }
            // Further GPUs: one line each at the foot of the GPU card.
            let lines: Vec<GaugeLine> = gpus.iter().skip(1).map(|g| gpu_line(g)).collect();
            update_model(&more_gpus_model, &lines);
            // Memory
            if let Some(mem) = &snap.memory {
                set_str_if_changed!(ui, get_mem_value, set_mem_value, fmt_gb(mem.used_gb, mem.total_gb));
                let frac = match (mem.used_gb, mem.total_gb) {
                    (Some(u), Some(t)) if t > 0.0 => (u / t).clamp(0.0, 1.0) as f32,
                    _ => 0.0,
                };
                ui.set_mem_fraction(frac);
                set_str_if_changed!(ui, get_mem_sub, set_mem_sub, match (mem.used_gb, mem.total_gb) {
                    (Some(u), Some(t)) if t > 0.0 => format!("{:.0}% of {t:.1} GB", 100.0 * u / t),
                    _ => String::new(),
                });
            }
            // Disk
            if let Some(disk) = &snap.disk {
                set_str_if_changed!(ui, get_disk_value, set_disk_value, fmt_gb(disk.used_gb, disk.total_gb));
                let frac = match (disk.used_gb, disk.total_gb) {
                    (Some(u), Some(t)) if t > 0.0 => (u / t).clamp(0.0, 1.0) as f32,
                    _ => 0.0,
                };
                ui.set_disk_fraction(frac);
                set_str_if_changed!(ui, get_disk_sub, set_disk_sub, format!(
                    "R {:.1} MB/s · W {:.1} MB/s",
                    disk.read_mbs.unwrap_or(0.0),
                    disk.write_mbs.unwrap_or(0.0)
                ));
            }
            // Network
            if let Some(net) = &snap.network {
                let down = net.download_kbs.unwrap_or(0.0);
                let up = net.upload_kbs.unwrap_or(0.0);
                set_str_if_changed!(ui, get_net_value, set_net_value, format!(
                    "↓ {:.1} MB/s   ↑ {:.1} MB/s",
                    down / 1024.0,
                    up / 1024.0
                ));
                if new_sample {
                    if net_hist.len() >= 60 {
                        net_hist.pop_front();
                    }
                    net_hist.push_back((down + up) / 1024.0);
                }
                set_str_if_changed!(ui, get_net_spark, set_net_spark, sparkline_svg(&net_hist, 1.0));
            }
            // Uptime / OS
            if let Some(up) = snap.uptime {
                set_str_if_changed!(ui, get_uptime_value, set_uptime_value, fmt_uptime(up));
            }
            let mut sub = String::new();
            if let Some(os) = &snap.os_version {
                sub.push_str(os);
            }
            if let Some(n) = &snap.pc_name {
                if !sub.is_empty() {
                    sub.push_str(" · ");
                }
                sub.push_str(n);
            }
            set_str_if_changed!(ui, get_uptime_sub, set_uptime_sub, sub);

            // Processes: sorted by active sort_mode (cpu | memory | gpu).
            let sort = sort_mode.lock().unwrap().clone();
            let mut order: Vec<usize> = (0..snap.processes.len()).collect();
            order.sort_by(|&a, &b| {
                let pa = &snap.processes[a];
                let pb = &snap.processes[b];
                match sort.as_str() {
                    "memory" => pb.memory_mb.partial_cmp(&pa.memory_mb),
                    "gpu" => pb.gpu_util_percent.partial_cmp(&pa.gpu_util_percent),
                    _ => pb.cpu_usage.partial_cmp(&pa.cpu_usage),
                }
                .unwrap_or(std::cmp::Ordering::Equal)
            });
            let make_row = |i: usize| -> ProcessRow {
                let p = &snap.processes[i];
                let pname = p.name.clone().unwrap_or_default();
                let letter = pname.chars().next().unwrap_or('?').to_uppercase().to_string();
                let bcolor = badge_color(&pname, light);
                let gpu_str = match p.gpu_util_percent {
                    Some(g) if g >= 0.1 => format!("{g:.1}%"),
                    _ => String::new(),
                };
                ProcessRow {
                    name: pname.into(),
                    pid: p.pid as i32,
                    cpu: format!("{:.1}%", p.cpu_usage.unwrap_or(0.0)).into(),
                    mem: format!("{} MB", p.memory_mb.unwrap_or(0.0) as i64).into(),
                    gpu: gpu_str.into(),
                    can_kill: kill_enabled && !p.is_system.unwrap_or(false) && p.pid > 4,
                    badge_letter: letter.into(),
                    badge_color: bcolor,
                }
            };
            let rows: Vec<ProcessRow> = order.iter().take(25).map(|&i| make_row(i)).collect();
            let top_rows: Vec<ProcessRow> = rows.iter().take(5).cloned().collect();
            update_model(&proc_model, &rows);
            update_model(&top_proc_model, &top_rows);
        });
    }

    // 1 Hz Slint Timer for the active host pairing PIN countdown. Stops
    // updating once expired — never silently rotates a fresh PIN.
    let pin_timer = Timer::default();
    if !no_timer {
        let ui_w = ui.as_weak();
        let host_pin = host_pin.clone();
        let settings = settings_for_pin;
        pin_timer.start(TimerMode::Repeated, Duration::from_secs(1), move || {
            let Some(ui) = ui_w.upgrade() else { return };
            let disp = {
                let mut st = host_pin.lock().unwrap();
                if !st.is_tracking() {
                    return;
                }
                st.tick(Instant::now())
            };
            apply_pin_display(&ui, &disp);
            if !disp.active {
                refresh_host_pair_qr(&ui, &settings, None);
            }
        });
    }

    // Theme sync one-shot: the window-map event re-syncs the context color
    // scheme from the OS theme AFTER our startup apply, so re-apply the
    // user's choice shortly after the event loop starts (minimizes the
    // wrong-palette flash at launch). Keep the handle in main scope — a
    // started slint Timer is stopped when dropped.
    let theme_timer = Timer::default();
    {
        let ui_w = ui.as_weak();
        theme_timer.start(TimerMode::SingleShot, Duration::from_millis(250), move || {
            if let Some(ui) = ui_w.upgrade() {
                sync_color_scheme(&ui);
            }
        });
    }

    // Headless UI test hooks (inert in normal use — see README).
    let argv: Vec<String> = std::env::args().collect();
    // -pulseTheme light|dark: force the interface palette for deterministic
    // captures (does NOT persist; normal runs use the saved pulsewin.json).
    if let Some(idx) = argv.iter().position(|a| a == "-pulseTheme") {
        match argv.get(idx + 1).map(|s| s.as_str()) {
            Some("light") => {
                ui.set_light_theme(true);
                ui.set_cfg_light_theme(true);
                apply_color_scheme(&ui, true);
            }
            Some("dark") => {
                ui.set_light_theme(false);
                ui.set_cfg_light_theme(false);
                apply_color_scheme(&ui, false);
            }
            Some(other) => eprintln!("Pulse: unknown -pulseTheme value '{other}' (use light|dark)"),
            None => eprintln!("Pulse: -pulseTheme expects light|dark"),
        }
    }
    if argv.iter().any(|a| a == "--ui-kill-confirm") {
        hook_kill_confirm_ui(&ui, shared_for_hooks);
    }
    if argv.iter().any(|a| a == "--ui-power") {
        hook_power(&ui);
    }
    if argv.iter().any(|a| a == "--ui-power-confirm") {
        hook_power_confirm(&ui);
    }
    if argv.iter().any(|a| a == "--ui-setup") {
        hook_setup(&ui);
    }
    if argv.iter().any(|a| a == "--ui-setup-remote") {
        hook_setup_remote(&ui);
    }

    // ---- start-with-Windows entry maintenance ----
    // Upgrade a legacy bare Run entry (registered before --minimized existed)
    // so the next login is tray-only. Only when the entry points at THIS exe
    // — never rewrite a registration belonging to another copy of the app.
    if !store::is_packaged() && autostart_enabled() {
        if let Some(v) = autostart_value() {
            let same_exe = std::env::current_exe()
                .map(|p| {
                    v.trim()
                        .to_ascii_lowercase()
                        .starts_with(&format!("\"{}\"", p.display()).to_ascii_lowercase())
                })
                .unwrap_or(false);
            if !v.contains("--minimized") && same_exe {
                let _ = set_autostart(true);
            }
        }
    }

    // ---- tray-only startup (--minimized) ----
    // The autostart entry launches with --minimized. The generated run()
    // always show()s before the event loop, so instead we run the loop
    // directly: no window flash, tray icon is the way back in. Falls back to
    // a normal shown window when the tray is unavailable — an invisible
    // process with no tray icon could not be summoned again.
    let start_minimized =
        argv.iter().any(|a| a == "--minimized") || store::launched_at_sign_in();
    if start_minimized && tray.is_some() {
        // The backend creates the platform window VISIBLE by default, so
        // skipping run()'s show() is not enough: hide it up front (the state
        // is applied when the window is created) and queue a second hide on
        // the first loop iteration as a safety net (idempotent — no flash if
        // the first hide sticks).
        let _ = ui.window().hide();
        let ui_w_min = ui.as_weak();
        slint::invoke_from_event_loop(move || {
            if let Some(ui) = ui_w_min.upgrade() {
                let _ = ui.window().hide();
            }
        }).ok();
        if let Err(e) = WindowInner::from_pub(ui.window()).context().run_event_loop() {
            eprintln!("window error: {e}");
            std::process::exit(1);
        }
    } else if let Err(e) = ui.run() {
        eprintln!("window error: {e}");
        std::process::exit(1);
    }
    store::stop_agent();
}

// ---- headless UI test hooks (inert without the flag; used for screenshots) ----
// NOTE: UI may only be mutated on the event-loop thread, so each hook sleeps
// on its own thread and then schedules the change via invoke_from_event_loop.

fn after_delay<F>(ui: &AppWindow, delay_ms: u64, f: F)
where
    F: FnOnce(&AppWindow) + Send + 'static,
{
    let ui_w = ui.as_weak();
    std::thread::spawn(move || {
        std::thread::sleep(Duration::from_millis(delay_ms));
        let _ = slint::invoke_from_event_loop(move || {
            if let Some(ui) = ui_w.upgrade() {
                f(&ui);
            }
        });
    });
}

/// --ui-kill-confirm: open the kill confirmation dialog on a real (non-system)
/// process from the first snapshot, so the dialog is capturable deterministically.
fn hook_kill_confirm_ui(ui: &AppWindow, shared: Arc<Mutex<Shared>>) {
    after_delay(ui, 2500, move |ui| {
        let (name, pid) = {
            let sh = shared.lock().unwrap();
            sh.latest
                .as_ref()
                .and_then(|snap| {
                    snap.processes
                        .iter()
                        .find(|p| !p.is_system.unwrap_or(false) && p.pid > 4)
                        .map(|p| (p.name.clone().unwrap_or_default(), p.pid as i32))
                })
                .unwrap_or_else(|| ("notepad.exe".to_string(), 9999))
        };
        ui.set_kill_name(name.into());
        ui.set_kill_pid(pid);
        ui.set_show_kill_confirm(true);
    });
}

/// --ui-power: open the power menu overlay.
/// CPU temperature through the PawnIO driver: watch whether it is missing and
/// wire up the buttons. Does nothing in the Store build.
fn hook_cpu_temp(ui: &AppWindow, settings: &Arc<Mutex<Settings>>, shared: &Arc<Mutex<Shared>>) {
    if !cputemp::available() {
        return;
    }
    {
        let (settings, shared) = (settings.clone(), shared.clone());
        std::thread::spawn(move || {
            let mut missing_since: Option<Instant> = None;
            loop {
                std::thread::sleep(Duration::from_secs(2));
                let (remote, asked) = {
                    let s = settings.lock().unwrap();
                    (s.remote, s.cpu_temp_asked)
                };
                let (connected, reading) = {
                    let sh = shared.lock().unwrap();
                    let cpu = sh.latest.as_ref().and_then(|s| s.cpu.as_ref());
                    (sh.connected, cpu.is_some_and(|c| c.temperature.is_some()))
                };
                if !remote && !connected {
                    missing_since = None;
                    continue;
                }
                let status = if remote { cputemp::Status::Hidden } else { cputemp::status(reading) };
                let detail = match status {
                    cputemp::Status::On if !reading => cputemp::helper_detail().unwrap_or_default(),
                    _ => String::new(),
                };
                missing_since = match status {
                    cputemp::Status::NeedsDriver | cputemp::Status::ReadyToTurnOn => {
                        missing_since.or_else(|| Some(Instant::now()))
                    }
                    _ => None,
                };
                let mut sh = shared.lock().unwrap();
                sh.cpu_temp.status = status;
                sh.cpu_temp.detail = detail;
                sh.cpu_temp.prompt =
                    !asked && missing_since.is_some_and(|t| t.elapsed() >= Duration::from_secs(30));
            }
        });
    }
    ui.on_cpu_temp_download(|| update::open_url(cputemp::DOWNLOAD_URL));
    {
        let (settings, shared) = (settings.clone(), shared.clone());
        ui.on_cpu_temp_not_now(move || cpu_temp_answered(&settings, &shared));
    }
    let change = |flag: &'static str, done: &'static str| {
        let (settings, shared) = (settings.clone(), shared.clone());
        move || {
            shared.lock().unwrap().cpu_temp.busy = true;
            let (settings, shared) = (settings.clone(), shared.clone());
            std::thread::spawn(move || {
                let msg = match cputemp::run_as_admin(flag) {
                    Ok(()) => {
                        cpu_temp_answered(&settings, &shared);
                        done.to_string()
                    }
                    Err(e) => format!("CPU temperature wasn't changed. {e}"),
                };
                let mut sh = shared.lock().unwrap();
                sh.cpu_temp.busy = false;
                sh.notice = Some(msg.clone());
                sh.action_msg = Some((msg, Instant::now() + Duration::from_secs(8)));
            });
        }
    };
    ui.on_cpu_temp_turn_on(change("--install-cpu-temp", "CPU temperature is on."));
    ui.on_cpu_temp_turn_off(change("--remove-cpu-temp", "CPU temperature is off."));
}

fn cpu_temp_answered(settings: &Arc<Mutex<Settings>>, shared: &Arc<Mutex<Shared>>) {
    let saved = {
        let mut s = settings.lock().unwrap();
        s.cpu_temp_asked = true;
        s.clone()
    };
    let _ = persist_settings(&saved);
    shared.lock().unwrap().cpu_temp.prompt = false;
}

fn show_cpu_temp(ui: &AppWindow, state: &CpuTemp) {
    let status = match state.status {
        cputemp::Status::Hidden => "",
        cputemp::Status::NeedsDriver => "driver",
        cputemp::Status::ReadyToTurnOn => "turn-on",
        cputemp::Status::On => "on",
    };
    set_str_if_changed!(ui, get_cpu_temp_state, set_cpu_temp_state, status);
    set_str_if_changed!(ui, get_cpu_temp_detail, set_cpu_temp_detail, state.detail.as_str());
    ui.set_cpu_temp_busy(state.busy);
    ui.set_show_cpu_temp(state.prompt);
}

fn hook_power(ui: &AppWindow) {
    after_delay(ui, 1500, |ui| {
        ui.set_show_power(true);
    });
}

/// --ui-power-confirm: open the power overlay on the shutdown confirmation step.
fn hook_power_confirm(ui: &AppWindow) {
    after_delay(ui, 1500, |ui| {
        ui.set_pending_power_action("shutdown".into());
        ui.set_show_power(true);
    });
}

/// --ui-setup: open the Setup dialog (re-syncing the autostart switch from the
/// registry) so it is capturable deterministically.
fn hook_setup(ui: &AppWindow) {
    after_delay(ui, 1500, |ui| {
        ui.set_cfg_start_with_windows(autostart_enabled());
        ui.set_show_setup(true);
    });
}

/// --ui-setup-remote: open Setup with "Monitor another PC" toggled on, so the
/// remote fields are capturable deterministically.
fn hook_setup_remote(ui: &AppWindow) {
    after_delay(ui, 1500, |ui| {
        ui.set_cfg_start_with_windows(autostart_enabled());
        ui.set_cfg_remote(true);
        ui.set_show_setup(true);
    });
}

// ---------- headless smoke test ----------

fn smoke() {
    let s = discover_settings();
    let lan = lan_ip();
    println!(
        "discovered: host={} port={} token={} poll_ms={} remote={} lan_ip={} enableKill={} enablePower={} autostart={}",
        s.host,
        s.port,
        if s.token.is_empty() { "(empty)" } else { "(set)" },
        s.poll_ms,
        if s.remote { "on" } else { "off" },
        if lan.is_empty() { "(offline)" } else { lan.as_str() },
        s.enable_kill,
        s.enable_power,
        if s.start_with_windows { "on" } else { "off" }
    );
    let client = AgentClient::new(&s.host, s.port, s.token);
    match client.health() {
        Ok(h) => println!("health OK: {h}"),
        Err(e) => {
            println!("health FAILED: {e}");
            std::process::exit(1);
        }
    }
    match client.snapshot() {
        Ok(snap) => {
            println!(
                "snapshot OK: pc={} cpu_usage={:?} gpu_usage={:?} procs={}",
                snap.pc_name.as_deref().unwrap_or("?"),
                snap.cpu.as_ref().and_then(|c| c.usage),
                snap.gpu.as_ref().and_then(|g| g.usage),
                snap.processes.len()
            );
            if snap.cpu.is_none() || snap.memory.is_none() {
                println!("SNAPSHOT INCOMPLETE");
                std::process::exit(2);
            }
            println!("SMOKE PASS");
        }
        Err(e) => {
            println!("snapshot FAILED: {e}");
            std::process::exit(2);
        }
    }
}

// ---------- settings discovery & persistence ----------

fn settings_path() -> std::path::PathBuf {
    let exe = std::env::current_exe().unwrap_or_default();
    let dir = store::data_dir()
        .unwrap_or_else(|| exe.parent().unwrap_or(std::path::Path::new(".")).to_path_buf());
    let cg = dir.join("coregauge.json");
    if cg.exists() || !dir.join("pulsewin.json").exists() {
        cg
    } else {
        dir.join("pulsewin.json")
    }
}

fn s_snapshot(settings: &Arc<Mutex<Settings>>) -> Settings {
    settings.lock().unwrap().clone()
}

fn persist_settings(s: &Settings) -> Result<(), String> {
    std::fs::write(settings_path(), settings_json(s).to_string()).map_err(|e| e.to_string())
}

fn settings_json(s: &Settings) -> serde_json::Value {
    let mut json = serde_json::json!({
        "host": s.host, "poll_ms": s.poll_ms,
        "start_with_windows": s.start_with_windows, "light_theme": s.light_theme,
        "remote": s.remote, "auto_update": s.auto_update, "last_update_check": s.last_update_check,
        "cpu_temp_asked": s.cpu_temp_asked,
    });
    // Local mode takes port/token from the agent's config.json; never pin a copy.
    if s.remote {
        json["port"] = s.port.into();
        json["token"] = s.token.clone().into();
        if let Some(url) = &s.relay_url {
            json["relay_url"] = url.clone().into();
        }
        if let Some(dt) = &s.relay_device_token {
            json["relay_device_token"] = dt.clone().into();
        }
        if let Some(aid) = &s.relay_agent_id {
            json["relay_agent_id"] = aid.clone().into();
        }
    }
    json
}

fn check_update_cli() {
    match update::check_update_status() {
        update::UpdateStatus::Available(info) => println!(
            "CoreGauge v{}: update available -> v{} ({})",
            update::CURRENT_VERSION,
            info.version,
            info.url
        ),
        update::UpdateStatus::UpToDate => {
            println!("CoreGauge v{}: up to date", update::CURRENT_VERSION);
        }
        update::UpdateStatus::Unavailable => println!(
            "CoreGauge v{}: update check unavailable (offline or error)",
            update::CURRENT_VERSION
        ),
    }
}

/// Claim the single update slot; false when a check or install is under way.
fn begin_update_work(shared: &Arc<Mutex<Shared>>) -> bool {
    !std::mem::replace(&mut shared.lock().unwrap().checking_update, true)
}

/// Check GitHub, show the result, and install a newer version when this copy
/// updates itself. Runs off the UI thread and releases the update slot.
/// `quiet`: a background check, which only speaks up when there is an update.
fn check_and_update(
    ui_w: &slint::Weak<AppWindow>,
    settings: &Arc<Mutex<Settings>>,
    shared: &Arc<Mutex<Shared>>,
    quiet: bool,
) {
    let res = update::check_update_status();
    let snap = {
        let mut s = settings.lock().unwrap();
        s.last_update_check =
            update::recorded_check_time(s.last_update_check, &res, update::now_unix_secs());
        s.clone()
    };
    // Saved before any install: a release that fails to install is retried a
    // day later, not on every start.
    let saved = persist_settings(&snap).is_ok();
    let found = match res {
        update::UpdateStatus::Available(info) => {
            shared.lock().unwrap().update = Some(info.clone());
            let version = info.version.clone();
            let _ = ui_w.upgrade_in_event_loop(move |ui| {
                ui.set_update_badge(format!("Update v{version}").into());
                ui.set_update_status(format!("Update available: v{version}").into());
            });
            Some(info)
        }
        update::UpdateStatus::UpToDate => {
            let _ = ui_w.upgrade_in_event_loop(move |ui| {
                ui.set_update_badge("".into());
                if !quiet {
                    ui.set_update_status(
                        format!("Up to date (v{})", update::CURRENT_VERSION).into(),
                    );
                }
            });
            None
        }
        update::UpdateStatus::Unavailable => {
            if !quiet {
                set_update_status(ui_w, "Could not check for updates.".into());
            }
            None
        }
    };
    if let Some(update::ReleaseInfo { version, installer: Some(installer), .. }) = found {
        if snap.auto_update && saved && update::is_installed() {
            install_update(ui_w, shared, &version, &installer);
            return;
        }
    }
    shared.lock().unwrap().checking_update = false;
}

/// Download, verify and start the installer, which then replaces this process.
fn install_update(
    ui_w: &slint::Weak<AppWindow>,
    shared: &Arc<Mutex<Shared>>,
    version: &str,
    installer: &update::Installer,
) {
    set_update_status(ui_w, format!("Installing v{version}\u{2026} CoreGauge will restart."));
    let result = update::download_installer(installer);
    let shared = shared.clone();
    let _ = ui_w.upgrade_in_event_loop(move |ui| {
        let started = result.and_then(|exe| update::run_installer(&exe, ui.window().is_visible()));
        if let Err(e) = started {
            ui.set_update_status(format!("Update failed: {e}.").into());
        }
        shared.lock().unwrap().checking_update = false;
    });
}

fn set_update_status(ui_w: &slint::Weak<AppWindow>, text: String) {
    let _ = ui_w.upgrade_in_event_loop(move |ui| ui.set_update_status(text.into()));
}

/// Headless poll diagnostic (no window): poll the agent at the configured
/// interval and print this process's private bytes every 10 s. If private
/// bytes stay flat here while the full app grows, the growth is UI-side.
fn poll_only() {
    let s = discover_settings();
    println!(
        "poll-only: {}:{} every {} ms (heartbeat every 30 s; measure RAM externally)",
        s.host,
        s.port,
        s.poll_ms.max(250)
    );
    let client = AgentClient::new(&s.host, s.port, s.token);
    let poll = Duration::from_millis(s.poll_ms.max(250));
    let start = Instant::now();
    let mut last_report = Instant::now();
    let mut ticks: u64 = 0;
    let mut oks: u64 = 0;
    let mut last_err = String::new();
    loop {
        match client.snapshot() {
            Ok(_) => {
                oks += 1;
                last_err.clear();
            }
            Err(e) => last_err = e,
        }
        ticks += 1;
        if last_report.elapsed() >= Duration::from_secs(30) {
            let err_note = if last_err.is_empty() {
                String::new()
            } else {
                format!(" last_err={last_err}")
            };
            println!(
                "t={:.0}s ticks={ticks} ok={oks}{err_note}",
                start.elapsed().as_secs_f64()
            );
            last_report = Instant::now();
        }
        std::thread::sleep(poll);
    }
}

fn exe_dir() -> Option<std::path::PathBuf> {
    std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|d| d.to_path_buf()))
}

/// Where settings and the agent's config live: next to the exe, or the
/// per-user data folder for a Store install (its exe folder is read-only).
fn state_dir() -> Option<std::path::PathBuf> {
    store::data_dir().or_else(exe_dir)
}

fn agent_config_candidates(
    exe_dir: Option<&std::path::Path>,
    local_app_data: Option<&str>,
) -> Vec<std::path::PathBuf> {
    let mut out = Vec::new();
    if let Some(dir) = exe_dir {
        let mut base = dir.to_path_buf();
        for _ in 0..3 {
            out.push(base.join("config.json"));
            out.push(base.join("pulse-agent").join("config.json"));
            out.push(base.join("..").join("PulseAgent").join("config.json"));
            base = base.join("..");
        }
    }
    if let Some(la) = local_app_data {
        if !la.trim().is_empty() {
            out.push(std::path::Path::new(la).join("PulseAgent").join("config.json"));
        }
    }
    out
}

fn read_first_json_object(paths: &[std::path::PathBuf]) -> Option<serde_json::Value> {
    for p in paths {
        let Ok(text) = std::fs::read_to_string(p) else {
            continue;
        };
        // Notepad / PowerShell 5 may save the file with a UTF-8 BOM.
        let text = text.trim_start_matches('\u{feff}');
        if let Ok(v) = serde_json::from_str::<serde_json::Value>(text) {
            if v.is_object() {
                return Some(v);
            }
        }
    }
    None
}

/// "port" as a usable TCP port; None when missing or outside 1-65535.
fn json_port(v: &serde_json::Value) -> Option<u16> {
    v.get("port")
        .and_then(|x| x.as_u64())
        .and_then(|p| u16::try_from(p).ok())
        .filter(|&p| p > 0)
}

fn apply_conn_fields(out: &mut Settings, v: &serde_json::Value) {
    if let Some(h) = v.get("host").and_then(|x| x.as_str()) {
        out.host = h.to_string();
    }
    if let Some(p) = json_port(v) {
        out.port = p;
    }
    if let Some(t) = v.get("token").and_then(|x| x.as_str()) {
        out.token = t.to_string();
    }
    // Agent config flags (camelCase) — informational UI gating only.
    if let Some(k) = v.get("enableKill").and_then(|x| x.as_bool()) {
        out.enable_kill = k;
    }
    if let Some(p) = v.get("enablePower").and_then(|x| x.as_bool()) {
        out.enable_power = p;
    }
}

/// Auto-discover agent connection: own coregauge.json/pulsewin.json supplies UI
/// prefs and (remote mode only) the connection; in local mode port/token/flags
/// always come from the first parseable agent config.json in priority order
/// (exe dir, pulse-agent/config.json, ../PulseAgent/config.json,
/// %LOCALAPPDATA%\PulseAgent\config.json).
fn discover_settings_from(
    exe_dir: Option<&std::path::Path>,
    local_app_data: Option<&str>,
) -> Settings {
    let mut out = Settings::default();
    let mut pulsewin_paths = Vec::new();
    if let Some(dir) = exe_dir {
        let mut base = dir.to_path_buf();
        for _ in 0..3 {
            pulsewin_paths.push(base.join("coregauge.json"));
            pulsewin_paths.push(base.join("pulsewin.json"));
            base = base.join("..");
        }
    }
    if let Some(v) = read_first_json_object(&pulsewin_paths) {
        apply_conn_fields(&mut out, &v);
        if let Some(ms) = v.get("poll_ms").and_then(|x| x.as_u64()) {
            out.poll_ms = ms;
        }
        if let Some(t) = v.get("light_theme").and_then(|x| x.as_bool()) {
            out.light_theme = t;
        }
        if let Some(r) = v.get("remote").and_then(|x| x.as_bool()) {
            out.remote = r;
        }
        if let Some(a) = v.get("auto_update").and_then(|x| x.as_bool()) {
            out.auto_update = a;
        }
        if let Some(ts) = v.get("last_update_check").and_then(|x| x.as_u64()) {
            out.last_update_check = Some(ts);
        }
        if let Some(a) = v.get("cpu_temp_asked").and_then(|x| x.as_bool()) {
            out.cpu_temp_asked = a;
        }
        if let Some(u) = v
            .get("relay_url")
            .and_then(|x| x.as_str())
            .filter(|s| !s.is_empty())
        {
            out.relay_url = Some(u.to_string());
        }
        if let Some(dt) = v
            .get("relay_device_token")
            .and_then(|x| x.as_str())
            .filter(|s| !s.is_empty())
        {
            out.relay_device_token = Some(dt.to_string());
        }
        if let Some(aid) = v
            .get("relay_agent_id")
            .and_then(|x| x.as_str())
            .filter(|s| !s.is_empty())
        {
            out.relay_agent_id = Some(aid.to_string());
        }
    }
    // Local mode: the agent's config.json is authoritative, so a stale token in
    // our own settings file can never cause a 401.
    if !out.remote {
        let candidates = agent_config_candidates(exe_dir, local_app_data);
        if let Some(v) = read_first_json_object(&candidates) {
            apply_conn_fields(&mut out, &v);
        }
    }
    // Remote monitoring is OPT-IN: with it off the app only ever talks to the
    // local agent, no matter what host a discovered config or an old settings
    // file claims.
    if !out.remote {
        out.host = "127.0.0.1".into();
        out.relay_url = None;
        out.relay_device_token = None;
        out.relay_agent_id = None;
    }
    out
}

fn discover_settings() -> Settings {
    let dir = state_dir();
    let la = std::env::var("LOCALAPPDATA").ok();
    let mut out = discover_settings_from(dir.as_deref(), la.as_deref());
    // Registry is the source of truth for autostart — pulsewin.json's copy is
    // informational only.
    out.start_with_windows = autostart_enabled();
    out
}

/// Port + token of the LOCAL agent's config.json (unified with discovery order).
fn local_conn_defaults() -> (u16, String) {
    let dir = state_dir();
    let la = std::env::var("LOCALAPPDATA").ok();
    let candidates = agent_config_candidates(dir.as_deref(), la.as_deref());
    if let Some(v) = read_first_json_object(&candidates) {
        let port = json_port(&v).unwrap_or(8770);
        let token = v
            .get("token")
            .and_then(|x| x.as_str())
            .unwrap_or("")
            .to_string();
        return (port, token);
    }
    (8770, String::new())
}

/// In local mode, if 127.0.0.1:<port>/health is unreachable, look for a
/// sibling CoreGaugeAgent.exe or pulse-agent/supervise_agent.py and spawn it
/// detached with CREATE_NO_WINDOW so PulseWin acts as a unified 2-in-1 app.
fn ensure_local_host_running(host: &str, port: u16, token: &str) {
    if host != "127.0.0.1" && !host.eq_ignore_ascii_case("localhost") {
        return;
    }
    if AgentClient::new("127.0.0.1", port, token.to_string())
        .health()
        .is_ok()
    {
        return;
    }
    let Some(dir) = exe_dir() else { return };
    let mut exe_cands = Vec::new();
    let mut py_cands = Vec::new();
    let mut base = dir;
    for _ in 0..3 {
        // PulseAgent.exe: the agent's name before 1.1.1.
        for name in ["CoreGaugeAgent.exe", "PulseAgent.exe"] {
            exe_cands.push(base.join(name));
            exe_cands.push(base.join("pulse-agent").join(name));
            exe_cands.push(base.join("..").join("PulseAgent").join(name));
        }
        py_cands.push(base.join("pulse-agent").join("supervise_agent.py"));
        py_cands.push(base.join("..").join("PulseAgent").join("supervise_agent.py"));
        base = base.join("..");
    }
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    for exe in exe_cands {
        if exe.is_file() {
            let mut cmd = std::process::Command::new(&exe);
            if let Some(parent) = exe.parent() {
                cmd.current_dir(parent);
            }
            if let Ok(child) = cmd
                .stdin(std::process::Stdio::null())
                .stdout(std::process::Stdio::null())
                .stderr(std::process::Stdio::null())
                .creation_flags(CREATE_NO_WINDOW)
                .spawn()
            {
                store::remember_agent(child);
            }
            return;
        }
    }
    for script in py_cands {
        if script.is_file() {
            for py in ["pythonw", "python"] {
                let mut cmd = std::process::Command::new(py);
                if let Some(parent) = script.parent() {
                    cmd.current_dir(parent);
                }
                if cmd
                    .arg(&script)
                    .stdin(std::process::Stdio::null())
                    .stdout(std::process::Stdio::null())
                    .stderr(std::process::Stdio::null())
                    .creation_flags(CREATE_NO_WINDOW)
                    .spawn()
                    .is_ok()
                {
                    return;
                }
            }
        }
    }
}

/// Re-check PID + process name against the latest snapshot before sending kill
/// so a reused PID or already-exited process is caught cleanly.
fn verify_kill_target(
    latest: Option<&Snapshot>,
    pid: i32,
    expected_name: &str,
) -> Result<(), String> {
    let Some(snap) = latest else {
        return Ok(());
    };
    let Some(proc_entry) = snap.processes.iter().find(|p| p.pid == pid as i64) else {
        return Err(format!(
            "Kill aborted — {expected_name} (PID {pid}) is no longer in the process list"
        ));
    };
    let actual = proc_entry.name.as_deref().unwrap_or("");
    if !actual.eq_ignore_ascii_case(expected_name) {
        return Err(format!(
            "Kill aborted — PID {pid} now belongs to {actual} (expected {expected_name})"
        ));
    }
    Ok(())
}

fn tasklist_csv_has_pid(stdout: &str, exe: &str, pid: i64) -> bool {
    let prefix = format!("\"{}\",\"{pid}\"", exe.to_ascii_lowercase());
    stdout
        .lines()
        .any(|line| line.trim().to_ascii_lowercase().starts_with(&prefix))
}

// ---------- start-with-Windows (HKCU Run key) ----------

const RUN_KEY: &str = r"Software\Microsoft\Windows\CurrentVersion\Run";
const RUN_VALUE: &str = "CoreGauge";
const LEGACY_RUN_VALUE: &str = "PulseWin";

/// Current HKCU Run value for CoreGauge (or legacy PulseWin), if any.
fn autostart_value() -> Option<String> {
    use winreg::enums::HKEY_CURRENT_USER;
    use winreg::RegKey;
    let key = RegKey::predef(HKEY_CURRENT_USER).open_subkey(RUN_KEY).ok()?;
    key.get_value::<String, _>(RUN_VALUE)
        .ok()
        .or_else(|| key.get_value::<String, _>(LEGACY_RUN_VALUE).ok())
}

/// True when the Run key holds a non-empty value. The registry is the source
/// of truth — pulsewin.json's copy is informational only.
fn autostart_enabled() -> bool {
    if store::is_packaged() {
        return store::startup_enabled();
    }
    autostart_value()
        .map(|v| !v.trim().is_empty())
        .unwrap_or(false)
}

/// Point (on) or remove (off) the per-user Run entry at the current exe.
/// HKCU needs no admin and affects the current user only.
fn set_autostart(on: bool) -> Result<(), String> {
    if store::is_packaged() {
        return store::set_startup(on);
    }
    use winreg::enums::HKEY_CURRENT_USER;
    use winreg::RegKey;
    let hkcu = RegKey::predef(HKEY_CURRENT_USER);
    let (key, _) = hkcu
        .create_subkey(RUN_KEY)
        .map_err(|e| e.to_string())?;
    if on {
        let exe = std::env::current_exe().map_err(|e| e.to_string())?;
        // Tray-only at login: --minimized starts the app hidden in the tray
        // (the agent serves phone/remote regardless of the window).
        let cmd = format!("\"{}\" --minimized", exe.display());
        key.set_value(RUN_VALUE, &cmd).map_err(|e| e.to_string())?;
        let _ = key.delete_value(LEGACY_RUN_VALUE);
    } else {
        let _ = key.delete_value(RUN_VALUE);
        let _ = key.delete_value(LEGACY_RUN_VALUE);
    }
    Ok(())
}

/// --autostart-check: print registry state + exe path, exit (no window).
fn autostart_check() {
    let exe = std::env::current_exe()
        .map(|p| p.display().to_string())
        .unwrap_or_default();
    match autostart_value() {
        Some(v) => println!("autostart: ON\nrun value: {v}\nexe: {exe}"),
        None => println!("autostart: OFF (no Run value)\nexe: {exe}"),
    }
}

// ---------- formatting ----------

fn fmt_pct(v: Option<f64>) -> SharedString {
    match v {
        Some(x) => format!("{x:.0}%").into(),
        None => "—".into(),
    }
}

fn fmt_gb(used: Option<f64>, total: Option<f64>) -> SharedString {
    match (used, total) {
        (Some(u), Some(t)) => format!("{u:.1} / {t:.1} GB").into(),
        _ => "—".into(),
    }
}

/// "3.0/12.0 GB"; nothing when the GPU reports no memory of its own.
fn gpu_memory(gpu: &Gpu) -> Option<String> {
    match (gpu.memory_used_gb, gpu.memory_total_gb) {
        (Some(u), Some(t)) if t > 0.0 => Some(format!("{u:.1}/{t:.1} GB")),
        _ => None,
    }
}

fn gpu_line(gpu: &Gpu) -> GaugeLine {
    let mut readings = vec![fmt_pct(gpu.usage).to_string()];
    readings.extend(gpu.temperature.map(|t| format!("{t:.0}°C")));
    readings.extend(gpu_memory(gpu));
    GaugeLine {
        name: gpu.name.as_deref().unwrap_or("GPU").into(),
        readings: readings.join(" · ").into(),
    }
}

fn fmt_uptime(secs: f64) -> SharedString {
    let s = secs as i64;
    let (d, h, m) = (s / 86400, (s % 86400) / 3600, (s % 3600) / 60);
    if d > 0 {
        format!("{d}d {h}h {m}m").into()
    } else if h > 0 {
        format!("{h}h {m}m").into()
    } else {
        format!("{m}m").into()
    }
}

// ---------- power / kill result messages ----------

/// POST /power and turn the reply into a user-facing one-liner.
/// Both ok:true and ok:false come back as HTTP 200 (see PROTOCOL.md);
/// cancel-with-nothing-pending (rc 1116) is reported as harmless.
fn power_msg(client: &AgentClient, action: &str) -> String {
    match client.power(action) {
        Ok(body) => match serde_json::from_str::<serde_json::Value>(&body) {
            Ok(v) => {
                if v["ok"].as_bool().unwrap_or(false) {
                    let delay = v["delaySeconds"].as_f64().unwrap_or(0.0) as i64;
                    match action {
                        "shutdown" => format!("Shutdown scheduled — the PC powers off in {delay} s."),
                        "restart" => format!("Restart scheduled — the PC reboots in {delay} s."),
                        _ => "Pending power action cancelled.".into(),
                    }
                } else {
                    let rc = v["returncode"].as_i64().unwrap_or(-1);
                    let detail = v["detail"].as_str().unwrap_or("");
                    if rc == 1116 {
                        "Nothing was pending — cancel was harmless.".into()
                    } else {
                        format!("Power command reported failure (rc {rc}): {detail}")
                    }
                }
            }
            Err(_) => format!("Power response: {body}"),
        },
        Err(e) => {
            if e.contains("403") {
                "Power is disabled in the agent's config (enablePower).".into()
            } else {
                format!("Power call failed — {e}")
            }
        }
    }
}

// ---------- headless wire probes (destructive endpoints, safe targets) ----------

/// --probe-kill: spawn a self-owned dummy (ping 127.0.0.1), ask the agent to
/// kill it, verify it is gone. Never touches anything but the dummy.
fn probe_kill() {
    let s = discover_settings();
    println!(
        "probe-kill: agent {}:{} token={}",
        s.host,
        s.port,
        if s.token.is_empty() { "(empty)" } else { "(set)" }
    );
    if !s.enable_kill {
        println!("SKIP: enableKill is false in the discovered config");
        return;
    }
    let spawned = std::process::Command::new("ping")
        .args(["-n", "120", "127.0.0.1"])
        .creation_flags(0x0800_0000) // CREATE_NO_WINDOW
        .spawn();
    let Ok(mut child) = spawned else {
        println!("probe-kill: could not spawn dummy — FAIL");
        std::process::exit(2);
    };
    let pid = child.id() as i64;
    println!("probe-kill: dummy ping pid={pid} — asking agent to kill it");
    std::thread::sleep(Duration::from_millis(800));
    let client = AgentClient::new(&s.host, s.port, s.token);
    let body = match client.kill(pid) {
        Ok(b) => b,
        Err(e) => {
            println!("probe-kill: agent refused: {e} — FAIL");
            let _ = child.kill();
            std::process::exit(1);
        }
    };
    println!("probe-kill: agent said: {body}");
    std::thread::sleep(Duration::from_millis(800));
    let alive = std::process::Command::new("tasklist")
        .args(["/FO", "CSV", "/NH", "/FI", &format!("PID eq {pid}")])
        .creation_flags(0x0800_0000)
        .output()
        .map(|o| tasklist_csv_has_pid(&String::from_utf8_lossy(&o.stdout), "ping.exe", pid))
        .unwrap_or(false);
    if alive {
        println!("probe-kill: dummy still alive after kill — FAIL");
        let _ = child.kill();
        std::process::exit(1);
    }
    println!("PROBE-KILL PASS");
}

/// --probe-power: POST cancel (always harmless per protocol) and report.
fn probe_power() {
    let s = discover_settings();
    println!(
        "probe-power: agent {}:{} token={}",
        s.host,
        s.port,
        if s.token.is_empty() { "(empty)" } else { "(set)" }
    );
    let client = AgentClient::new(&s.host, s.port, s.token);
    let msg = power_msg(&client, "cancel");
    println!("probe-power: {msg}");
    if msg.contains("cancelled") || msg.contains("harmless") || msg.contains("disabled") {
        println!("PROBE-POWER PASS");
    } else {
        println!("PROBE-POWER inconclusive — FAIL");
        std::process::exit(1);
    }
}

fn has_premium(premium: Option<&Premium>) -> bool {
    premium.is_some_and(|p| p.mode == "enforced" && p.entitled)
}

/// Relay pill text + green/amber. Premium wording only once the relay
/// enforces it; in stub mode (free testing) the pill stays "Relay on".
fn relay_pill(connected: Option<bool>, premium: Option<&Premium>) -> (&'static str, bool) {
    let enforced = premium.filter(|p| p.mode == "enforced");
    match (connected, enforced) {
        (Some(true), Some(p)) if p.entitled => ("Relay on \u{00b7} Premium", true),
        (Some(true), Some(_)) => ("Relay needs Premium", false),
        (Some(true), None) => ("Relay on", true),
        (Some(false), _) => ("Relay off", false),
        (None, _) => ("", false),
    }
}

/// Toast for a Premium change the relay pushed (purchase, renewal after a
/// lapse, expiry, refund). None when nothing user-visible changed.
fn premium_change_msg(old: Option<&Premium>, new: Option<&Premium>) -> Option<&'static str> {
    let (old, new) = (old?, new?);
    if new.mode != "enforced" || old.entitled == new.entitled {
        return None;
    }
    // Leaving free testing for "enforced, not entitled" is not an expiry.
    if !new.entitled && old.mode != "enforced" {
        return None;
    }
    Some(if new.entitled {
        "Premium unlocked \u{2014} remote access via the relay is on."
    } else {
        "Premium ended \u{2014} remote access is off. The LAN keeps working."
    })
}

// ---------- LAN PIN pairing state & helpers ----------

/// Display snapshot derived from [`HostPinState`] for the Slint host pairing card.
#[derive(Debug, Clone, PartialEq, Eq)]
struct PinDisplay {
    code_text: String,
    countdown_text: String,
    active: bool,
}

/// Pure host-side PIN lifecycle (active -> countdown -> expired).
/// Never silently rotates when expired; a fresh PIN requires an explicit
/// `set_active()` from opening Setup or pressing "New code".
#[derive(Debug, Clone, Default)]
struct HostPinState {
    code: String,
    expires_at: Option<Instant>,
    expired: bool,
}

impl HostPinState {
    fn set_active(&mut self, code: String, expires_in: u32, now: Instant) {
        if expires_in == 0 || code.is_empty() {
            self.clear_expired();
            return;
        }
        self.code = code;
        self.expires_at = Some(now + Duration::from_secs(u64::from(expires_in)));
        self.expired = false;
    }

    fn clear_expired(&mut self) {
        self.code.clear();
        self.expires_at = None;
        self.expired = true;
    }

    fn clear_idle(&mut self) {
        self.code.clear();
        self.expires_at = None;
        self.expired = false;
    }

    fn is_tracking(&self) -> bool {
        self.expires_at.is_some()
    }

    fn active_code(&self) -> Option<String> {
        if self
            .expires_at
            .is_some_and(|deadline| Instant::now() < deadline)
            && !self.code.is_empty()
        {
            Some(self.code.clone())
        } else {
            None
        }
    }

    /// Advance countdown to `now` and compute the UI display fields.
    fn tick(&mut self, now: Instant) -> PinDisplay {
        if let Some(deadline) = self.expires_at {
            if now >= deadline {
                self.clear_expired();
            } else {
                let rem = deadline.saturating_duration_since(now);
                let secs = rem.as_secs() + u64::from(rem.subsec_nanos() > 0);
                return PinDisplay {
                    code_text: pairing::format_code_spaced(&self.code),
                    countdown_text: format_pin_countdown(secs, false),
                    active: true,
                };
            }
        }
        PinDisplay {
            code_text: String::new(),
            countdown_text: format_pin_countdown(0, self.expired),
            active: false,
        }
    }
}

fn format_pin_countdown(remaining_secs: u64, expired: bool) -> String {
    if remaining_secs > 0 {
        format!("{remaining_secs}s left")
    } else if expired {
        "Expired".to_string()
    } else {
        String::new()
    }
}

fn apply_pin_display(ui: &AppWindow, disp: &PinDisplay) {
    set_str_if_changed!(
        ui,
        get_host_pin_code,
        set_host_pin_code,
        disp.code_text.as_str()
    );
    set_str_if_changed!(
        ui,
        get_host_pin_countdown,
        set_host_pin_countdown,
        disp.countdown_text.as_str()
    );
    if ui.get_host_pin_active() != disp.active {
        ui.set_host_pin_active(disp.active);
    }
}

/// Tracks the currently selected LAN scan row so PIN pairing enforces
/// `expected_agent_id` when pairing with that normalized `(host, port)`.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
struct SelectedDiscoveredPc {
    host: String,
    port: u16,
    agent_id: String,
}

impl SelectedDiscoveredPc {
    fn set(&mut self, host: &str, port: u16, agent_id: &str) {
        self.host = host.trim().to_string();
        self.port = port;
        self.agent_id = agent_id.trim().to_string();
    }

    fn clear(&mut self) {
        self.host.clear();
        self.port = 0;
        self.agent_id.clear();
    }

    fn expected_agent_id_for(&self, host: &str, port: u16) -> Option<String> {
        if self.agent_id.is_empty() || self.host.is_empty() || self.port != port {
            return None;
        }
        if api::normalize_pair_ip(host) == api::normalize_pair_ip(&self.host) {
            Some(self.agent_id.clone())
        } else {
            None
        }
    }
}

/// Pure host QR / pairing link payload derived from this PC's local agent
/// plus the currently active `/pair/start` PIN (if any).
#[derive(Debug, Clone, PartialEq, Eq)]
struct HostPairLink {
    uri: String,
    code_spaced: String,
}

fn build_host_pair_link(
    lan_host: &str,
    port: u16,
    token: &str,
    pc_name: &str,
    active_pin: Option<&str>,
) -> Option<HostPairLink> {
    let host = lan_host.trim();
    if host.is_empty() || token.is_empty() || port == 0 {
        return None;
    }
    let norm_pin = active_pin.and_then(api::normalize_pair_code);
    let uri = pairing::pair_uri(host, port, token, pc_name, norm_pin.as_deref());
    let code_spaced = norm_pin
        .as_deref()
        .map(pairing::format_code_spaced)
        .unwrap_or_default();
    Some(HostPairLink { uri, code_spaced })
}

fn host_pc_name(remote: bool, ui_pc_name: &str) -> String {
    if !remote && !ui_pc_name.trim().is_empty() {
        ui_pc_name.trim().to_string()
    } else {
        std::env::var("COMPUTERNAME").unwrap_or_default()
    }
}

/// Sync the host "Pair a device" QR image and link with THIS PC's local agent
/// and the active `/pair/start` PIN (`None` omits `code=` from the link).
/// Returns true if a valid host pairing link is present.
fn refresh_host_pair_qr(
    ui: &AppWindow,
    settings: &Arc<Mutex<Settings>>,
    active_pin: Option<&str>,
) -> bool {
    let (port, token) = local_agent_conn(settings);
    let remote = settings.lock().unwrap().remote;
    let host = lan_ip();
    let pc = host_pc_name(remote, ui.get_pc_name().as_str());
    match build_host_pair_link(&host, port, &token, &pc, active_pin) {
        Some(link) => {
            let changed = ui.get_pair_uri().as_str() != link.uri.as_str();
            set_str_if_changed!(ui, get_pair_uri, set_pair_uri, link.uri.as_str());
            set_str_if_changed!(ui, get_pair_code, set_pair_code, link.code_spaced.as_str());
            if changed {
                if let Some(img) = pairing::qr_image(&link.uri, 4) {
                    ui.set_pair_qr(img);
                }
            }
            true
        }
        None => {
            set_str_if_changed!(ui, get_pair_uri, set_pair_uri, "");
            set_str_if_changed!(ui, get_pair_code, set_pair_code, "");
            ui.set_pair_qr(slint::Image::default());
            false
        }
    }
}

/// Port and master token for THIS PC's local agent (used by loopback-only
/// host pairing calls even when the UI is currently watching a remote PC).
fn local_agent_conn(settings: &Arc<Mutex<Settings>>) -> (u16, String) {
    let (lport, ltoken) = local_conn_defaults();
    let s = settings.lock().unwrap();
    if !s.remote && !s.token.is_empty() {
        (s.port, s.token.clone())
    } else if !ltoken.is_empty() {
        (lport, ltoken)
    } else {
        (lport, String::new())
    }
}

fn start_host_pin_request(
    ui: &AppWindow,
    settings: &Arc<Mutex<Settings>>,
    host_pin: &Arc<Mutex<HostPinState>>,
    load_devices: bool,
) {
    if ui.get_host_pin_busy() {
        return;
    }
    let (port, token) = local_agent_conn(settings);
    if token.is_empty() {
        let disp = {
            let mut st = host_pin.lock().unwrap();
            st.clear_idle();
            st.tick(Instant::now())
        };
        apply_pin_display(ui, &disp);
        refresh_host_pair_qr(ui, settings, None);
        ui.set_host_pin_status("Local agent is not configured on this PC.".into());
        return;
    }
    ui.set_host_pin_busy(true);
    ui.set_host_pin_status("".into());
    let ui_w = ui.as_weak();
    let host_pin = host_pin.clone();
    let settings = settings.clone();
    std::thread::spawn(move || {
        let client = AgentClient::new("127.0.0.1", port, token);
        let pin_res = client.pair_start();
        let devs_res = if load_devices && pin_res.is_ok() {
            Some(client.devices())
        } else {
            None
        };
        let now = Instant::now();
        let _ = slint::invoke_from_event_loop(move || {
            let Some(ui) = ui_w.upgrade() else { return };
            ui.set_host_pin_busy(false);
            match pin_res {
                Ok(started) => {
                    let active_code = started.code.clone();
                    let disp = {
                        let mut st = host_pin.lock().unwrap();
                        st.set_active(started.code, started.expires_in, now);
                        st.tick(now)
                    };
                    apply_pin_display(&ui, &disp);
                    refresh_host_pair_qr(
                        &ui,
                        &settings,
                        disp.active.then_some(active_code.as_str()),
                    );
                    match devs_res {
                        Some(Ok(devs)) => {
                            let rows: Vec<PairedDeviceRow> =
                                devs.iter().map(paired_device_row).collect();
                            ui.set_paired_devices(ModelRc::new(VecModel::from(rows)));
                            ui.set_host_pin_status("".into());
                        }
                        Some(Err(e)) => {
                            ui.set_host_pin_status(
                                format!("Could not load paired devices: {e}").into(),
                            );
                        }
                        None => {
                            ui.set_host_pin_status("".into());
                        }
                    }
                }
                Err(e) => {
                    let disp = {
                        let mut st = host_pin.lock().unwrap();
                        st.clear_idle();
                        st.tick(now)
                    };
                    apply_pin_display(&ui, &disp);
                    refresh_host_pair_qr(&ui, &settings, None);
                    ui.set_host_pin_status(format!("Could not start pairing code: {e}").into());
                }
            }
        });
    });
}

/// Apply a successful LAN `POST /pair` result into `Settings`, writing
/// host/port/token into the same fields used by the manual token path plus
/// the optional inline relay fields (clearing stale relay fields if absent).
fn apply_paired_to_settings(s: &mut Settings, host: &str, port: u16, paired: &api::Paired) {
    s.remote = true;
    s.host = host.trim().to_string();
    s.port = port;
    s.token = paired.token.clone();
    match (&paired.relay_url, &paired.device_token) {
        (Some(url), Some(dt)) if !url.is_empty() && !dt.is_empty() => {
            s.relay_url = Some(url.clone());
            s.relay_device_token = Some(dt.clone());
            s.relay_agent_id = (!paired.agent_id.is_empty()).then(|| paired.agent_id.clone());
        }
        _ => {
            s.relay_url = None;
            s.relay_device_token = None;
            s.relay_agent_id = None;
        }
    }
}

fn format_iso_short(ts: &str) -> String {
    let t = ts.trim();
    let b = t.as_bytes();
    if b.len() >= 16 && b[4] == b'-' && b[7] == b'-' && (b[10] == b'T' || b[10] == b' ') && b[13] == b':' {
        let suffix = if t.ends_with('Z') || t.ends_with('z') {
            " UTC"
        } else {
            ""
        };
        format!("{} {}{}", &t[..10], &t[11..16], suffix)
    } else {
        t.to_string()
    }
}

fn format_device_detail(ip: &str, last_used_at: &str, created_at: &str) -> String {
    let mut parts: Vec<String> = Vec::new();
    let ip = ip.trim();
    if !ip.is_empty() {
        parts.push(ip.to_string());
    }
    if !last_used_at.trim().is_empty() {
        parts.push(format!("Last seen {}", format_iso_short(last_used_at)));
    } else if !created_at.trim().is_empty() {
        parts.push(format!("Paired {}", format_iso_short(created_at)));
    }
    parts.join(" \u{00b7} ")
}

fn paired_device_row(dev: &api::PairedDevice) -> PairedDeviceRow {
    let label = dev.label.trim();
    PairedDeviceRow {
        id: dev.id.clone().into(),
        label: if label.is_empty() {
            "Paired Device".into()
        } else {
            label.into()
        },
        detail: format_device_detail(&dev.ip, &dev.last_used_at, &dev.created_at).into(),
    }
}

fn discovered_pc_row(row: &discover::DiscoveredRow) -> DiscoveredPcRow {
    DiscoveredPcRow {
        pc_name: row.pc_name.clone().into(),
        host: row.host.clone().into(),
        port: row.port.to_string().into(),
        host_port: row.host_port.clone().into(),
        agent_id: row.agent_id.clone().into(),
        ready: row.ready,
        duplicate_agent_id: row.duplicate_agent_id,
    }
}

fn lan_scan_status_text(total: usize, ready: usize) -> String {
    if total == 0 {
        return "No CoreGauge PCs found on your LAN.".into();
    }
    let noun = if total == 1 { "PC" } else { "PCs" };
    if ready > 0 {
        format!(
            "Found {total} {noun} ({ready} ready to pair) \u{2014} click one to fill its address."
        )
    } else {
        format!("Found {total} {noun} \u{2014} click one to fill its address.")
    }
}

/// User-facing status line after a successful `POST /pair`.
/// Never includes the PIN, scoped token, or relay device token.
fn pair_success_status(host: &str, paired: &api::Paired, save_err: Option<&str>) -> String {
    let name = if paired.pc_name.trim().is_empty() {
        host.trim()
    } else {
        paired.pc_name.trim()
    };
    if let Some(err) = save_err {
        return format!("Paired with {name}, but failed to save settings: {err}");
    }
    let relay_note = if paired.relay_url.is_some() && paired.device_token.is_some() {
        " (with relay)"
    } else {
        ""
    };
    format!("Paired with {name}{relay_note} \u{2014} connecting\u{2026}")
}

#[cfg(test)]
mod tests {
    use super::*;

    fn prem(mode: &str, entitled: bool) -> Premium {
        Premium { mode: mode.into(), entitled, expires: None }
    }

    #[test]
    fn premium_card_hides_only_for_paid_premium() {
        assert!(has_premium(Some(&prem("enforced", true))));
        assert!(!has_premium(Some(&prem("enforced", false))));
        assert!(!has_premium(Some(&prem("stub", true))), "free testing is not a purchase");
        assert!(!has_premium(None));
    }

    #[test]
    fn relay_pill_premium_states() {
        assert_eq!(relay_pill(None, None), ("", false));
        assert_eq!(relay_pill(Some(false), Some(&prem("enforced", true))), ("Relay off", false));
        assert_eq!(relay_pill(Some(true), None), ("Relay on", true));
        assert_eq!(relay_pill(Some(true), Some(&prem("stub", false))), ("Relay on", true));
        assert_eq!(relay_pill(Some(true), Some(&prem("enforced", true))), ("Relay on \u{00b7} Premium", true));
        assert_eq!(relay_pill(Some(true), Some(&prem("enforced", false))), ("Relay needs Premium", false));
    }

    #[test]
    fn premium_toasts_only_on_real_changes() {
        let (on, off) = (prem("enforced", true), prem("enforced", false));
        assert!(premium_change_msg(None, Some(&on)).is_none(), "first sight is not a change");
        assert!(premium_change_msg(Some(&on), Some(&on)).is_none());
        assert!(premium_change_msg(Some(&off), Some(&on)).unwrap().starts_with("Premium unlocked"));
        assert!(premium_change_msg(Some(&on), Some(&off)).unwrap().starts_with("Premium ended"));
        assert!(premium_change_msg(Some(&prem("stub", true)), Some(&off)).is_none(), "end of free testing");
        assert!(premium_change_msg(Some(&prem("stub", false)), Some(&on)).is_some());
        assert!(premium_change_msg(Some(&on), Some(&prem("stub", true))).is_none());
    }
    use std::time::{SystemTime, UNIX_EPOCH};

    fn make_temp_dir(tag: &str) -> std::path::PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!(
            "pulsewin_test_{tag}_{}_{}",
            std::process::id(),
            nanos
        ));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn config_discovery_pulsewin_wins_and_stops() {
        let root = make_temp_dir("pw_wins");
        let exe_dir = root.join("bin");
        std::fs::create_dir_all(&exe_dir).unwrap();
        std::fs::write(
            exe_dir.join("pulsewin.json"),
            r#"{"remote":true,"host":"10.0.0.5","port":9001,"token":"pw-tok","light_theme":true}"#,
        )
        .unwrap();
        std::fs::write(
            exe_dir.join("config.json"),
            r#"{"port":8770,"token":"agent-tok","enableKill":false}"#,
        )
        .unwrap();
        let mut s = discover_settings_from(Some(&exe_dir), None);
        assert!(s.remote);
        assert_eq!(s.host, "10.0.0.5");
        assert_eq!(s.port, 9001);
        assert_eq!(s.token, "pw-tok");
        assert!(s.light_theme);
        // pulsewin.json stops before config.json is read
        assert!(s.enable_kill);
        assert_eq!(s.last_update_check, None);
        let parsed: Settings = serde_json::from_str("{}").unwrap();
        assert_eq!(parsed.last_update_check, None);
        assert!(parsed.auto_update, "old settings files get automatic updates");
        s.auto_update = false;
        assert_eq!(settings_json(&s)["auto_update"], false);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn config_discovery_priority_order_stops_at_first_parseable() {
        let root = make_temp_dir("prio");
        let exe_dir = root.join("app");
        let pulse_agent = exe_dir.join("pulse-agent");
        let sibling_agent = root.join("PulseAgent");
        let local_app = root.join("LocalAppData");
        let local_agent = local_app.join("PulseAgent");
        for d in [&exe_dir, &pulse_agent, &sibling_agent, &local_agent] {
            std::fs::create_dir_all(d).unwrap();
        }
        // Corrupt exe_dir/config.json should be skipped in favor of pulse-agent/config.json
        std::fs::write(exe_dir.join("config.json"), "{corrupt").unwrap();
        std::fs::write(
            pulse_agent.join("config.json"),
            r#"{"port":8801,"token":"pa-tok","enablePower":false}"#,
        )
        .unwrap();
        std::fs::write(
            sibling_agent.join("config.json"),
            r#"{"port":8802,"token":"sib-tok"}"#,
        )
        .unwrap();
        std::fs::write(
            local_agent.join("config.json"),
            r#"{"port":8803,"token":"la-tok"}"#,
        )
        .unwrap();
        let s = discover_settings_from(Some(&exe_dir), local_app.to_str());
        assert_eq!(s.port, 8801);
        assert_eq!(s.token, "pa-tok");
        assert!(!s.enable_power);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn local_mode_agent_token_beats_stale_settings_token() {
        let root = make_temp_dir("local_stale");
        let exe_dir = root.join("bin");
        std::fs::create_dir_all(&exe_dir).unwrap();
        std::fs::write(
            exe_dir.join("coregauge.json"),
            r#"{"remote":false,"port":9001,"token":"stale-tok","light_theme":true}"#,
        )
        .unwrap();
        std::fs::write(
            exe_dir.join("config.json"),
            r#"{"port":8771,"token":"new-tok","enableKill":false,"enablePower":false}"#,
        )
        .unwrap();
        let s = discover_settings_from(Some(&exe_dir), None);
        assert!(!s.remote);
        assert_eq!(s.host, "127.0.0.1");
        assert_eq!(s.port, 8771);
        assert_eq!(s.token, "new-tok");
        assert!(!s.enable_kill && !s.enable_power);
        assert!(s.light_theme);
        let j = settings_json(&s);
        assert!(j.get("token").is_none() && j.get("port").is_none());
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn config_with_bom_and_bad_port_is_still_usable() {
        let root = make_temp_dir("bom");
        std::fs::write(
            root.join("config.json"),
            "\u{feff}{\"port\":74306,\"token\":\"bom-tok\"}",
        )
        .unwrap();
        let s = discover_settings_from(Some(&root), None);
        assert_eq!(s.token, "bom-tok");
        assert_eq!(s.port, 8770, "an out-of-range port must not wrap around");
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn remote_mode_keeps_own_token() {
        let root = make_temp_dir("remote_tok");
        let exe_dir = root.join("bin");
        std::fs::create_dir_all(&exe_dir).unwrap();
        std::fs::write(
            exe_dir.join("coregauge.json"),
            r#"{"remote":true,"host":"10.0.0.7","port":9002,"token":"remote-tok","cpu_temp_asked":true}"#,
        )
        .unwrap();
        std::fs::write(exe_dir.join("config.json"), r#"{"port":8770,"token":"agent-tok"}"#)
            .unwrap();
        let s = discover_settings_from(Some(&exe_dir), None);
        assert_eq!(s.token, "remote-tok");
        assert_eq!(s.port, 9002);
        let j = settings_json(&s);
        assert_eq!(j["token"], "remote-tok");
        assert_eq!(j["port"], 9002);
        assert_eq!(j["cpu_temp_asked"], true, "the pop-up must not come back");
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn tasklist_csv_parser_matches_exact_exe_and_pid() {
        let out = "\"PING.EXE\",\"4321\",\"Console\",\"1\",\"4,200 K\"\r\n";
        assert!(tasklist_csv_has_pid(out, "ping.exe", 4321));
        assert!(!tasklist_csv_has_pid(out, "ping.exe", 432));
        assert!(!tasklist_csv_has_pid(out, "notepad.exe", 4321));
        assert!(!tasklist_csv_has_pid(
            "INFO: No tasks are running which match the specified criteria.\r\n",
            "ping.exe",
            4321
        ));
    }

    #[test]
    fn every_gpu_is_listed_whatever_the_agents_age() {
        let main = r#"{"usage":88.0,"temperature":57.0,"memoryUsedGB":6.0,"memoryTotalGB":24.0,"name":"Main"}"#;
        let old: Snapshot = serde_json::from_str(&format!(r#"{{"gpu":{main}}}"#)).unwrap();
        assert_eq!(old.all_gpus().len(), 1);
        let new: Snapshot = serde_json::from_str(&format!(
            r#"{{"gpu":{main},"gpus":[{main},{{"usage":41.0,"temperature":null,"memoryUsedGB":0.0,"memoryTotalGB":0.0,"name":"Second"}}]}}"#
        ))
        .unwrap();
        let gpus = new.all_gpus();
        assert_eq!(gpus.len(), 2);
        assert_eq!(gpu_line(gpus[0]).readings, "88% · 57°C · 6.0/24.0 GB");
        assert_eq!((gpu_line(gpus[1]).name, gpu_line(gpus[1]).readings), ("Second".into(), "41%".into()));
        let none: Snapshot = serde_json::from_str(r#"{"gpu":null,"gpus":[]}"#).unwrap();
        assert!(none.all_gpus().is_empty());
    }

    #[test]
    fn stale_pid_kill_check_detects_missing_or_reused_pid() {
        let snap = Snapshot {
            pc_name: Some("PC".into()),
            os_version: None,
            uptime: None,
            cpu: None,
            gpu: None,
            gpus: Vec::new(),
            memory: None,
            disk: None,
            network: None,
            processes: vec![api::Process {
                pid: 4242,
                name: Some("notepad.exe".into()),
                cpu_usage: Some(1.0),
                memory_mb: Some(10.0),
                gpu_util_percent: None,
                is_system: Some(false),
            }],
        };
        assert!(verify_kill_target(Some(&snap), 4242, "notepad.exe").is_ok());
        assert!(verify_kill_target(Some(&snap), 4242, "calc.exe").is_err());
        assert!(verify_kill_target(Some(&snap), 9999, "notepad.exe").is_err());
        assert!(verify_kill_target(None, 9999, "notepad.exe").is_ok());
    }

    #[test]
    fn host_pin_countdown_ticks_and_expires_without_silent_rotation() {
        let t0 = Instant::now();
        let mut st = HostPinState::default();
        assert!(!st.is_tracking());
        let idle = st.tick(t0);
        assert_eq!(
            idle,
            PinDisplay {
                code_text: String::new(),
                countdown_text: String::new(),
                active: false,
            }
        );

        st.set_active("0429".into(), 120, t0);
        assert!(st.is_tracking());
        assert_eq!(
            st.tick(t0),
            PinDisplay {
                code_text: "0 4 2 9".into(),
                countdown_text: "120s left".into(),
                active: true,
            }
        );
        // Sub-second remainder rounds up (ceiling seconds, matching host/iOS).
        assert_eq!(
            st.tick(t0 + Duration::from_millis(500)).countdown_text,
            "120s left"
        );
        assert_eq!(
            st.tick(t0 + Duration::from_secs(1)).countdown_text,
            "119s left"
        );
        assert_eq!(
            st.tick(t0 + Duration::from_millis(119_200)).countdown_text,
            "1s left"
        );

        // At exact expiry: clears code, marks Expired, stops tracking, never rotates.
        let exp = st.tick(t0 + Duration::from_secs(120));
        assert_eq!(
            exp,
            PinDisplay {
                code_text: String::new(),
                countdown_text: "Expired".into(),
                active: false,
            }
        );
        assert!(!st.is_tracking());
        assert_eq!(st.tick(t0 + Duration::from_secs(180)), exp);

        // Explicit new code restarts cleanly.
        let t1 = t0 + Duration::from_secs(181);
        st.set_active("7731".into(), 120, t1);
        assert!(st.is_tracking());
        assert_eq!(
            st.tick(t1),
            PinDisplay {
                code_text: "7 7 3 1".into(),
                countdown_text: "120s left".into(),
                active: true,
            }
        );
    }

    #[test]
    fn format_pin_countdown_covers_active_expired_and_idle() {
        assert_eq!(format_pin_countdown(120, false), "120s left");
        assert_eq!(format_pin_countdown(1, false), "1s left");
        assert_eq!(format_pin_countdown(0, true), "Expired");
        assert_eq!(format_pin_countdown(0, false), "");
    }

    #[test]
    fn apply_paired_updates_settings_and_relay_fields_and_roundtrips_json() {
        let mut s = Settings::default();
        let paired_with_relay = api::Paired {
            token: "a".repeat(64),
            client_id: "cid-1".into(),
            pc_name: "Studio PC".into(),
            agent_id: "aid-studio".into(),
            relay_url: Some("https://relay.example.com".into()),
            device_token: Some("b".repeat(64)),
        };
        apply_paired_to_settings(&mut s, " 192.168.1.44 ", 8770, &paired_with_relay);
        assert!(s.remote);
        assert_eq!(s.host, "192.168.1.44");
        assert_eq!(s.port, 8770);
        assert_eq!(s.token, "a".repeat(64));
        assert_eq!(s.relay_url.as_deref(), Some("https://relay.example.com"));
        assert_eq!(s.relay_device_token.as_deref(), Some("b".repeat(64).as_str()));
        assert_eq!(s.relay_agent_id.as_deref(), Some("aid-studio"));

        let j = settings_json(&s);
        assert_eq!(j["host"], "192.168.1.44");
        assert_eq!(j["port"], 8770);
        assert_eq!(j["token"], "a".repeat(64));
        assert_eq!(j["relay_url"], "https://relay.example.com");
        assert_eq!(j["relay_device_token"], "b".repeat(64));
        assert_eq!(j["relay_agent_id"], "aid-studio");

        // Roundtrip through disk discovery preserves relay fields in remote mode.
        let root = make_temp_dir("paired_relay_rt");
        std::fs::write(root.join("coregauge.json"), j.to_string()).unwrap();
        let loaded = discover_settings_from(Some(&root), None);
        assert!(loaded.remote);
        assert_eq!(loaded.host, "192.168.1.44");
        assert_eq!(loaded.port, 8770);
        assert_eq!(loaded.token, "a".repeat(64));
        assert_eq!(loaded.relay_url.as_deref(), Some("https://relay.example.com"));
        assert_eq!(
            loaded.relay_device_token.as_deref(),
            Some("b".repeat(64).as_str())
        );
        assert_eq!(loaded.relay_agent_id.as_deref(), Some("aid-studio"));
        let _ = std::fs::remove_dir_all(&root);

        // Pairing to a LAN-only PC clears any prior relay credentials.
        let paired_lan_only = api::Paired {
            token: "c".repeat(64),
            client_id: "cid-2".into(),
            pc_name: "Mini PC".into(),
            agent_id: "aid-mini".into(),
            relay_url: None,
            device_token: None,
        };
        apply_paired_to_settings(&mut s, "10.0.0.8", 8771, &paired_lan_only);
        assert!(s.remote);
        assert_eq!(s.host, "10.0.0.8");
        assert_eq!(s.port, 8771);
        assert_eq!(s.token, "c".repeat(64));
        assert!(s.relay_url.is_none());
        assert!(s.relay_device_token.is_none());
        assert!(s.relay_agent_id.is_none());
        let j2 = settings_json(&s);
        assert!(j2.get("relay_url").is_none());
        assert!(j2.get("relay_device_token").is_none());
        assert!(j2.get("relay_agent_id").is_none());
    }

    #[test]
    fn pair_status_never_contains_secrets_and_device_rows_format_cleanly() {
        let paired = api::Paired {
            token: "deadbeef".repeat(8),
            client_id: "cid-9".into(),
            pc_name: "Gaming PC".into(),
            agent_id: "aid-g".into(),
            relay_url: Some("https://relay.example.com".into()),
            device_token: Some("cafebabe".repeat(8)),
        };
        let ok_msg = pair_success_status("192.168.1.9", &paired, None);
        assert!(ok_msg.contains("Gaming PC"));
        assert!(ok_msg.contains("(with relay)"));
        assert!(!ok_msg.contains(&paired.token));
        assert!(!ok_msg.contains(paired.device_token.as_deref().unwrap()));

        let err_msg = pair_success_status("192.168.1.9", &paired, Some("disk full"));
        assert!(err_msg.contains("disk full"));
        assert!(!err_msg.contains(&paired.token));
        assert!(!err_msg.contains(paired.device_token.as_deref().unwrap()));

        assert_eq!(
            lan_scan_status_text(0, 0),
            "No CoreGauge PCs found on your LAN."
        );
        assert!(lan_scan_status_text(2, 1).contains("Found 2 PCs (1 ready to pair)"));
        assert!(lan_scan_status_text(1, 0).contains("Found 1 PC "));

        assert_eq!(
            format_device_detail("192.168.1.22", "2026-12-31T19:45:49Z", "2026-12-30T10:00:00Z"),
            "192.168.1.22 \u{00b7} Last seen 2026-12-31 19:45 UTC"
        );
        assert_eq!(
            format_device_detail("192.168.1.22", "", "2026-12-30T10:00:00Z"),
            "192.168.1.22 \u{00b7} Paired 2026-12-30 10:00 UTC"
        );
        let row = paired_device_row(&api::PairedDevice {
            id: "dev-1".into(),
            label: "  ".into(),
            created_at: "2026-12-30T10:00:00Z".into(),
            last_used_at: String::new(),
            ip: "10.0.0.15".into(),
        });
        assert_eq!(row.label.as_str(), "Paired Device");
        assert_eq!(row.detail.as_str(), "10.0.0.15 \u{00b7} Paired 2026-12-30 10:00 UTC");
    }

    #[test]
    fn host_pair_link_carries_active_pin_and_omits_when_inactive() {
        let active = build_host_pair_link(
            "192.168.1.50",
            8770,
            "secret-tok",
            "Gaming PC",
            Some("0482"),
        )
        .unwrap();
        assert!(active.uri.contains("&code=0482&"));
        assert_eq!(active.code_spaced, "0 4 8 2");
        let parsed = pairing::parse_pair_uri(&active.uri).unwrap();
        assert_eq!(parsed.code, "0482");
        assert_eq!(parsed.host, "192.168.1.50");
        assert_eq!(parsed.port, 8770);

        let inactive = build_host_pair_link(
            "192.168.1.50",
            8770,
            "secret-tok",
            "Gaming PC",
            None,
        )
        .unwrap();
        assert!(!inactive.uri.contains("code="));
        assert_eq!(inactive.code_spaced, "");
        let parsed_inactive = pairing::parse_pair_uri(&inactive.uri).unwrap();
        assert_eq!(parsed_inactive.code, "");

        assert!(build_host_pair_link("", 8770, "tok", "PC", Some("0482")).is_none());
        assert!(build_host_pair_link("192.168.1.50", 8770, "", "PC", Some("0482")).is_none());
    }

    #[test]
    fn selected_discovered_pc_matches_expected_agent_id_and_flags_duplicates() {
        let mut sel = SelectedDiscoveredPc::default();
        assert_eq!(sel.expected_agent_id_for("192.168.1.50", 8770), None);

        sel.set("192.168.1.50", 8770, "aid-desktop");
        assert_eq!(
            sel.expected_agent_id_for("192.168.1.50", 8770).as_deref(),
            Some("aid-desktop")
        );
        // Normalized IPv4-mapped IPv6 matches the same endpoint
        assert_eq!(
            sel.expected_agent_id_for("::ffff:192.168.1.50", 8770).as_deref(),
            Some("aid-desktop")
        );
        // Different IP or port does not reuse the selected agentId
        assert_eq!(sel.expected_agent_id_for("192.168.1.51", 8770), None);
        assert_eq!(sel.expected_agent_id_for("192.168.1.50", 8771), None);

        sel.clear();
        assert_eq!(sel.expected_agent_id_for("192.168.1.50", 8770), None);

        let drow = discover::DiscoveredRow {
            pc_name: "Desk".into(),
            host: "192.168.1.50".into(),
            port: 8770,
            host_port: "192.168.1.50:8770".into(),
            agent_id: "aid-dup".into(),
            ready: true,
            expires_in: 90,
            duplicate_agent_id: true,
        };
        let ui_row = discovered_pc_row(&drow);
        assert_eq!(ui_row.agent_id.as_str(), "aid-dup");
        assert!(ui_row.duplicate_agent_id);
        assert!(ui_row.ready);
    }
}