//! Tiny HTTP client for the Pulse agent protocol (see pulse-agent/PROTOCOL.md).
//! ureq 3.x, synchronous — always called from the poller thread, never the UI thread.

use serde::Deserialize;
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

pub struct AgentClient {
    agent: ureq::Agent,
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
        Self {
            agent,
            base: format!("http://{host}:{port}"),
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
    use super::{friendly, Health};

    #[test]
    fn friendly_goes_by_status_code() {
        assert!(friendly(&ureq::Error::StatusCode(401)).contains("token"));
        assert!(friendly(&ureq::Error::StatusCode(403)).contains("policy"));
        let e = ureq::Error::BadUri("10.0.0.5:4010".into());
        assert!(!friendly(&e).contains("rejected"));
    }

    #[test]
    fn health_relay_optional() {
        let h: Health = serde_json::from_str(r#"{"ok":true,"version":1,"pcName":"x"}"#).unwrap();
        assert!(h.relay.is_none());
        let h: Health =
            serde_json::from_str(r#"{"ok":true,"version":1,"pcName":"x","relay":{"connected":true}}"#)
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
}
