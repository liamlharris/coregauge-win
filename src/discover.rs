//! Local `/24` LAN discovery sweep for CoreGauge agents on port 8770.
//!
//! Pure subnet generation, deduplication, and bounded-worker sweep logic live
//! here alongside the background thread helper so every non-UI piece can be
//! unit-tested with a fake probe function.

use crate::api::{self, Discover};
use std::collections::HashMap;
use std::net::Ipv4Addr;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;
use std::thread;
use std::time::Duration;

/// Default CoreGauge agent HTTP port swept on the local `/24`.
pub const DEFAULT_PORT: u16 = 8770;

/// Per-host probe timeout (connect + response) during a LAN sweep.
pub const PROBE_TIMEOUT: Duration = Duration::from_millis(600);

/// Maximum simultaneous HTTP probes during a `/24` sweep.
pub const MAX_CONCURRENCY: usize = 32;

/// One discovered LAN PC row ready for display in the client pairing UI.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DiscoveredRow {
    pub pc_name: String,
    pub host: String,
    pub port: u16,
    /// Formatted `host:port` (brackets IPv6 if present).
    pub host_port: String,
    pub agent_id: String,
    /// True when the host currently has an active 4-digit pairing PIN.
    pub ready: bool,
    pub expires_in: u32,
    /// True when another discovered endpoint reported the same non-empty `agent_id`.
    pub duplicate_agent_id: bool,
}

impl DiscoveredRow {
    pub fn from_discover(host: &str, port: u16, d: Discover) -> Self {
        let trimmed = host.trim();
        let formatted_host =
            api::format_http_host(trimmed).unwrap_or_else(|_| trimmed.to_string());
        Self {
            pc_name: d.pc_name,
            host: trimmed.to_string(),
            port,
            host_port: format!("{formatted_host}:{port}"),
            agent_id: d.agent_id,
            ready: d.pairing,
            expires_in: d.expires_in,
            duplicate_agent_id: false,
        }
    }
}

/// Generate all peer IPv4 addresses in the `/24` containing `local_ip`
/// (`.1` through `.254`, excluding `.0`, `.255`, and `local_ip` itself).
///
/// Returns an empty list when `local_ip` is empty, invalid, IPv6, loopback,
/// or outside LAN ranges (`api::is_lan_host`).
pub fn slash24_hosts(local_ip: &str) -> Vec<String> {
    let Ok(ip) = local_ip.trim().parse::<Ipv4Addr>() else {
        return Vec::new();
    };
    if ip.is_loopback() || !api::is_lan_host(&ip.to_string()) {
        return Vec::new();
    }
    let [a, b, c, self_octet] = ip.octets();
    let mut hosts = Vec::with_capacity(253);
    for last in 1u8..=254u8 {
        if last == self_octet {
            continue;
        }
        hosts.push(format!("{a}.{b}.{c}.{last}"));
    }
    hosts
}

fn normalized_endpoint_key(host: &str, port: u16) -> (String, u16) {
    let norm = api::normalize_pair_ip(host);
    let trimmed = norm.strip_suffix('.').unwrap_or(&norm);
    (trimmed.to_string(), port)
}

/// Deduplicate discovered rows strictly by normalized `(host, port)` — never
/// collapsing distinct IPs that share an unauthenticated `agent_id`. Rows
/// sharing a non-empty `agent_id` across distinct endpoints are kept and
/// flagged with `duplicate_agent_id = true`.
///
/// Returned in deterministic UI order: ready-to-pair first, then by `pc_name`
/// (case-insensitive), then by `host_port`.
pub fn dedupe_rows(rows: Vec<DiscoveredRow>) -> Vec<DiscoveredRow> {
    let mut by_key: HashMap<(String, u16), DiscoveredRow> = HashMap::with_capacity(rows.len());
    for row in rows {
        let key = normalized_endpoint_key(&row.host, row.port);
        match by_key.get_mut(&key) {
            Some(existing) => {
                if is_better_duplicate(&row, existing) {
                    *existing = row;
                }
            }
            None => {
                by_key.insert(key, row);
            }
        }
    }
    let mut out: Vec<DiscoveredRow> = by_key.into_values().collect();
    let mut id_counts: HashMap<String, usize> = HashMap::new();
    for row in &out {
        let aid = row.agent_id.trim();
        if !aid.is_empty() {
            *id_counts.entry(aid.to_string()).or_insert(0) += 1;
        }
    }
    for row in &mut out {
        let aid = row.agent_id.trim();
        row.duplicate_agent_id = !aid.is_empty() && id_counts.get(aid).copied().unwrap_or(0) > 1;
    }
    out.sort_by(|a, b| {
        b.ready
            .cmp(&a.ready)
            .then_with(|| {
                a.pc_name
                    .to_ascii_lowercase()
                    .cmp(&b.pc_name.to_ascii_lowercase())
            })
            .then_with(|| a.host_port.cmp(&b.host_port))
    });
    out
}

/// Deterministic tie-breaker when the exact same normalized `(host, port)`
/// appears more than once: prefer active pairing (`ready`), then longer
/// `expires_in`, then lower `host_port`.
fn is_better_duplicate(candidate: &DiscoveredRow, existing: &DiscoveredRow) -> bool {
    let cand_rank = (candidate.ready, candidate.expires_in);
    let cur_rank = (existing.ready, existing.expires_in);
    cand_rank > cur_rank || (cand_rank == cur_rank && candidate.host_port < existing.host_port)
}

/// Probe every address in `hosts` on `port` using at most `max_concurrency`
/// worker threads, then deduplicate and sort the discovered rows.
pub fn sweep_hosts<F>(
    hosts: Vec<String>,
    port: u16,
    max_concurrency: usize,
    probe: F,
) -> Vec<DiscoveredRow>
where
    F: Fn(&str, u16) -> Option<Discover> + Send + Sync,
{
    if hosts.is_empty() || port == 0 {
        return Vec::new();
    }
    let worker_count = max_concurrency.max(1).min(hosts.len());
    let next = AtomicUsize::new(0);
    let found = Mutex::new(Vec::<DiscoveredRow>::new());

    thread::scope(|scope| {
        for _ in 0..worker_count {
            let hosts = &hosts;
            let next = &next;
            let found = &found;
            let probe = &probe;
            scope.spawn(move || loop {
                let idx = next.fetch_add(1, Ordering::Relaxed);
                if idx >= hosts.len() {
                    break;
                }
                let host = &hosts[idx];
                if let Some(d) = probe(host, port) {
                    found
                        .lock()
                        .unwrap()
                        .push(DiscoveredRow::from_discover(host, port, d));
                }
            });
        }
    });

    dedupe_rows(found.into_inner().unwrap())
}

/// Sweep the `/24` derived from `local_ip` on `port` using `api::discover_with_timeout`.
pub fn scan_subnet(
    local_ip: &str,
    port: u16,
    timeout: Duration,
) -> Result<Vec<DiscoveredRow>, String> {
    if port == 0 {
        return Err("port must be between 1 and 65535".into());
    }
    let hosts = slash24_hosts(local_ip);
    if hosts.is_empty() {
        return Err("No LAN address \u{2014} connect to a local network to scan.".into());
    }
    Ok(sweep_hosts(hosts, port, MAX_CONCURRENCY, |host, p| {
        api::discover_with_timeout(host, p, timeout).ok()
    }))
}

/// Sweep this PC's local `/24` (from `lan::lan_ip()`) on port 8770.
pub fn scan_lan() -> Result<Vec<DiscoveredRow>, String> {
    let local_ip = crate::lan::lan_ip();
    scan_subnet(&local_ip, DEFAULT_PORT, PROBE_TIMEOUT)
}

/// Run [`scan_lan`] on a background thread and deliver the result to `on_done`.
pub fn scan_lan_async<F>(on_done: F) -> thread::JoinHandle<()>
where
    F: FnOnce(Result<Vec<DiscoveredRow>, String>) + Send + 'static,
{
    thread::Builder::new()
        .name("lan-discover".into())
        .spawn(move || {
            let res = scan_lan();
            on_done(res);
        })
        .expect("failed to spawn lan-discover thread")
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashSet;

    fn make_discover(name: &str, agent_id: &str, pairing: bool, expires_in: u32) -> Discover {
        Discover {
            pc_name: name.into(),
            agent_id: agent_id.into(),
            pairing,
            expires_in,
            pair_nonce: pairing.then(|| "0123456789abcdef0123456789abcdef".into()),
        }
    }

    #[test]
    fn slash24_generates_253_peers_excluding_network_broadcast_and_self() {
        let hosts = slash24_hosts("192.168.1.42");
        assert_eq!(hosts.len(), 253);
        assert_eq!(hosts.first().map(String::as_str), Some("192.168.1.1"));
        assert_eq!(hosts.last().map(String::as_str), Some("192.168.1.254"));
        assert!(!hosts.iter().any(|h| h == "192.168.1.0"));
        assert!(!hosts.iter().any(|h| h == "192.168.1.255"));
        assert!(!hosts.iter().any(|h| h == "192.168.1.42"));
        assert!(hosts.iter().any(|h| h == "192.168.1.41"));
        assert!(hosts.iter().any(|h| h == "192.168.1.43"));
        let uniq: HashSet<&str> = hosts.iter().map(String::as_str).collect();
        assert_eq!(uniq.len(), 253);

        // Edge octets: .1 and .254
        let at_start = slash24_hosts("10.0.5.1");
        assert_eq!(at_start.len(), 253);
        assert_eq!(at_start.first().map(String::as_str), Some("10.0.5.2"));
        assert_eq!(at_start.last().map(String::as_str), Some("10.0.5.254"));

        let at_end = slash24_hosts("172.16.9.254");
        assert_eq!(at_end.len(), 253);
        assert_eq!(at_end.first().map(String::as_str), Some("172.16.9.1"));
        assert_eq!(at_end.last().map(String::as_str), Some("172.16.9.253"));

        // CGNAT and IPv4 link-local LAN subnets are allowed too
        assert_eq!(slash24_hosts("100.64.10.5").len(), 253);
        assert_eq!(slash24_hosts("169.254.2.7").len(), 253);
        // Leading/trailing whitespace is trimmed
        assert_eq!(slash24_hosts(" 192.168.50.8 \n").len(), 253);
    }

    #[test]
    fn slash24_rejects_invalid_loopback_ipv6_and_public_ips() {
        for bad in [
            "",
            "   ",
            "not-an-ip",
            "127.0.0.1",
            "127.0.1.1",
            "8.8.8.8",
            "1.1.1.1",
            "0.0.0.0",
            "224.0.0.1",
            "::1",
            "fe80::1",
            "192.168.1.10:8770",
            "desk.local",
        ] {
            assert!(
                slash24_hosts(bad).is_empty(),
                "expected empty /24 list for {bad:?}"
            );
        }
    }

    #[test]
    fn dedupe_strictly_by_normalized_host_port_and_flags_duplicate_agent_ids() {
        let rows = vec![
            // Same agentId on two distinct IPs: BOTH rows must stay and be flagged!
            DiscoveredRow::from_discover(
                "192.168.1.10",
                8770,
                make_discover("Gaming Rig", "aid-1", false, 0),
            ),
            DiscoveredRow::from_discover(
                "192.168.1.11",
                8770,
                make_discover("Gaming Rig", "aid-1", true, 95),
            ),
            // Exact same normalized (host, port) (IPv4 + IPv4-mapped IPv6): MUST collapse,
            // keeping the ready / longer-expiry entry and NOT flagging duplicate_agent_id.
            DiscoveredRow::from_discover(
                "192.168.1.20",
                8770,
                make_discover("Alpha Box", "aid-2", true, 40),
            ),
            DiscoveredRow::from_discover(
                "::ffff:192.168.1.20",
                8770,
                make_discover("Alpha Box", "aid-2", true, 110),
            ),
            // Same IPv6 endpoint with and without zone/uppercase collapses to one row.
            DiscoveredRow::from_discover(
                "[FE80::1%en0]",
                8770,
                make_discover("Mac Mini", "aid-3", false, 0),
            ),
            DiscoveredRow::from_discover(
                "fe80::1",
                8770,
                make_discover("Mac Mini", "aid-3", false, 0),
            ),
            // Legacy hosts without agentId: distinct host:port entries stay separate
            // and are NOT flagged as duplicate_agent_id; identical host:port collapses.
            DiscoveredRow::from_discover(
                "192.168.1.60",
                8770,
                make_discover("Old PC A", "", false, 0),
            ),
            DiscoveredRow::from_discover(
                "192.168.1.60",
                8770,
                make_discover("Old PC A", "", false, 0),
            ),
            DiscoveredRow::from_discover(
                "192.168.1.61",
                8770,
                make_discover("Old PC B", "", false, 0),
            ),
        ];

        let out = dedupe_rows(rows);
        assert_eq!(out.len(), 6);

        // Ready PCs come first, sorted alphabetically by pc_name (case-insensitive)
        assert_eq!(out[0].pc_name, "Alpha Box");
        assert_eq!(out[0].expires_in, 110);
        assert!(out[0].ready);
        assert!(!out[0].duplicate_agent_id);

        assert_eq!(out[1].pc_name, "Gaming Rig");
        assert_eq!(out[1].host_port, "192.168.1.11:8770");
        assert!(out[1].ready);
        assert!(out[1].duplicate_agent_id);

        // Non-ready PCs follow alphabetically
        assert_eq!(out[2].pc_name, "Gaming Rig");
        assert_eq!(out[2].host_port, "192.168.1.10:8770");
        assert!(!out[2].ready);
        assert!(out[2].duplicate_agent_id);

        assert_eq!(out[3].pc_name, "Mac Mini");
        assert_eq!(out[3].host_port, "[fe80::1]:8770");
        assert!(!out[3].duplicate_agent_id);

        assert_eq!(out[4].pc_name, "Old PC A");
        assert_eq!(out[4].host_port, "192.168.1.60:8770");
        assert!(!out[4].duplicate_agent_id);

        assert_eq!(out[5].pc_name, "Old PC B");
        assert_eq!(out[5].host_port, "192.168.1.61:8770");
        assert!(!out[5].duplicate_agent_id);
    }

    #[test]
    fn bounded_workers_enforce_concurrency_limit_and_probe_every_host() {
        let hosts: Vec<String> = (1..=48).map(|i| format!("192.168.1.{i}")).collect();
        let in_flight = AtomicUsize::new(0);
        let peak_in_flight = AtomicUsize::new(0);
        let seen = Mutex::new(HashSet::<String>::new());
        let limit = 4usize;

        let rows = sweep_hosts(hosts.clone(), DEFAULT_PORT, limit, |host, port| {
            assert_eq!(port, DEFAULT_PORT);
            let now = in_flight.fetch_add(1, Ordering::SeqCst) + 1;
            peak_in_flight.fetch_max(now, Ordering::SeqCst);

            // Brief pause so multiple workers overlap in flight.
            thread::sleep(Duration::from_millis(4));

            let inserted = seen.lock().unwrap().insert(host.to_string());
            assert!(inserted, "host probed more than once: {host}");

            let result = match host {
                "192.168.1.5" => Some(make_discover("Workstation", "aid-ws", false, 0)),
                "192.168.1.19" => Some(make_discover("Workstation", "aid-ws", true, 88)),
                "192.168.1.33" => Some(make_discover("Media PC", "aid-media", false, 0)),
                _ => None,
            };

            in_flight.fetch_sub(1, Ordering::SeqCst);
            result
        });

        assert_eq!(in_flight.load(Ordering::SeqCst), 0);
        let peak = peak_in_flight.load(Ordering::SeqCst);
        assert!(
            peak <= limit,
            "concurrency limit {limit} exceeded (peak was {peak})"
        );
        assert!(
            peak >= 2,
            "expected concurrent workers, but peak concurrency was {peak}"
        );
        assert_eq!(seen.lock().unwrap().len(), hosts.len());

        // Distinct IPs sharing aid-ws are both kept and flagged duplicate_agent_id.
        assert_eq!(rows.len(), 3);
        assert_eq!(rows[0].pc_name, "Workstation");
        assert_eq!(rows[0].host_port, "192.168.1.19:8770");
        assert!(rows[0].ready);
        assert!(rows[0].duplicate_agent_id);
        assert_eq!(rows[1].pc_name, "Media PC");
        assert_eq!(rows[1].host_port, "192.168.1.33:8770");
        assert!(!rows[1].ready);
        assert!(!rows[1].duplicate_agent_id);
        assert_eq!(rows[2].pc_name, "Workstation");
        assert_eq!(rows[2].host_port, "192.168.1.5:8770");
        assert!(!rows[2].ready);
        assert!(rows[2].duplicate_agent_id);
    }

    #[test]
    fn sweep_hosts_handles_edge_cases() {
        let calls = AtomicUsize::new(0);
        assert!(sweep_hosts(Vec::new(), 8770, 8, |_, _| {
            calls.fetch_add(1, Ordering::Relaxed);
            None
        })
        .is_empty());
        assert!(sweep_hosts(vec!["192.168.1.2".into()], 0, 8, |_, _| {
            calls.fetch_add(1, Ordering::Relaxed);
            None
        })
        .is_empty());
        assert_eq!(calls.load(Ordering::Relaxed), 0);

        // max_concurrency = 0 clamps to 1 worker instead of hanging or panicking.
        let rows = sweep_hosts(
            vec!["192.168.1.2".into(), "192.168.1.3".into()],
            8770,
            0,
            |host, _| {
                calls.fetch_add(1, Ordering::Relaxed);
                (host == "192.168.1.3").then(|| make_discover("Solo", "aid-s", true, 60))
            },
        );
        assert_eq!(calls.load(Ordering::Relaxed), 2);
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].host_port, "192.168.1.3:8770");
    }

    #[test]
    fn scan_subnet_validates_inputs() {
        assert!(scan_subnet("", DEFAULT_PORT, PROBE_TIMEOUT).is_err());
        assert!(scan_subnet("8.8.8.8", DEFAULT_PORT, PROBE_TIMEOUT).is_err());
        assert!(scan_subnet("192.168.1.10", 0, PROBE_TIMEOUT).is_err());
    }

    #[test]
    fn discovered_row_formats_ipv4_and_ipv6_host_port() {
        let r4 = DiscoveredRow::from_discover(
            " 192.168.1.25 ",
            8770,
            make_discover("Desk", "aid-4", true, 120),
        );
        assert_eq!(r4.host, "192.168.1.25");
        assert_eq!(r4.host_port, "192.168.1.25:8770");
        assert!(r4.ready);

        let r6 = DiscoveredRow::from_discover(
            "fe80::1%en0",
            8770,
            make_discover("Mac", "aid-6", false, 0),
        );
        assert_eq!(r6.host_port, "[fe80::1]:8770");
        assert!(!r6.ready);
    }
}
