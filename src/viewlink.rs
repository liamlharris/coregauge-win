//! "View in a browser" in Setup: a link and QR code for the agent's view-only
//! page (pulse-agent/PROTOCOL.md "Browser page").

use crate::api::AgentClient;
use crate::{copy_text, lan_ip, pairing, update, AppWindow, Settings};
use slint::ComponentHandle;
use std::sync::{Arc, Mutex};

pub fn hook(ui: &AppWindow, settings: &Arc<Mutex<Settings>>) {
    let ui_w = ui.as_weak();
    let settings = settings.clone();
    ui.on_make_view_link(move |renew| {
        if let Some(ui) = ui_w.upgrade() {
            make(&ui, settings.lock().unwrap().clone(), renew);
        }
    });
    let ui_w = ui.as_weak();
    ui.on_copy_view_link(move || {
        let Some(ui) = ui_w.upgrade() else { return };
        ui.set_view_msg(if copy_text(&ui.get_view_url()) {
            "Link copied. Send it to the device that should show this PC.".into()
        } else {
            "Could not copy the link.".into()
        });
    });
    let ui_w = ui.as_weak();
    ui.on_open_view_link(move || {
        if let Some(ui) = ui_w.upgrade() {
            update::open_url(&ui.get_view_url());
        }
    });
}

/// Setup opened: the link may belong to a PC that is no longer the monitored one.
pub fn reset(ui: &AppWindow) {
    ui.set_view_url("".into());
    ui.set_view_qr(slint::Image::default());
    ui.set_view_msg("".into());
}

/// Browsers never send what follows the #, so the key is in no request line.
fn url(host: &str, port: u16, key: &str) -> String {
    format!("http://{host}:{port}/#k={key}")
}

fn make(ui: &AppWindow, s: Settings, renew: bool) {
    // This app reaches its own PC at 127.0.0.1; other devices can't.
    let link_host = if s.remote { s.host.clone() } else { lan_ip() };
    if link_host.is_empty() {
        ui.set_view_msg("No link: connect this PC to a network first.".into());
        return;
    }
    ui.set_view_busy(true);
    ui.set_view_msg("".into());
    let ui_w = ui.as_weak();
    std::thread::spawn(move || {
        let key = AgentClient::new(&s.host, s.port, s.token).view_key(renew);
        let _ = ui_w.upgrade_in_event_loop(move |ui| {
            ui.set_view_busy(false);
            match key {
                Ok(key) => {
                    let url = url(&link_host, s.port, &key);
                    ui.set_view_qr(pairing::qr_image(&url, 4).unwrap_or_default());
                    ui.set_view_url(url.into());
                    if renew {
                        ui.set_view_msg("New link made. The old one no longer works.".into());
                    }
                }
                Err(e) => ui.set_view_msg(format!("No link: {e}.").into()),
            }
        });
    });
}

#[cfg(test)]
mod tests {
    #[test]
    fn key_stays_behind_the_hash() {
        assert_eq!(super::url("192.168.1.10", 8770, "a-_9"), "http://192.168.1.10:8770/#k=a-_9");
    }
}
