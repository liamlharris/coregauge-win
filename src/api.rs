//! Tiny HTTP client for the Pulse agent protocol (see pulse-agent/PROTOCOL.md).
//! ureq 3.x, synchronous — always called from the poller thread, never the UI thread.

use serde::Deserialize;
use std::net::{Ipv4Addr, Ipv6Addr};
use std::time::Duration;

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Snapshot {
    pub pc_name: Option<String>,
    pub os_version: Option<String>,
    pub uptime: Option<f64>,
    pub cpu: Option<Cpu>,
    /// The main GPU.
    pub gpu: Option<Gpu>,
    /// Every GPU, the main one first. Empty from older agents.
    #[serde(default)]
    pub gpus: Vec<Gpu>,
    pub memory: Option<Memory>,
    pub disk: Option<Disk>,
    pub network: Option<Network>,
    #[serde(default)]
    pub processes: Vec<Process>,
}

impl Snapshot {
    /// Every GPU, the main one first, whatever the agent's age.
    pub fn all_gpus(&self) -> Vec<&Gpu> {
        if self.gpus.is_empty() {
            self.gpu.iter().collect()
        } else {
            self.gpus.iter().collect()
        }
    }
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Cpu {
    pub usage: Option<f64>,
    pub temperature: Option<f64>,
    pub clock_speed: Option<f64>,
    pub cores: Option<u32>,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Gpu {
    pub usage: Option<f64>,
    pub temperature: Option<f64>,
    #[serde(rename = "memoryUsedGB")]
    pub memory_used_gb: Option<f64>,
    /// 0 = not reported (integrated GPUs share the PC's memory).
    #[serde(rename = "memoryTotalGB")]
    pub memory_total_gb: Option<f64>,
    #[serde(rename = "powerW")]
    pub power_w: Option<f64>,
    pub name: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Memory {
    #[serde(rename = "usedGB")]
    pub used_gb: Option<f64>,
    #[serde(rename = "totalGB")]
    pub total_gb: Option<f64>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Disk {
    #[serde(rename = "readMBs")]
    pub read_mbs: Option<f64>,
    #[serde(rename = "writeMBs")]
    pub write_mbs: Option<f64>,
    #[serde(rename = "usedGB")]
    pub used_gb: Option<f64>,
    #[serde(rename = "totalGB")]
    pub total_gb: Option<f64>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Network {
    #[serde(rename = "downloadKBs")]
    pub download_kbs: Option<f64>,
    #[serde(rename = "uploadKBs")]
    pub upload_kbs: Option<f64>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Process {
    pub pid: i64,
    pub name: Option<String>,
    pub cpu_usage: Option<f64>,
    #[serde(rename = "memoryMB")]
    pub memory_mb: Option<f64>,
    pub gpu_util_percent: Option<f64>,
    pub is_system: Option<bool>,
}

/// GET /health body. `relay` is absent on agents without a relay client.
#[derive(Debug, Clone, Deserialize)]
pub struct Health {
    pub relay: Option<Relay>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct Relay {
    pub connected: bool,
    /// Last Premium state the relay pushed to the agent (absent until one arrives).
    #[serde(default)]
    pub premium: Option<Premium>,
}

/// Display only: the relay enforces Premium, the agent and app never gate.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
pub struct Premium {
    /// "stub" (free during testing) or "enforced".
    pub mode: String,
    pub entitled: bool,
    #[serde(default)]
    pub expires: Option<String>,
}

/// GET /pair/discover (or legacy /health fallback) response.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Discover {
    pub pc_name: String,
    pub agent_id: String,
    pub pairing: bool,
    pub expires_in: u32,
}

/// POST /pair success response (scoped per-client token + optional relay info).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Paired {
    pub token: String,
    #[cfg_attr(not(test), allow(dead_code))]
    pub client_id: String,
    pub pc_name: String,
    pub agent_id: String,
    pub relay_url: Option<String>,
    pub device_token: Option<String>,
}

/// POST /pair/start response (loopback host PIN).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PairStart {
    pub code: String,
    pub expires_in: u32,
}

/// Public paired-device entry from GET /pair/devices (never contains hashes or tokens).
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PairedDevice {
    pub id: String,
    #[serde(default)]
    pub label: String,
    #[serde(default)]
    pub created_at: String,
    #[serde(default)]
    pub last_used_at: String,
    #[serde(default)]
    pub ip: String,
}

pub struct AgentClient {
    agent: ureq::Agent,
    host: String,
    base: String,
    token: String,
}

impl AgentClient {
    pub fn new(host: &str, port: u16, token: String) -> Self {
        let agent = ureq::Agent::config_builder()
            .timeout_connect(Some(Duration::from_secs(3)))
            .timeout_global(Some(Duration::from_secs(6)))
            .build()
            .into();
        let formatted = format_http_host(host).unwrap_or_else(|_| host.trim().to_string());
        Self {
            agent,
            host: host.trim().to_string(),
            base: format!("http://{formatted}:{port}"),
            token,
        }
    }

    /// Liveness probe (no auth required). Returns the raw health JSON.
    pub fn health(&self) -> Result<String, String> {
        let mut resp = self
            .agent
            .get(&format!("{}/health", self.base))
            .call()
            .map_err(|e| e.to_string())?;
        resp.body_mut()
            .read_to_string()
            .map_err(|e| e.to_string())
    }

    /// Relay state from /health: None = agent has no relay (pill hidden).
    pub fn relay(&self) -> Option<Relay> {
        let h: Health = serde_json::from_str(&self.health().ok()?).ok()?;
        h.relay
    }

    pub fn snapshot(&self) -> Result<Snapshot, String> {
        let mut resp = self
            .agent
            .get(&format!("{}/snapshot", self.base))
            .header("X-Pulse-Token", &self.token)
            .call()
            .map_err(|e| friendly(&e))?;
        let text = resp
            .body_mut()
            .read_to_string()
            .map_err(|e| e.to_string())?;
        serde_json::from_str(&text).map_err(|e| format!("bad agent JSON: {e}"))
    }

    pub fn kill(&self, pid: i64) -> Result<String, String> {
        let body = serde_json::json!({ "pid": pid }).to_string();
        let mut resp = self
            .agent
            .post(&format!("{}/processes/kill", self.base))
            .header("X-Pulse-Token", &self.token)
            .header("Content-Type", "application/json")
            .send(body)
            .map_err(|e| match e {
                ureq::Error::StatusCode(404) => "process already exited".to_string(),
                e => friendly(&e),
            })?;
        resp.body_mut()
            .read_to_string()
            .map_err(|e| e.to_string())
    }

    /// POST /power — action: "shutdown" | "restart" | "cancel".
    /// Both ok:true and ok:false (e.g. cancel with nothing pending, rc 1116)
    /// come back as HTTP 200; the caller parses the body.
    pub fn power(&self, action: &str) -> Result<String, String> {
        let body = serde_json::json!({ "action": action }).to_string();
        let mut resp = self
            .agent
            .post(&format!("{}/power", self.base))
            .header("X-Pulse-Token", &self.token)
            .header("Content-Type", "application/json")
            .send(body)
            .map_err(|e| friendly(&e))?;
        resp.body_mut()
            .read_to_string()
            .map_err(|e| e.to_string())
    }

    /// POST /view-link: the key for the view-only browser page. `renew` makes a
    /// new one, which ends every link handed out before.
    pub fn view_key(&self, renew: bool) -> Result<String, String> {
        let body = serde_json::json!({ "renew": renew }).to_string();
        let mut resp = self
            .agent
            .post(&format!("{}/view-link", self.base))
            .header("X-Pulse-Token", &self.token)
            .header("Content-Type", "application/json")
            .send(body)
            .map_err(|e| match e {
                ureq::Error::StatusCode(404) => "update CoreGauge on that PC first".to_string(),
                ureq::Error::StatusCode(409) => "the browser page is turned off on that PC".to_string(),
                ureq::Error::StatusCode(503) => "that PC could not save the link".to_string(),
                e => friendly(&e),
            })?;
        let text = resp.body_mut().read_to_string().map_err(|e| e.to_string())?;
        view_key_from(&text).ok_or_else(|| "unexpected answer from the agent".to_string())
    }

    /// POST /pair/start (loopback + master token): mint a 120 s one-shot 4-digit PIN.
    pub fn pair_start(&self) -> Result<PairStart, String> {
        if !is_loopback_host(&self.host) {
            return Err("pairing codes can only be started on this PC".into());
        }
        let mut resp = self
            .agent
            .post(&format!("{}/pair/start", self.base))
            .header("X-Pulse-Token", &self.token)
            .header("Content-Type", "application/json")
            .send("{}")
            .map_err(|e| match e {
                ureq::Error::StatusCode(404) => "update CoreGauge on this PC first".to_string(),
                e => friendly(&e),
            })?;
        let text = resp
            .body_mut()
            .read_to_string()
            .map_err(|e| e.to_string())?;
        parse_pair_start(&text)
    }

    /// GET /pair/devices (loopback + master token): list paired LAN clients.
    pub fn devices(&self) -> Result<Vec<PairedDevice>, String> {
        if !is_loopback_host(&self.host) {
            return Err("paired devices can only be listed on this PC".into());
        }
        let mut resp = self
            .agent
            .get(&format!("{}/pair/devices", self.base))
            .header("X-Pulse-Token", &self.token)
            .call()
            .map_err(|e| match e {
                ureq::Error::StatusCode(404) => "update CoreGauge on this PC first".to_string(),
                e => friendly(&e),
            })?;
        let text = resp
            .body_mut()
            .read_to_string()
            .map_err(|e| e.to_string())?;
        parse_paired_devices(&text)
    }

    /// POST /pair/revoke (loopback + master token): immediately revoke a paired device.
    pub fn revoke(&self, id: &str) -> Result<(), String> {
        if !is_loopback_host(&self.host) {
            return Err("paired devices can only be revoked on this PC".into());
        }
        let id = id.trim();
        if id.is_empty() {
            return Err("invalid device id".into());
        }
        let body = serde_json::json!({ "id": id }).to_string();
        let mut resp = self
            .agent
            .post(&format!("{}/pair/revoke", self.base))
            .header("X-Pulse-Token", &self.token)
            .header("Content-Type", "application/json")
            .send(body)
            .map_err(|e| match e {
                ureq::Error::StatusCode(404) => "device already removed".to_string(),
                e => friendly(&e),
            })?;
        let text = resp
            .body_mut()
            .read_to_string()
            .map_err(|e| e.to_string())?;
        let v: serde_json::Value =
            serde_json::from_str(&text).map_err(|e| format!("bad agent JSON: {e}"))?;
        if v.get("ok").and_then(|b| b.as_bool()) == Some(true) {
            Ok(())
        } else {
            let msg = v
                .get("error")
                .and_then(|s| s.as_str())
                .unwrap_or("could not revoke device");
            Err(msg.to_string())
        }
    }
}

fn raw_lan_agent(timeout: Duration) -> ureq::Agent {
    ureq::Agent::config_builder()
        .timeout_connect(Some(timeout.min(Duration::from_secs(3))))
        .timeout_global(Some(timeout))
        .http_status_as_error(false)
        .max_redirects(0)
        .build()
        .into()
}

/// Unauthenticated LAN discovery probe: `GET /pair/discover`, falling back to
/// `GET /health` with `pairing = false` on 401/404 (pre-PIN agents).
#[cfg_attr(not(test), allow(dead_code))]
pub fn discover(host: &str, port: u16) -> Result<Discover, String> {
    discover_with_timeout(host, port, Duration::from_secs(3))
}

/// Same as [`discover`] with an explicit per-probe timeout (used by the LAN /24 sweep).
pub fn discover_with_timeout(host: &str, port: u16, timeout: Duration) -> Result<Discover, String> {
    if port == 0 {
        return Err("port must be between 1 and 65535".into());
    }
    if !is_lan_host(host) {
        return Err("discovery is only allowed on your local network".into());
    }
    let formatted = format_http_host(host)?;
    let base = format!("http://{formatted}:{port}");
    let agent = raw_lan_agent(timeout);

    let mut resp = agent
        .get(&format!("{base}/pair/discover"))
        .call()
        .map_err(|e| friendly(&e))?;
    let status = resp.status().as_u16();
    let text = resp
        .body_mut()
        .read_to_string()
        .map_err(|e| e.to_string())?;
    match status {
        200 => parse_discover(&text),
        401 | 404 => {
            let mut hresp = agent
                .get(&format!("{base}/health"))
                .call()
                .map_err(|e| friendly(&e))?;
            let hstatus = hresp.status().as_u16();
            let htext = hresp
                .body_mut()
                .read_to_string()
                .map_err(|e| e.to_string())?;
            if hstatus == 200 {
                parse_health_as_discover(&htext)
            } else {
                Err(friendly(&ureq::Error::StatusCode(hstatus)))
            }
        }
        403 => {
            if let Some(msg) = error_from_json(&text) {
                Err(msg)
            } else {
                Err(friendly(&ureq::Error::StatusCode(403)))
            }
        }
        other => Err(friendly(&ureq::Error::StatusCode(other))),
    }
}

/// Unauthenticated LAN `POST /pair`: exchange a 4-digit PIN for a scoped client token.
pub fn pair(host: &str, port: u16, code: &str, label: &str) -> Result<Paired, String> {
    if port == 0 {
        return Err("port must be between 1 and 65535".into());
    }
    if !is_lan_host(host) {
        return Err("pairing is only allowed on your local network".into());
    }
    let formatted = format_http_host(host)?;
    let normalized = normalize_pair_code(code)
        .ok_or_else(|| "enter a 4-digit pairing code".to_string())?;

    let trimmed_label = label.trim();
    let body = if trimmed_label.is_empty() {
        serde_json::json!({ "code": normalized }).to_string()
    } else {
        serde_json::json!({ "code": normalized, "label": trimmed_label }).to_string()
    };

    // 8 s global budget covers the agent's best-effort ~3 s inline relay mint.
    let agent = raw_lan_agent(Duration::from_secs(8));
    let mut resp = agent
        .post(&format!("http://{formatted}:{port}/pair"))
        .header("Content-Type", "application/json")
        .send(body)
        .map_err(|e| friendly(&e))?;
    let status = resp.status().as_u16();
    let text = resp
        .body_mut()
        .read_to_string()
        .map_err(|e| e.to_string())?;
    if status == 200 {
        parse_paired(&text)
    } else {
        Err(format_pair_error(status, &text))
    }
}

/// Strip whitespace and `-`, then require exact `^[0-9]{4}$` (ASCII digits only).
pub fn normalize_pair_code(raw: &str) -> Option<String> {
    let cleaned: String = raw
        .chars()
        .filter(|c| !c.is_whitespace() && *c != '-')
        .collect();
    if cleaned.len() == 4 && cleaned.bytes().all(|b| b.is_ascii_digit()) {
        Some(cleaned)
    } else {
        None
    }
}

/// True iff `raw` is a LAN-local host or IP allowed for PIN discovery/pairing:
/// RFC 1918, loopback (`127/8`, `::1`, `localhost`), `.local` mDNS hostname,
/// CGNAT `100.64.0.0/10`, IPv4 link-local `169.254/16`, IPv6 link-local `fe80::/10`,
/// IPv6 ULA `fc00::/7`, or IPv4-mapped IPv6 targeting any of the IPv4 ranges above.
pub fn is_lan_host(raw: &str) -> bool {
    let s = raw.trim();
    if s.is_empty()
        || s.chars()
            .any(|c| c.is_whitespace() || matches!(c, '/' | '?' | '#' | '@'))
    {
        return false;
    }
    if s.starts_with('[') || s.ends_with(']') {
        let Some(inner) = s.strip_prefix('[').and_then(|t| t.strip_suffix(']')) else {
            return false;
        };
        return parse_ipv6_with_zone(inner).is_some_and(is_lan_ipv6);
    }
    if let Ok(v4) = s.parse::<Ipv4Addr>() {
        return is_lan_ipv4(v4);
    }
    if let Some(v6) = parse_ipv6_with_zone(s) {
        return is_lan_ipv6(v6);
    }
    if s.contains(':') {
        return false;
    }
    let lower = s.to_ascii_lowercase();
    let host = lower.strip_suffix('.').unwrap_or(&lower);
    if host == "localhost" {
        return true;
    }
    if let Some(prefix) = host.strip_suffix(".local") {
        return is_valid_hostname(prefix);
    }
    false
}

/// True iff `raw` refers to this machine over loopback (`127/8`, `::1`,
/// `::ffff:127/8`, or `localhost`).
pub fn is_loopback_host(raw: &str) -> bool {
    let s = raw.trim();
    if s.is_empty() {
        return false;
    }
    let inner = s
        .strip_prefix('[')
        .and_then(|t| t.strip_suffix(']'))
        .unwrap_or(s);
    if let Ok(v4) = inner.parse::<Ipv4Addr>() {
        return v4.is_loopback();
    }
    if let Ok(v6) = inner.parse::<Ipv6Addr>() {
        return v6.is_loopback() || v6.to_ipv4_mapped().is_some_and(|v4| v4.is_loopback());
    }
    let lower = inner.to_ascii_lowercase();
    lower.strip_suffix('.').unwrap_or(&lower) == "localhost"
}

/// Normalize a host string for use in `http://{host}:{port}` URIs (brackets IPv6,
/// strips `%zone` suffixes, rejects URLs/paths/embedded ports).
pub fn format_http_host(raw: &str) -> Result<String, String> {
    let s = raw.trim();
    if s.is_empty()
        || s.chars()
            .any(|c| c.is_whitespace() || matches!(c, '/' | '?' | '#' | '@'))
    {
        return Err("invalid host address".into());
    }
    if s.starts_with('[') || s.ends_with(']') {
        let inner = s
            .strip_prefix('[')
            .and_then(|t| t.strip_suffix(']'))
            .ok_or_else(|| "invalid IPv6 host address".to_string())?;
        let v6 = parse_ipv6_with_zone(inner)
            .ok_or_else(|| "invalid IPv6 host address".to_string())?;
        return Ok(format!("[{v6}]"));
    }
    if let Ok(v4) = s.parse::<Ipv4Addr>() {
        return Ok(v4.to_string());
    }
    if let Some(v6) = parse_ipv6_with_zone(s) {
        return Ok(format!("[{v6}]"));
    }
    if s.contains(':') {
        return Err("enter host and port separately".into());
    }
    Ok(s.strip_suffix('.').unwrap_or(s).to_string())
}

fn is_lan_ipv4(ip: Ipv4Addr) -> bool {
    let o = ip.octets();
    let is_cgnat = o[0] == 100 && (o[1] & 0b1100_0000) == 64;
    ip.is_private() || ip.is_loopback() || ip.is_link_local() || is_cgnat
}

fn is_lan_ipv6(ip: Ipv6Addr) -> bool {
    if ip.is_loopback() {
        return true;
    }
    if let Some(v4) = ip.to_ipv4_mapped() {
        return is_lan_ipv4(v4);
    }
    let s0 = ip.segments()[0];
    let is_link_local = (s0 & 0xffc0) == 0xfe80;
    let is_ula = (s0 & 0xfe00) == 0xfc00;
    is_link_local || is_ula
}

fn parse_ipv6_with_zone(s: &str) -> Option<Ipv6Addr> {
    if let Some((addr, zone)) = s.split_once('%') {
        if zone.is_empty()
            || !zone
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.'))
        {
            return None;
        }
        addr.parse::<Ipv6Addr>().ok()
    } else {
        s.parse::<Ipv6Addr>().ok()
    }
}

fn is_valid_hostname(name: &str) -> bool {
    if name.is_empty() || name.len() > 253 {
        return false;
    }
    name.split('.').all(|label| {
        !label.is_empty()
            && label.len() <= 63
            && label
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'-')
            && !label.starts_with('-')
            && !label.ends_with('-')
    })
}

fn error_from_json(json: &str) -> Option<String> {
    let v: serde_json::Value = serde_json::from_str(json).ok()?;
    let err = v.get("error")?.as_str()?.trim();
    (!err.is_empty()).then(|| err.to_string())
}

/// Parse a `GET /pair/discover` 200 JSON payload.
pub fn parse_discover(json: &str) -> Result<Discover, String> {
    let v: serde_json::Value =
        serde_json::from_str(json).map_err(|e| format!("bad agent JSON: {e}"))?;
    if v.get("ok").and_then(|b| b.as_bool()) != Some(true) {
        return Err(error_from_json(json).unwrap_or_else(|| "unexpected discover response".into()));
    }
    let pc_name = v
        .get("pcName")
        .and_then(|s| s.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| "missing pcName in discover response".to_string())?
        .to_string();
    let agent_id = v
        .get("agentId")
        .and_then(|s| s.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    let pairing = v.get("pairing").and_then(|b| b.as_bool()).unwrap_or(false);
    let expires_in = if pairing {
        v.get("expiresIn")
            .and_then(|n| n.as_u64())
            .map(|n| n.min(u32::MAX as u64) as u32)
            .unwrap_or(0)
    } else {
        0
    };
    Ok(Discover {
        pc_name,
        agent_id,
        pairing,
        expires_in,
    })
}

/// Parse a legacy `GET /health` 200 payload into a `Discover` with `pairing = false`.
pub fn parse_health_as_discover(json: &str) -> Result<Discover, String> {
    let v: serde_json::Value =
        serde_json::from_str(json).map_err(|e| format!("bad agent JSON: {e}"))?;
    if v.get("ok").and_then(|b| b.as_bool()) != Some(true) {
        return Err("agent health check failed".into());
    }
    let pc_name = v
        .get("pcName")
        .and_then(|s| s.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| "missing pcName in health response".to_string())?
        .to_string();
    let agent_id = v
        .get("agentId")
        .and_then(|s| s.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    Ok(Discover {
        pc_name,
        agent_id,
        pairing: false,
        expires_in: 0,
    })
}

/// Parse a `POST /pair` 200 JSON payload. Strips non-HTTPS inline relay URLs
/// while preserving the LAN pairing result.
pub fn parse_paired(json: &str) -> Result<Paired, String> {
    let v: serde_json::Value =
        serde_json::from_str(json).map_err(|e| format!("bad agent JSON: {e}"))?;
    if v.get("ok").and_then(|b| b.as_bool()) != Some(true) {
        return Err(error_from_json(json).unwrap_or_else(|| "pairing failed".into()));
    }
    let token = v
        .get("token")
        .and_then(|s| s.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty() && !s.chars().any(|c| c.is_control() || c.is_whitespace()))
        .ok_or_else(|| "missing token in pair response".to_string())?
        .to_string();
    let client_id = v
        .get("clientId")
        .and_then(|s| s.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| "missing clientId in pair response".to_string())?
        .to_string();
    let pc_name = v
        .get("pcName")
        .and_then(|s| s.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    let agent_id = v
        .get("agentId")
        .and_then(|s| s.as_str())
        .unwrap_or("")
        .trim()
        .to_string();

    let raw_relay_url = v
        .get("relayUrl")
        .and_then(|s| s.as_str())
        .map(str::trim)
        .filter(|s| s.starts_with("https://") && s.len() > "https://".len());
    let raw_device_token = v
        .get("deviceToken")
        .and_then(|s| s.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty() && !s.chars().any(|c| c.is_control() || c.is_whitespace()));
    let (relay_url, device_token) = match (raw_relay_url, raw_device_token) {
        (Some(u), Some(t)) => (Some(u.to_string()), Some(t.to_string())),
        _ => (None, None),
    };

    Ok(Paired {
        token,
        client_id,
        pc_name,
        agent_id,
        relay_url,
        device_token,
    })
}

/// Parse a `POST /pair/start` 200 JSON payload.
pub fn parse_pair_start(json: &str) -> Result<PairStart, String> {
    let v: serde_json::Value =
        serde_json::from_str(json).map_err(|e| format!("bad agent JSON: {e}"))?;
    if v.get("ok").and_then(|b| b.as_bool()) != Some(true) {
        return Err(error_from_json(json).unwrap_or_else(|| "could not start pairing".into()));
    }
    let code = v
        .get("code")
        .and_then(|s| s.as_str())
        .filter(|s| s.len() == 4 && s.bytes().all(|b| b.is_ascii_digit()))
        .ok_or_else(|| "unexpected pairing code from agent".to_string())?
        .to_string();
    let expires_in = v
        .get("expiresIn")
        .and_then(|n| n.as_u64())
        .filter(|&n| n > 0)
        .map(|n| n.min(u32::MAX as u64) as u32)
        .ok_or_else(|| "unexpected pairing expiry from agent".to_string())?;
    Ok(PairStart { code, expires_in })
}

/// Parse a `GET /pair/devices` 200 JSON payload.
pub fn parse_paired_devices(json: &str) -> Result<Vec<PairedDevice>, String> {
    #[derive(Deserialize)]
    struct DevicesResp {
        ok: bool,
        #[serde(default)]
        devices: Vec<PairedDevice>,
    }
    let parsed: DevicesResp =
        serde_json::from_str(json).map_err(|e| format!("bad agent JSON: {e}"))?;
    if !parsed.ok {
        return Err(error_from_json(json).unwrap_or_else(|| "could not list paired devices".into()));
    }
    Ok(parsed.devices)
}

/// Map a non-200 `POST /pair` HTTP status and JSON body to a friendly error message.
pub fn format_pair_error(status: u16, body: &str) -> String {
    let v = serde_json::from_str::<serde_json::Value>(body).ok();
    let server_err = v
        .as_ref()
        .and_then(|j| j.get("error"))
        .and_then(|s| s.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty());

    match status {
        400 => server_err
            .unwrap_or("invalid pairing code format")
            .to_string(),
        401 => {
            if let Some(rem) = v
                .as_ref()
                .and_then(|j| j.get("remainingAttempts"))
                .and_then(|n| n.as_u64())
            {
                if rem == 1 {
                    "wrong pairing code (1 try left)".into()
                } else {
                    format!("wrong pairing code ({rem} tries left)")
                }
            } else {
                "update CoreGauge on that PC first (PIN pairing not supported)".into()
            }
        }
        403 => match server_err {
            Some(msg) if msg.contains("LAN-only") => "pairing is LAN-only".into(),
            Some(msg) if msg.contains("not active") => {
                "pairing is not active on that PC — show a code there first".into()
            }
            Some(msg) => msg.to_string(),
            None => friendly(&ureq::Error::StatusCode(403)),
        },
        404 => "update CoreGauge on that PC first (PIN pairing not supported)".into(),
        429 => {
            if let Some(secs) = v
                .as_ref()
                .and_then(|j| j.get("retryAfter"))
                .and_then(|n| n.as_u64())
                .filter(|&n| n > 0)
            {
                format!("too many wrong attempts — wait {secs}s")
            } else {
                "too many wrong attempts — wait a minute".into()
            }
        }
        other => server_err
            .map(str::to_string)
            .unwrap_or_else(|| friendly(&ureq::Error::StatusCode(other))),
    }
}

/// The key ends up in a link that gets opened, so it must look like one.
fn view_key_from(json: &str) -> Option<String> {
    let v: serde_json::Value = serde_json::from_str(json).ok()?;
    let key = v.get("key")?.as_str()?;
    let ok = (16..=64).contains(&key.len())
        && key.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_');
    ok.then(|| key.to_string())
}

fn friendly(e: &ureq::Error) -> String {
    // By status code, not by text: an address such as 10.0.0.5:4010 in the
    // error message must not read as a 401.
    match e {
        ureq::Error::StatusCode(401) => return "agent rejected the token (401)".into(),
        ureq::Error::StatusCode(403) => return "action denied by agent policy (403)".into(),
        _ => {}
    }
    let s = e.to_string();
    if s.contains("timeout") || s.contains("Timeout") {
        return "agent timed out".into();
    }
    s
}
#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};
    use std::net::TcpListener;
    use std::thread;

    #[test]
    fn friendly_goes_by_status_code() {
        assert!(friendly(&ureq::Error::StatusCode(401)).contains("token"));
        assert!(friendly(&ureq::Error::StatusCode(403)).contains("policy"));
        let e = ureq::Error::BadUri("10.0.0.5:4010".into());
        assert!(!friendly(&e).contains("rejected"));
    }

    #[test]
    fn view_key_must_look_like_one() {
        let ok = r#"{"key": "KPWHCJ37aoK0CAmfnRz_Qw"}"#;
        assert_eq!(view_key_from(ok).as_deref(), Some("KPWHCJ37aoK0CAmfnRz_Qw"));
        for bad in [
            r#"{"key": "short"}"#,
            r#"{"key": "KPWHCJ37aoK0 & calc.exe"}"#,
            r#"{"key": 1}"#,
            "{}",
            "x",
        ] {
            assert_eq!(view_key_from(bad), None, "{bad}");
        }
    }

    #[test]
    fn health_relay_optional() {
        let h: Health = serde_json::from_str(r#"{"ok":true,"version":1,"pcName":"x"}"#).unwrap();
        assert!(h.relay.is_none());
        let h: Health = serde_json::from_str(
            r#"{"ok":true,"version":1,"pcName":"x","relay":{"connected":true}}"#,
        )
        .unwrap();
        assert_eq!(h.relay.as_ref().map(|r| r.connected), Some(true));
        assert!(h.relay.unwrap().premium.is_none());
        let h: Health = serde_json::from_str(
            r#"{"ok":true,"relay":{"connected":true,"premium":{"mode":"enforced","entitled":false,"expires":null}}}"#,
        )
        .unwrap();
        let p = h.relay.unwrap().premium.unwrap();
        assert_eq!((p.mode.as_str(), p.entitled, p.expires), ("enforced", false, None));
    }

    #[test]
    fn normalize_pair_code_strips_whitespace_and_hyphens() {
        assert_eq!(normalize_pair_code("0482").as_deref(), Some("0482"));
        assert_eq!(normalize_pair_code(" 04-82 ").as_deref(), Some("0482"));
        assert_eq!(normalize_pair_code("0 4 8 2").as_deref(), Some("0482"));
        assert_eq!(normalize_pair_code("\t00--00\n").as_deref(), Some("0000"));
        for bad in [
            "",
            "   ",
            "----",
            "123",
            "12345",
            "12ab",
            "12_34",
            "٠١٢٣", // Arabic-Indic digits are not ASCII [0-9]
        ] {
            assert_eq!(normalize_pair_code(bad), None, "{bad:?}");
        }
    }

    #[test]
    fn lan_host_validation_matches_spec() {
        let allowed = [
            "192.168.1.20",
            "10.0.0.5",
            "172.16.0.1",
            "172.31.255.254",
            "127.0.0.1",
            "127.42.0.1",
            "localhost",
            "LOCALHOST.",
            "StudioMac.local",
            "macbook.LOCAL.",
            "my-pc-01.local",
            "100.64.0.1",
            "100.100.101.102",
            "100.127.255.254",
            "169.254.10.5",
            "::1",
            "[::1]",
            "fe80::1",
            "[fe80::1%en0]",
            "fe80::1%12",
            "fd12:3456:789a::1",
            "fc00::42",
            "::ffff:192.168.1.20",
            "::ffff:100.64.1.2",
        ];
        for host in allowed {
            assert!(is_lan_host(host), "expected LAN host to be allowed: {host}");
        }

        let rejected = [
            "",
            "   ",
            ".local",
            "..local",
            "-bad.local",
            "bad-.local",
            "relay.coregauge.app",
            "example.com",
            "fc00.evil.com",
            "http://192.168.1.20",
            "192.168.1.20:8770",
            "192.168.1.20/pair",
            "8.8.8.8",
            "1.1.1.1",
            "0.0.0.0",
            "172.15.255.255",
            "172.32.0.1",
            "100.63.255.255",
            "100.128.0.1",
            "192.169.1.1",
            "203.0.113.9",
            "224.0.0.1",
            "255.255.255.255",
            "::",
            "2001:4860:4860::8888",
            "ff02::1",
            "::ffff:8.8.8.8",
            "[192.168.1.20]",
            "[::1",
            "::1]",
        ];
        for host in rejected {
            assert!(!is_lan_host(host), "expected host to be rejected: {host}");
        }
    }

    #[test]
    fn format_http_host_and_loopback_checks() {
        assert_eq!(format_http_host(" 192.168.1.20 ").unwrap(), "192.168.1.20");
        assert_eq!(format_http_host("::1").unwrap(), "[::1]");
        assert_eq!(format_http_host("[fe80::1%en0]").unwrap(), "[fe80::1]");
        assert_eq!(format_http_host("desk.local.").unwrap(), "desk.local");
        assert!(format_http_host("http://127.0.0.1").is_err());
        assert!(format_http_host("127.0.0.1:8770").is_err());

        assert!(is_loopback_host("127.0.0.1"));
        assert!(is_loopback_host("::1"));
        assert!(is_loopback_host("[::1]"));
        assert!(is_loopback_host("::ffff:127.0.0.1"));
        assert!(is_loopback_host("localhost"));
        assert!(!is_loopback_host("192.168.1.20"));
        assert!(!is_loopback_host("desk.local"));
    }

    #[test]
    fn parse_discover_and_health_fallback() {
        let d = parse_discover(
            r#"{"ok":true,"version":1,"pcName":"Desktop","agentId":"aid-1","pairing":true,"expiresIn":114}"#,
        )
        .unwrap();
        assert_eq!(
            d,
            Discover {
                pc_name: "Desktop".into(),
                agent_id: "aid-1".into(),
                pairing: true,
                expires_in: 114,
            }
        );

        let idle = parse_discover(
            r#"{"ok":true,"version":1,"pcName":"Desktop","agentId":"aid-1","pairing":false,"expiresIn":99}"#,
        )
        .unwrap();
        assert!(!idle.pairing);
        assert_eq!(idle.expires_in, 0);

        assert!(parse_discover(r#"{"ok":false,"error":"pairing is LAN-only"}"#).is_err());
        assert!(parse_discover(r#"{"ok":true,"version":1}"#).is_err());

        let legacy = parse_health_as_discover(
            r#"{"ok":true,"version":1,"pcName":"OldPC","agentId":"old-1"}"#,
        )
        .unwrap();
        assert_eq!(
            legacy,
            Discover {
                pc_name: "OldPC".into(),
                agent_id: "old-1".into(),
                pairing: false,
                expires_in: 0,
            }
        );
        let very_old = parse_health_as_discover(r#"{"ok":true,"version":1,"pcName":"VeryOld"}"#).unwrap();
        assert_eq!(very_old.agent_id, "");
        assert!(!very_old.pairing);
    }

    #[test]
    fn parse_paired_handles_lan_relay_and_insecure_relay() {
        let tok = "a".repeat(64);
        let dt = "b".repeat(64);
        let lan = parse_paired(&format!(
            r#"{{"ok":true,"version":1,"token":"{tok}","clientId":"cid-1","pcName":"Desk","agentId":"aid-1"}}"#
        ))
        .unwrap();
        assert_eq!(lan.token, tok);
        assert_eq!(lan.client_id, "cid-1");
        assert_eq!(lan.pc_name, "Desk");
        assert_eq!(lan.agent_id, "aid-1");
        assert_eq!(lan.relay_url, None);
        assert_eq!(lan.device_token, None);

        let with_relay = parse_paired(&format!(
            r#"{{"ok":true,"version":1,"token":"{tok}","clientId":"cid-2","pcName":"Desk","agentId":"aid-1","relayUrl":"https://relay.coregauge.app","deviceToken":"{dt}"}}"#
        ))
        .unwrap();
        assert_eq!(
            with_relay.relay_url.as_deref(),
            Some("https://relay.coregauge.app")
        );
        assert_eq!(with_relay.device_token.as_deref(), Some(dt.as_str()));

        // Insecure http:// relayUrl is stripped without breaking LAN pairing.
        let insecure = parse_paired(&format!(
            r#"{{"ok":true,"version":1,"token":"{tok}","clientId":"cid-3","pcName":"Desk","agentId":"aid-1","relayUrl":"http://evil.test","deviceToken":"{dt}"}}"#
        ))
        .unwrap();
        assert_eq!(insecure.token, tok);
        assert_eq!(insecure.relay_url, None);
        assert_eq!(insecure.device_token, None);

        assert!(parse_paired(r#"{"ok":false,"error":"pairing not active"}"#).is_err());
        assert!(parse_paired(r#"{"ok":true,"token":"","clientId":"cid"}"#).is_err());
        assert!(parse_paired(&format!(r#"{{"ok":true,"token":"{tok}"}}"#)).is_err());
    }

    #[test]
    fn parse_pair_start_and_devices() {
        let s = parse_pair_start(r#"{"ok":true,"code":"0482","expiresIn":120}"#).unwrap();
        assert_eq!(s, PairStart { code: "0482".into(), expires_in: 120 });
        assert!(parse_pair_start(r#"{"ok":true,"code":"123","expiresIn":120}"#).is_err());
        assert!(parse_pair_start(r#"{"ok":true,"code":"0482","expiresIn":0}"#).is_err());

        let list = parse_paired_devices(
            r#"{"ok":true,"devices":[{"id":"d1","label":"Phone","createdAt":"2026-12-31T00:00:00Z","lastUsedAt":"2026-12-31T00:01:00Z","ip":"192.168.1.9"}]}"#,
        )
        .unwrap();
        assert_eq!(list.len(), 1);
        assert_eq!(list[0].id, "d1");
        assert_eq!(list[0].label, "Phone");
        assert_eq!(list[0].ip, "192.168.1.9");
        assert!(parse_paired_devices(r#"{"ok":false,"error":"unauthorized"}"#).is_err());
    }

    #[test]
    fn format_pair_error_maps_all_wire_statuses() {
        assert_eq!(
            format_pair_error(400, r#"{"ok":false,"error":"invalid pairing code format"}"#),
            "invalid pairing code format"
        );
        assert_eq!(
            format_pair_error(401, r#"{"ok":false,"error":"invalid pairing code","remainingAttempts":3}"#),
            "wrong pairing code (3 tries left)"
        );
        assert_eq!(
            format_pair_error(401, r#"{"ok":false,"error":"invalid pairing code","remainingAttempts":1}"#),
            "wrong pairing code (1 try left)"
        );
        assert!(format_pair_error(401, r#"{"error":"unauthorized"}"#).contains("update CoreGauge"));
        assert!(format_pair_error(404, r#"{"error":"not found"}"#).contains("update CoreGauge"));
        assert_eq!(
            format_pair_error(403, r#"{"ok":false,"error":"pairing is LAN-only"}"#),
            "pairing is LAN-only"
        );
        assert!(format_pair_error(403, r#"{"ok":false,"error":"pairing not active"}"#).contains("not active"));
        assert_eq!(
            format_pair_error(429, r#"{"ok":false,"error":"too many attempts","retryAfter":45}"#),
            "too many wrong attempts — wait 45s"
        );
    }

    /// Tiny HTTP responder on 127.0.0.1:0 for exercising ureq calls end-to-end.
    /// Reads headers up to `\r\n\r\n` and then reads the full `Content-Length` body
    /// (ureq sends headers and body in separate writes).
    fn spawn_stub<F>(count: usize, handler: F) -> (u16, thread::JoinHandle<()>)
    where
        F: Fn(String, String) -> (u16, String) + Send + 'static,
    {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = thread::spawn(move || {
            for _ in 0..count {
                let (mut stream, _) = listener.accept().unwrap();
                let mut raw = Vec::new();
                let mut tmp = [0u8; 2048];
                let header_end = loop {
                    if let Some(pos) = raw.windows(4).position(|w| w == b"\r\n\r\n") {
                        break pos + 4;
                    }
                    let n = stream.read(&mut tmp).unwrap_or(0);
                    if n == 0 {
                        break raw.len();
                    }
                    raw.extend_from_slice(&tmp[..n]);
                };
                let head = String::from_utf8_lossy(&raw[..header_end]).to_string();
                let content_len: usize = head
                    .lines()
                    .find_map(|l| {
                        let (k, v) = l.split_once(':')?;
                        k.eq_ignore_ascii_case("content-length")
                            .then(|| v.trim().parse::<usize>().ok())
                            .flatten()
                    })
                    .unwrap_or(0);
                while raw.len() < header_end + content_len {
                    let n = stream.read(&mut tmp).unwrap_or(0);
                    if n == 0 {
                        break;
                    }
                    raw.extend_from_slice(&tmp[..n]);
                }
                let first_line = head.lines().next().unwrap_or("").to_string();
                let body = String::from_utf8_lossy(
                    &raw[header_end..(header_end + content_len).min(raw.len())],
                )
                .to_string();
                let (status, resp_body) = handler(first_line, body);
                let reply = format!(
                    "HTTP/1.1 {status} OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{resp_body}",
                    resp_body.len()
                );
                let _ = stream.write_all(reply.as_bytes());
            }
        });
        (port, handle)
    }

    #[test]
    fn discover_and_health_fallback_over_http() {
        // Direct /pair/discover 200
        let (port, h) = spawn_stub(1, |line, _| {
            assert!(line.starts_with("GET /pair/discover "), "{line}");
            (
                200,
                r#"{"ok":true,"version":1,"pcName":"Rig","agentId":"id-1","pairing":true,"expiresIn":90}"#.into(),
            )
        });
        let d = discover("127.0.0.1", port).unwrap();
        h.join().unwrap();
        assert_eq!(d.pc_name, "Rig");
        assert!(d.pairing);
        assert_eq!(d.expires_in, 90);

        // Legacy 401 on /pair/discover falls back to /health
        let (port, h) = spawn_stub(2, |line, _| {
            if line.starts_with("GET /pair/discover ") {
                (401, r#"{"error":"unauthorized"}"#.into())
            } else {
                assert!(line.starts_with("GET /health "), "{line}");
                (200, r#"{"ok":true,"version":1,"pcName":"Legacy","agentId":"id-old"}"#.into())
            }
        });
        let d = discover("127.0.0.1", port).unwrap();
        h.join().unwrap();
        assert_eq!(d.pc_name, "Legacy");
        assert!(!d.pairing);
        assert_eq!(d.expires_in, 0);

        // Legacy 404 on /pair/discover also falls back to /health
        let (port, h) = spawn_stub(2, |line, _| {
            if line.starts_with("GET /pair/discover ") {
                (404, r#"{"error":"not found"}"#.into())
            } else {
                assert!(line.starts_with("GET /health "), "{line}");
                (200, r#"{"ok":true,"version":1,"pcName":"Legacy404","agentId":"id-404"}"#.into())
            }
        });
        let d = discover("127.0.0.1", port).unwrap();
        h.join().unwrap();
        assert_eq!(d.pc_name, "Legacy404");
        assert!(!d.pairing);
        assert_eq!(d.expires_in, 0);

        // Non-LAN rejected before any network call
        assert!(discover("8.8.8.8", 8770).is_err());
    }

    #[test]
    fn pair_and_host_calls_over_http() {
        // Client-side guards reject non-LAN and malformed codes before network
        assert!(pair("example.com", 8770, "1234", "PC").is_err());
        assert!(pair("127.0.0.1", 8770, "12ab", "PC").is_err());

        // Successful pair + error mapping
        let tok = "f".repeat(64);
        let tok_clone = tok.clone();
        let (port, h) = spawn_stub(2, move |line, body| {
            assert!(line.starts_with("POST /pair "), "{line}");
            let v: serde_json::Value = serde_json::from_str(&body).unwrap();
            if v["code"] == "0482" {
                (
                    200,
                    format!(
                        r#"{{"ok":true,"version":1,"token":"{tok_clone}","clientId":"cid-9","pcName":"HostPC","agentId":"aid-9"}}"#
                    ),
                )
            } else {
                (
                    401,
                    r#"{"ok":false,"error":"invalid pairing code","remainingAttempts":4}"#.into(),
                )
            }
        });
        let p = pair("127.0.0.1", port, " 04-82 ", "My Laptop").unwrap();
        assert_eq!(p.token, tok);
        assert_eq!(p.client_id, "cid-9");
        let err = pair("127.0.0.1", port, "9999", "My Laptop").unwrap_err();
        assert_eq!(err, "wrong pairing code (4 tries left)");
        h.join().unwrap();

        // Host-side pair_start, devices, revoke
        let (port, h) = spawn_stub(3, |line, body| {
            if line.starts_with("POST /pair/start ") {
                (200, r#"{"ok":true,"code":"1357","expiresIn":120}"#.into())
            } else if line.starts_with("GET /pair/devices ") {
                (
                    200,
                    r#"{"ok":true,"devices":[{"id":"dev-1","label":"iPhone","createdAt":"2026-12-31T00:00:00Z","lastUsedAt":"2026-12-31T00:05:00Z","ip":"192.168.1.45"}]}"#.into(),
                )
            } else {
                assert!(line.starts_with("POST /pair/revoke "), "{line}");
                let v: serde_json::Value = serde_json::from_str(&body).unwrap();
                assert_eq!(v["id"], "dev-1");
                (200, r#"{"ok":true,"id":"dev-1"}"#.into())
            }
        });
        let client = AgentClient::new("127.0.0.1", port, "master".into());
        let started = client.pair_start().unwrap();
        assert_eq!(started, PairStart { code: "1357".into(), expires_in: 120 });
        let devs = client.devices().unwrap();
        assert_eq!(devs.len(), 1);
        assert_eq!(devs[0].id, "dev-1");
        client.revoke("dev-1").unwrap();
        h.join().unwrap();

        // Host-side methods refuse non-loopback targets client-side
        let remote = AgentClient::new("192.168.1.20", 8770, "tok".into());
        assert!(remote.pair_start().is_err());
        assert!(remote.devices().is_err());
        assert!(remote.revoke("dev-1").is_err());
    }
}
