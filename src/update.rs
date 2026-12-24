//! Updates from GitHub Releases, fetched with Windows' built-in curl.exe.
//!
//! A copy put there by CoreGauge-Setup.exe updates itself: it downloads the new
//! installer from this repository's release, checks it against the release's
//! SHA256SUMS and runs it silently. Any other copy (portable zip, dev build)
//! only shows a notice linking to the release page.

use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};

use sha2::{Digest, Sha256};

// Public repo: the anonymous Releases API works with no token.
pub const GITHUB_REPO: &str = "liamlharris/coregauge-win";
pub const CURRENT_VERSION: &str = env!("CARGO_PKG_VERSION");
pub const CHECK_INTERVAL_SECS: u64 = 24 * 60 * 60;
const CREATE_NO_WINDOW: u32 = 0x0800_0000;
const INSTALLER_ASSET: &str = "CoreGauge-Setup.exe";
const SUMS_ASSET: &str = "SHA256SUMS";

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ReleaseInfo {
    pub version: String,
    pub url: String,
    /// None when the release lacks the installer or its checksums.
    pub installer: Option<Installer>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Installer {
    pub url: String,
    pub sums_url: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum UpdateStatus {
    Available(ReleaseInfo),
    UpToDate,
    Unavailable,
}

pub fn default_release_url() -> String {
    format!("https://github.com/{GITHUB_REPO}/releases/latest")
}

fn default_api_url() -> String {
    format!("https://api.github.com/repos/{GITHUB_REPO}/releases/latest")
}

/// PULSE_UPDATE_URL: a local stand-in for the GitHub API, for testing.
fn test_api_url() -> Option<String> {
    let url = std::env::var("PULSE_UPDATE_URL").ok()?;
    let url = url.trim();
    (!url.is_empty()).then(|| url.to_string())
}

/// Downloads must come from here: this repository's release files, or the
/// folder holding the test API file.
fn asset_prefix(test_api: Option<&str>) -> String {
    match test_api.and_then(|u| u.rsplit_once('/')) {
        Some((folder, _)) => format!("{folder}/"),
        None => format!("https://github.com/{GITHUB_REPO}/releases/download/"),
    }
}

pub fn parse_semver(tag: &str) -> Option<(u64, u64, u64)> {
    let trimmed = tag.trim();
    let without_v = trimmed
        .strip_prefix('v')
        .or_else(|| trimmed.strip_prefix('V'))
        .unwrap_or(trimmed);
    let core = without_v.split(['-', '+']).next()?;
    let mut parts = core.split('.');
    let major = parts.next()?.parse::<u64>().ok()?;
    let minor = parts.next()?.parse::<u64>().ok()?;
    let patch = parts.next()?.parse::<u64>().ok()?;
    if parts.next().is_some() {
        return None;
    }
    Some((major, minor, patch))
}

pub fn is_newer(current: &str, latest: &str) -> bool {
    match (parse_semver(current), parse_semver(latest)) {
        (Some(cur), Some(lat)) => lat > cur,
        _ => false,
    }
}

/// Only accept release URLs on this repository; fall back to releases/latest otherwise.
pub fn validate_release_url(url: &str) -> String {
    let trimmed = url.trim();
    if is_clean_url_under(trimmed, &format!("https://github.com/{GITHUB_REPO}/")) {
        trimmed.to_string()
    } else {
        default_release_url()
    }
}

fn is_clean_url_under(url: &str, prefix: &str) -> bool {
    url.starts_with(prefix)
        && !url.contains("..")
        && !url
            .chars()
            .any(|c| c.is_whitespace() || c.is_control() || c == '"')
}

pub fn parse_release_json(json: &str, asset_prefix: &str) -> Option<ReleaseInfo> {
    let v: serde_json::Value = serde_json::from_str(json).ok()?;
    if v.get("draft").and_then(|x| x.as_bool()).unwrap_or(false) {
        return None;
    }
    if v.get("prerelease").and_then(|x| x.as_bool()).unwrap_or(false) {
        return None;
    }
    let tag = v.get("tag_name").and_then(|x| x.as_str())?;
    let (maj, min, pat) = parse_semver(tag)?;
    let raw_url = v.get("html_url").and_then(|x| x.as_str()).unwrap_or("");
    let asset = |name: &str| {
        v.get("assets")?
            .as_array()?
            .iter()
            .find(|a| a.get("name").and_then(|n| n.as_str()) == Some(name))?
            .get("browser_download_url")?
            .as_str()
            .filter(|u| is_clean_url_under(u, asset_prefix))
            .map(str::to_string)
    };
    let installer = match (asset(INSTALLER_ASSET), asset(SUMS_ASSET)) {
        (Some(url), Some(sums_url)) => Some(Installer { url, sums_url }),
        _ => None,
    };
    Some(ReleaseInfo {
        version: format!("{maj}.{min}.{pat}"),
        url: validate_release_url(raw_url),
        installer,
    })
}

/// Absolute path: a bare name would search the (user-writable) app folder first.
fn curl_exe() -> PathBuf {
    let root = std::env::var_os("SystemRoot").unwrap_or_else(|| r"C:\Windows".into());
    Path::new(&root).join("System32").join("curl.exe")
}

/// GET `url`, following redirects; None on any network or HTTP error.
fn fetch(url: &str, max_secs: u32) -> Option<Vec<u8>> {
    let protocols = if test_api_url().is_some() { "=http,https" } else { "=https" };
    let out = std::process::Command::new(curl_exe())
        .args(["-fsSL", "--proto", protocols, "--proto-redir", protocols])
        .args(["--max-time", &max_secs.to_string()])
        .args(["-H", "Accept: application/vnd.github+json, application/octet-stream"])
        .args(["-H", &format!("User-Agent: CoreGauge/{CURRENT_VERSION}")])
        .arg(url)
        .stdin(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .creation_flags(CREATE_NO_WINDOW)
        .output()
        .ok()?;
    out.status.success().then_some(out.stdout)
}

pub fn check_update_status() -> UpdateStatus {
    let test_api = test_api_url();
    let prefix = asset_prefix(test_api.as_deref());
    let Some(body) = fetch(&test_api.unwrap_or_else(default_api_url), 8) else {
        return UpdateStatus::Unavailable;
    };
    let Ok(body) = std::str::from_utf8(&body) else {
        return UpdateStatus::Unavailable;
    };
    let Some(info) = parse_release_json(body, &prefix) else {
        return UpdateStatus::Unavailable;
    };
    if is_newer(CURRENT_VERSION, &info.version) {
        UpdateStatus::Available(info)
    } else {
        UpdateStatus::UpToDate
    }
}

/// True for a copy put there by CoreGauge-Setup.exe (its uninstaller sits next to the exe).
pub fn is_installed() -> bool {
    std::env::current_exe().is_ok_and(|exe| exe.with_file_name("unins000.exe").is_file())
}

/// Digest for `name` in `sha256sum` output ("<hex>  <name>" or "<hex> *<name>").
fn expected_sha256(sums: &str, name: &str) -> Option<String> {
    sums.lines().find_map(|line| {
        let (hex, file) = line.trim().split_once(char::is_whitespace)?;
        let file = file.trim_start().trim_start_matches('*');
        (file == name && hex.len() == 64 && hex.bytes().all(|b| b.is_ascii_hexdigit()))
            .then(|| hex.to_ascii_lowercase())
    })
}

fn sha256_hex(data: &[u8]) -> String {
    Sha256::digest(data).iter().map(|b| format!("{b:02x}")).collect()
}

fn download_dir() -> PathBuf {
    std::env::temp_dir().join("CoreGauge-update")
}

/// Remove the installer left behind by the update that started this version.
/// It is still finishing at that point, and Windows won't delete a running exe.
pub fn clean_up_download() {
    let dir = download_dir();
    for _ in 0..10 {
        if !dir.exists() || std::fs::remove_dir_all(&dir).is_ok() {
            return;
        }
        std::thread::sleep(std::time::Duration::from_secs(1));
    }
}

/// Download the installer and check it against the release's SHA256SUMS.
pub fn download_installer(installer: &Installer) -> Result<PathBuf, String> {
    let sums = fetch(&installer.sums_url, 30).ok_or("could not download the checksums")?;
    let expected = expected_sha256(&String::from_utf8_lossy(&sums), INSTALLER_ASSET)
        .ok_or("the release has no checksum for the installer")?;
    let data = fetch(&installer.url, 900).ok_or("could not download the installer")?;
    if sha256_hex(&data) != expected {
        return Err("the downloaded installer failed its checksum".into());
    }
    let dir = download_dir();
    let path = dir.join(INSTALLER_ASSET);
    std::fs::create_dir_all(&dir)
        .and_then(|()| std::fs::write(&path, &data))
        .map_err(|e| format!("could not save the installer: {e}"))?;
    Ok(path)
}

/// Start the silent installer. It stops this app and its agent, replaces them,
/// and starts the app again with its window shown or in the tray as before.
pub fn run_installer(path: &Path, window_visible: bool) -> Result<(), String> {
    std::process::Command::new(path)
        .args(["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"])
        .arg(if window_visible { "/RELAUNCH=window" } else { "/RELAUNCH=tray" })
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .spawn()
        .map(|_| ())
        .map_err(|e| format!("could not start the installer: {e}"))
}

/// Only a real answer from GitHub counts as a check; offline/errors retry next launch.
pub fn recorded_check_time(last: Option<u64>, status: &UpdateStatus, now: u64) -> Option<u64> {
    match status {
        UpdateStatus::Available(_) | UpdateStatus::UpToDate => Some(now),
        UpdateStatus::Unavailable => last,
    }
}

/// Open a validated release URL in the default browser via rundll32 (never cmd /C).
pub fn open_release_url(url: &str) {
    open_url(&validate_release_url(url));
}

/// Open a web address in the browser. Only for addresses we chose ourselves.
pub fn open_url(url: &str) {
    let _ = std::process::Command::new("rundll32.exe")
        .args(["url.dll,FileProtocolHandler", url])
        .creation_flags(CREATE_NO_WINDOW)
        .spawn();
}

pub fn now_unix_secs() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

pub fn should_auto_check(last_check: Option<u64>, now_secs: u64) -> bool {
    match last_check {
        None => true,
        Some(prev) => now_secs.saturating_sub(prev) >= CHECK_INTERVAL_SECS,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn semver_parsing_handles_valid_and_invalid_tags() {
        assert_eq!(parse_semver("v0.6.1"), Some((0, 6, 1)));
        assert_eq!(parse_semver("0.6.1"), Some((0, 6, 1)));
        assert_eq!(parse_semver(" V1.12.3 "), Some((1, 12, 3)));
        assert_eq!(parse_semver("v2.0.1-rc1"), Some((2, 0, 1)));
        assert_eq!(parse_semver("1.0.0+build5"), Some((1, 0, 0)));
        assert_eq!(parse_semver("0.6"), None);
        assert_eq!(parse_semver("0.6.1.2"), None);
        assert_eq!(parse_semver(""), None);
        assert_eq!(parse_semver("latest"), None);
    }

    #[test]
    fn is_newer_compares_newer_same_and_older() {
        assert!(is_newer("0.6.1", "v0.6.2"));
        assert!(is_newer("0.6.1", "v0.7.0"));
        assert!(is_newer("0.6.1", "v1.0.0"));
        assert!(!is_newer("0.6.1", "v0.6.1"));
        assert!(!is_newer("0.6.1", "0.6.1"));
        assert!(!is_newer("0.6.1", "v0.6.0"));
        assert!(!is_newer("0.6.1", "v0.5.9"));
        assert!(!is_newer("0.6.1", "not-a-version"));
    }

    #[test]
    fn release_json_skips_draft_and_prerelease() {
        let draft = r#"{"tag_name":"v0.7.0","draft":true,"prerelease":false,"html_url":"https://github.com/liamlharris/coregauge-win/releases/tag/v0.7.0"}"#;
        assert_eq!(parse_release_json(draft, &asset_prefix(None)), None);

        let pre = r#"{"tag_name":"v0.7.0","draft":false,"prerelease":true,"html_url":"https://github.com/liamlharris/coregauge-win/releases/tag/v0.7.0"}"#;
        assert_eq!(parse_release_json(pre, &asset_prefix(None)), None);

        let stable = r#"{"tag_name":"v0.6.2","draft":false,"prerelease":false,"html_url":"https://github.com/liamlharris/coregauge-win/releases/tag/v0.6.2"}"#;
        assert_eq!(
            parse_release_json(stable, &asset_prefix(None)),
            Some(ReleaseInfo {
                version: "0.6.2".into(),
                url: "https://github.com/liamlharris/coregauge-win/releases/tag/v0.6.2".into(),
                installer: None,
            })
        );
    }

    #[test]
    fn malicious_html_url_falls_back_to_releases_latest() {
        let fallback = "https://github.com/liamlharris/coregauge-win/releases/latest";
        for bad in [
            "https://evil.example/PulseWin.exe",
            "https://github.com/liamlharris/coregauge-win.evil.com/releases/tag/v9.9.9",
            "http://github.com/liamlharris/coregauge-win/releases/tag/v0.6.2",
            "javascript:alert(1)",
            "https://github.com/liamlharris/coregauge-win/releases & calc.exe",
            "https://github.com/liamlharris/coregauge-win/releases\"bad",
            "",
        ] {
            assert_eq!(validate_release_url(bad), fallback);
        }

        let bad_json = r#"{"tag_name":"v0.6.2","draft":false,"prerelease":false,"html_url":"https://evil.example/malware.exe"}"#;
        assert_eq!(
            parse_release_json(bad_json, &asset_prefix(None)),
            Some(ReleaseInfo {
                version: "0.6.2".into(),
                url: fallback.into(),
                installer: None,
            })
        );
    }

    #[test]
    fn real_github_manifest_parses_for_this_repo() {
        // Trimmed shape of GET /repos/{GITHUB_REPO}/releases/latest (extra keys must be ignored).
        let json = format!(
            r#"{{"url":"https://api.github.com/repos/{GITHUB_REPO}/releases/1","html_url":"https://github.com/{GITHUB_REPO}/releases/tag/v1.0.1","id":1,"tag_name":"v1.0.1","target_commitish":"main","name":"CoreGauge 1.0.1","draft":false,"prerelease":false,"published_at":"2026-12-21T00:00:00Z","assets":[{{"name":"CoreGauge-client.zip","browser_download_url":"https://github.com/{GITHUB_REPO}/releases/download/v1.0.1/CoreGauge-client.zip"}}],"body":"notes"}}"#
        );
        let info = parse_release_json(&json, &asset_prefix(None)).expect("manifest parses");
        assert_eq!(info.version, "1.0.1");
        assert_eq!(info.url, format!("https://github.com/{GITHUB_REPO}/releases/tag/v1.0.1"));
        assert!(is_newer("1.0.0", &info.version));
        assert_eq!(default_api_url(), format!("https://api.github.com/repos/{GITHUB_REPO}/releases/latest"));
        // GitHub's 404 body for "no releases yet" is not a release.
        assert_eq!(parse_release_json(r#"{"message":"Not Found","status":"404"}"#, &asset_prefix(None)), None);
    }

    #[test]
    fn update_check_records_only_real_outcomes() {
        let info = ReleaseInfo { version: "9.9.9".into(), url: default_release_url(), installer: None };
        assert_eq!(recorded_check_time(Some(5), &UpdateStatus::Unavailable, 100), Some(5));
        assert_eq!(recorded_check_time(None, &UpdateStatus::Unavailable, 100), None);
        assert_eq!(recorded_check_time(Some(5), &UpdateStatus::UpToDate, 100), Some(100));
        assert_eq!(recorded_check_time(None, &UpdateStatus::Available(info), 100), Some(100));
    }

    #[test]
    fn auto_check_respects_24h_interval() {
        assert!(should_auto_check(None, 1_000));
        assert!(!should_auto_check(Some(1_000), 1_000 + CHECK_INTERVAL_SECS - 1));
        assert!(should_auto_check(Some(1_000), 1_000 + CHECK_INTERVAL_SECS));
        assert!(!should_auto_check(Some(5_000), 1_000));
    }

    fn release_with_assets(installer_url: &str, sums_url: &str) -> String {
        format!(
            r#"{{"tag_name":"v1.2.0","assets":[{{"name":"CoreGauge-Setup.exe","browser_download_url":"{installer_url}"}},{{"name":"SHA256SUMS","browser_download_url":"{sums_url}"}}]}}"#
        )
    }

    #[test]
    fn installer_needs_both_assets_from_this_repo() {
        let base = "https://github.com/liamlharris/coregauge-win/releases/download/v1.2.0";
        let exe = format!("{base}/CoreGauge-Setup.exe");
        let sums = format!("{base}/SHA256SUMS");
        let parse = |json: &str| parse_release_json(json, &asset_prefix(None)).unwrap().installer;
        assert_eq!(
            parse(&release_with_assets(&exe, &sums)),
            Some(Installer { url: exe.clone(), sums_url: sums.clone() })
        );
        for bad in [
            "https://evil.example/CoreGauge-Setup.exe",
            "http://github.com/liamlharris/coregauge-win/releases/download/v1.2.0/CoreGauge-Setup.exe",
            "https://github.com/liamlharris/coregauge-win/releases/download/../../../evil/x.exe",
        ] {
            assert_eq!(parse(&release_with_assets(bad, &sums)), None);
            assert_eq!(parse(&release_with_assets(&exe, bad)), None);
        }
        assert_eq!(parse(r#"{"tag_name":"v1.2.0","assets":[]}"#), None);
    }

    #[test]
    fn test_api_moves_the_allowed_download_folder() {
        assert_eq!(asset_prefix(Some("http://127.0.0.1:9/x/latest.json")), "http://127.0.0.1:9/x/");
    }

    #[test]
    fn checksum_lookup_matches_exact_file_name() {
        let hex = sha256_hex(b"abc");
        assert_eq!(hex, "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
        let sums = format!("{}  other.exe\r\n{}  CoreGauge-Setup.exe\r\n", "0".repeat(64), hex.to_uppercase());
        assert_eq!(expected_sha256(&sums, "CoreGauge-Setup.exe"), Some(hex.clone()));
        assert_eq!(expected_sha256(&format!("{hex} *CoreGauge-Setup.exe"), "CoreGauge-Setup.exe"), Some(hex));
        assert_eq!(expected_sha256("abc  CoreGauge-Setup.exe", "CoreGauge-Setup.exe"), None);
        assert_eq!(expected_sha256(&sums, "Setup.exe"), None);
    }
}
