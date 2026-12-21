//! GitHub Releases auto-update check via Windows built-in curl.exe.
//! Never auto-downloads binaries or executes downloaded content.

use std::os::windows::process::CommandExt;

// Public repo: the anonymous Releases API works with no token.
pub const GITHUB_REPO: &str = "liamlharris/coregauge-win";
pub const CURRENT_VERSION: &str = env!("CARGO_PKG_VERSION");
pub const CHECK_INTERVAL_SECS: u64 = 24 * 60 * 60;
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ReleaseInfo {
    pub version: String,
    pub url: String,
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

fn update_api_url() -> String {
    match std::env::var("PULSE_UPDATE_URL") {
        Ok(u) if !u.trim().is_empty() => u.trim().to_string(),
        _ => default_api_url(),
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
    let prefix = format!("https://github.com/{GITHUB_REPO}/");
    if trimmed.starts_with(&prefix)
        && !trimmed
            .chars()
            .any(|c| c.is_whitespace() || c.is_control() || c == '"')
    {
        trimmed.to_string()
    } else {
        default_release_url()
    }
}

pub fn parse_release_json(json: &str) -> Option<ReleaseInfo> {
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
    Some(ReleaseInfo {
        version: format!("{maj}.{min}.{pat}"),
        url: validate_release_url(raw_url),
    })
}

pub fn check_update_status() -> UpdateStatus {
    let url = update_api_url();
    let ua = format!("User-Agent: CoreGauge/{CURRENT_VERSION}");
    let output = std::process::Command::new("curl.exe")
        .args([
            "-fsSL",
            "--max-time",
            "8",
            "-H",
            "Accept: application/vnd.github+json",
            "-H",
            &ua,
            &url,
        ])
        .stdin(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .creation_flags(CREATE_NO_WINDOW)
        .output();
    let Ok(out) = output else {
        return UpdateStatus::Unavailable;
    };
    if !out.status.success() {
        return UpdateStatus::Unavailable;
    }
    let Ok(body) = std::str::from_utf8(&out.stdout) else {
        return UpdateStatus::Unavailable;
    };
    let Some(info) = parse_release_json(body) else {
        return UpdateStatus::Unavailable;
    };
    if is_newer(CURRENT_VERSION, &info.version) {
        UpdateStatus::Available(info)
    } else {
        UpdateStatus::UpToDate
    }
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
    let safe = validate_release_url(url);
    let _ = std::process::Command::new("rundll32.exe")
        .args(["url.dll,FileProtocolHandler", &safe])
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
        assert_eq!(parse_release_json(draft), None);

        let pre = r#"{"tag_name":"v0.7.0","draft":false,"prerelease":true,"html_url":"https://github.com/liamlharris/coregauge-win/releases/tag/v0.7.0"}"#;
        assert_eq!(parse_release_json(pre), None);

        let stable = r#"{"tag_name":"v0.6.2","draft":false,"prerelease":false,"html_url":"https://github.com/liamlharris/coregauge-win/releases/tag/v0.6.2"}"#;
        assert_eq!(
            parse_release_json(stable),
            Some(ReleaseInfo {
                version: "0.6.2".into(),
                url: "https://github.com/liamlharris/coregauge-win/releases/tag/v0.6.2".into(),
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
            parse_release_json(bad_json),
            Some(ReleaseInfo {
                version: "0.6.2".into(),
                url: fallback.into(),
            })
        );
    }

    #[test]
    fn real_github_manifest_parses_for_this_repo() {
        // Trimmed shape of GET /repos/{GITHUB_REPO}/releases/latest (extra keys must be ignored).
        let json = format!(
            r#"{{"url":"https://api.github.com/repos/{GITHUB_REPO}/releases/1","html_url":"https://github.com/{GITHUB_REPO}/releases/tag/v1.0.1","id":1,"tag_name":"v1.0.1","target_commitish":"main","name":"CoreGauge 1.0.1","draft":false,"prerelease":false,"published_at":"2026-12-21T00:00:00Z","assets":[{{"name":"CoreGauge-client.zip","browser_download_url":"https://github.com/{GITHUB_REPO}/releases/download/v1.0.1/CoreGauge-client.zip"}}],"body":"notes"}}"#
        );
        let info = parse_release_json(&json).expect("manifest parses");
        assert_eq!(info.version, "1.0.1");
        assert_eq!(info.url, format!("https://github.com/{GITHUB_REPO}/releases/tag/v1.0.1"));
        assert!(is_newer("1.0.0", &info.version));
        assert_eq!(default_api_url(), format!("https://api.github.com/repos/{GITHUB_REPO}/releases/latest"));
        // GitHub's 404 body for "no releases yet" is not a release.
        assert_eq!(parse_release_json(r#"{"message":"Not Found","status":"404"}"#), None);
    }

    #[test]
    fn update_check_records_only_real_outcomes() {
        let info = ReleaseInfo { version: "9.9.9".into(), url: default_release_url() };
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
}
