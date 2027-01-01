use qrcode::QrCode;
use sha2::{Digest, Sha256};
use slint::{Image, Rgb8Pixel, SharedPixelBuffer};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PairInfo {
    pub host: String,
    pub port: u16,
    pub token: String,
    pub code: String,
    pub name: String,
}

/// Deterministic 4-digit verification code shared with legacy clients:
/// SHA-256(UTF8("{host}:{port}:{token}")) -> first 4 bytes BE u32 % 10000.
#[cfg_attr(not(test), allow(dead_code))]
pub fn pair_code(host: &str, port: u16, token: &str) -> String {
    let input = format!("{host}:{port}:{token}");
    let digest = Sha256::digest(input.as_bytes());
    let val = u32::from_be_bytes([digest[0], digest[1], digest[2], digest[3]]);
    format!("{:04}", val % 10_000)
}

pub fn format_code_spaced(code: &str) -> String {
    code.chars()
        .map(|c| c.to_string())
        .collect::<Vec<_>>()
        .join(" ")
}

pub fn url_encode(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for b in s.bytes() {
        match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(b as char);
            }
            _ => out.push_str(&format!("%{b:02X}")),
        }
    }
    out
}

pub fn url_decode(s: &str) -> String {
    let bytes = s.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            if let (Some(hi), Some(lo)) = (hex_val(bytes[i + 1]), hex_val(bytes[i + 2])) {
                out.push((hi << 4) | lo);
                i += 3;
                continue;
            }
        } else if bytes[i] == b'+' {
            out.push(b' ');
            i += 1;
            continue;
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn hex_val(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

/// Build a `coregauge://pair?v=1&...` pairing link.
/// Carries `code=<4_ascii_digits>` ONLY when `code` is an active 4-digit PIN
/// from `/pair/start`; omits `code=` when `None` or inactive.
pub fn pair_uri(host: &str, port: u16, token: &str, name: &str, code: Option<&str>) -> String {
    let mut uri = format!(
        "coregauge://pair?v=1&host={}&port={}",
        url_encode(host),
        port,
    );
    if let Some(norm) = code.and_then(crate::api::normalize_pair_code) {
        uri.push_str("&code=");
        uri.push_str(&norm);
    }
    uri.push_str("&token=");
    uri.push_str(&url_encode(token));
    if !name.is_empty() {
        uri.push_str("&name=");
        uri.push_str(&url_encode(name));
    }
    uri
}

/// Parse a `coregauge://pair?...` link.
/// Accepts optional 4-digit ASCII codes under `code|pin|verify|match|sas|otp`
/// (stripping whitespace/hyphens). When omitted, `PairInfo.code` is empty.
pub fn parse_pair_uri(raw: &str) -> Result<PairInfo, &'static str> {
    let trimmed = raw.trim();
    let query = trimmed
        .strip_prefix("coregauge://pair?")
        .ok_or("Not a coregauge://pair? link")?;
    let mut host = String::new();
    let mut port: Option<u16> = None;
    let mut token = String::new();
    let mut name = String::new();
    // Priority order: code > pin > verify > match > sas > otp
    let mut code_slots: [Option<String>; 6] = Default::default();
    for pair in query.split('&') {
        let Some((k, v)) = pair.split_once('=') else {
            continue;
        };
        let dv = url_decode(v);
        match k {
            "host" => host = dv.trim().to_string(),
            "port" => port = dv.trim().parse::<u16>().ok().filter(|&p| p > 0),
            "token" => token = dv,
            "name" => name = dv,
            "code" => {
                if !dv.trim().is_empty() {
                    code_slots[0] = Some(dv);
                }
            }
            "pin" => {
                if !dv.trim().is_empty() {
                    code_slots[1] = Some(dv);
                }
            }
            "verify" => {
                if !dv.trim().is_empty() {
                    code_slots[2] = Some(dv);
                }
            }
            "match" => {
                if !dv.trim().is_empty() {
                    code_slots[3] = Some(dv);
                }
            }
            "sas" => {
                if !dv.trim().is_empty() {
                    code_slots[4] = Some(dv);
                }
            }
            "otp" => {
                if !dv.trim().is_empty() {
                    code_slots[5] = Some(dv);
                }
            }
            _ => {}
        }
    }
    let port = port.ok_or("Missing or invalid port")?;
    if host.is_empty() || token.is_empty() {
        return Err("Missing host or token");
    }
    let code = match code_slots.into_iter().flatten().next() {
        Some(raw_code) => crate::api::normalize_pair_code(&raw_code)
            .ok_or("Invalid 4-digit pairing code")?,
        None => String::new(),
    };
    Ok(PairInfo {
        host,
        port,
        token,
        code,
        name,
    })
}

pub fn qr_image(data: &str, scale: u32) -> Option<Image> {
    let code = QrCode::new(data.as_bytes()).ok()?;
    let width = code.width() as u32;
    let quiet = 4u32;
    let total = (width + quiet * 2) * scale;
    let mut buf = SharedPixelBuffer::<Rgb8Pixel>::new(total, total);
    let slice = buf.make_mut_slice();
    // Fill white background
    slice.fill(Rgb8Pixel::new(255, 255, 255));
    let dark = Rgb8Pixel::new(10, 14, 22);
    let colors = code.to_colors();
    for y in 0..width {
        for x in 0..width {
            if colors[(y * width + x) as usize] == qrcode::Color::Dark {
                let px0 = (x + quiet) * scale;
                let py0 = (y + quiet) * scale;
                for dy in 0..scale {
                    let row = ((py0 + dy) * total) as usize;
                    for dx in 0..scale {
                        slice[row + (px0 + dx) as usize] = dark;
                    }
                }
            }
        }
    }
    Some(Image::from_rgb8(buf))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn active_pin_roundtrip_and_inactive_omits_code() {
        // Active /pair/start PIN (independent of legacy deterministic pair_code)
        let legacy = pair_code("192.168.1.213", 8770, "abc+123=/xyz");
        let active_pin = if legacy == "0482" { "1357" } else { "0482" };
        let uri = pair_uri(
            "192.168.1.213",
            8770,
            "abc+123=/xyz",
            "Liam PC",
            Some(active_pin),
        );
        assert!(uri.starts_with("coregauge://pair?v=1&"));
        assert!(uri.contains(&format!("&code={active_pin}&")));
        let parsed = parse_pair_uri(&uri).unwrap();
        assert_eq!(parsed.host, "192.168.1.213");
        assert_eq!(parsed.port, 8770);
        assert_eq!(parsed.token, "abc+123=/xyz");
        assert_eq!(parsed.name, "Liam PC");
        assert_eq!(parsed.code, active_pin);

        // Inactive PIN omits code= completely and parses with empty code
        let inactive = pair_uri("192.168.1.213", 8770, "abc+123=/xyz", "Liam PC", None);
        assert!(!inactive.contains("code="));
        let parsed_inactive = parse_pair_uri(&inactive).unwrap();
        assert_eq!(parsed_inactive.host, "192.168.1.213");
        assert_eq!(parsed_inactive.port, 8770);
        assert_eq!(parsed_inactive.token, "abc+123=/xyz");
        assert_eq!(parsed_inactive.name, "Liam PC");
        assert_eq!(parsed_inactive.code, "");

        // Invalid PIN passed to pair_uri is omitted rather than emitting garbage
        let bad_pin_uri = pair_uri("192.168.1.213", 8770, "tok", "", Some("abcd"));
        assert!(!bad_pin_uri.contains("code="));
    }

    #[test]
    fn parse_pair_uri_accepts_all_code_keys_and_normalizes_4_ascii_digits() {
        for key in ["code", "pin", "verify", "match", "sas", "otp"] {
            let uri = format!(
                "coregauge://pair?v=1&host=192.168.1.50&port=8770&{key}=04-82&token=tok"
            );
            let p = parse_pair_uri(&uri).unwrap();
            assert_eq!(p.code, "0482", "key={key}");

            let spaced = format!(
                "coregauge://pair?v=1&host=192.168.1.50&port=8770&{key}=04%2082&token=tok"
            );
            assert_eq!(parse_pair_uri(&spaced).unwrap().code, "0482", "key={key}");
        }

        // Priority: code > pin
        let both = "coregauge://pair?host=192.168.1.50&port=8770&pin=9999&code=0482&token=tok";
        assert_eq!(parse_pair_uri(both).unwrap().code, "0482");

        // Empty code param is treated as omitted
        let empty = "coregauge://pair?host=192.168.1.50&port=8770&code=&token=tok";
        assert_eq!(parse_pair_uri(empty).unwrap().code, "");
    }

    #[test]
    fn parse_pair_uri_rejects_invalid_codes_and_bad_non_ascii_digits() {
        for bad in ["123", "12345", "12ab", "----", "%D9%A0%D9%A4%D9%A8%D9%A2"] {
            let uri = format!(
                "coregauge://pair?v=1&host=192.168.1.50&port=8770&code={bad}&token=tok"
            );
            assert!(
                parse_pair_uri(&uri).is_err(),
                "expected invalid code rejection for {bad}"
            );
        }
        // Invalid value on alias key is also rejected
        assert!(parse_pair_uri(
            "coregauge://pair?host=192.168.1.50&port=8770&otp=12345&token=tok"
        )
        .is_err());
    }

    #[test]
    fn relay_link_accepts_random_pin() {
        let uri = "coregauge://pair?relay=https%3A%2F%2Fr&agentId=a&deviceToken=d&token=t&code=1234&host=1.2.3.4&port=8770";
        let p = parse_pair_uri(uri).unwrap();
        assert_eq!(p.host, "1.2.3.4");
        assert_eq!(p.code, "1234");
    }

    #[test]
    fn rejects_port_zero_and_missing_fields() {
        assert!(parse_pair_uri("coregauge://pair?host=h&port=0&token=t").is_err());
        assert!(parse_pair_uri("coregauge://pair?port=8770&token=t").is_err());
        assert!(parse_pair_uri("coregauge://pair?host=h&port=8770").is_err());
        assert!(parse_pair_uri("https://example.com?host=h&port=8770&token=t").is_err());
    }
}
