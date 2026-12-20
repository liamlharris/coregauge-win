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

/// Deterministic 4-digit verification code shared with Linux/iOS/macOS:
/// SHA-256(UTF8("{host}:{port}:{token}")) -> first 4 bytes BE u32 % 10000.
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

pub fn pair_uri(host: &str, port: u16, token: &str, name: &str) -> String {
    let code = pair_code(host, port, token);
    let mut uri = format!(
        "coregauge://pair?v=1&host={}&port={}&code={}&token={}",
        url_encode(host),
        port,
        code,
        url_encode(token)
    );
    if !name.is_empty() {
        uri.push_str("&name=");
        uri.push_str(&url_encode(name));
    }
    uri
}

pub fn parse_pair_uri(raw: &str) -> Result<PairInfo, &'static str> {
    let trimmed = raw.trim();
    let query = trimmed
        .strip_prefix("coregauge://pair?")
        .ok_or("Not a coregauge://pair? link")?;
    let mut host = String::new();
    let mut port: Option<u16> = None;
    let mut token = String::new();
    let mut code_in = String::new();
    let mut name = String::new();
    let (mut relay, mut device_token) = (false, false);
    for pair in query.split('&') {
        let Some((k, v)) = pair.split_once('=') else {
            continue;
        };
        let dv = url_decode(v);
        match k {
            "host" => host = dv,
            "port" => port = dv.parse::<u16>().ok().filter(|&p| p > 0),
            "token" => token = dv,
            "code" => code_in = dv,
            "name" => name = dv,
            "relay" => relay = !dv.is_empty(),
            "deviceToken" => device_token = !dv.is_empty(),
            _ => {}
        }
    }
    let port = port.ok_or("Missing or invalid port")?;
    if host.is_empty() || token.is_empty() {
        return Err("Missing host or token");
    }
    // Agent --relay-pair links carry a random PIN in code=, not the LAN hash.
    let code = if relay && device_token {
        code_in
    } else {
        let expected = pair_code(&host, port, &token);
        if !code_in.is_empty() && code_in != expected {
            return Err("4-digit code mismatch — verify pairing link");
        }
        expected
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
    fn roundtrip_and_mismatch() {
        let uri = pair_uri("192.168.1.213", 8770, "abc+123=/xyz", "Liam PC");
        assert!(uri.starts_with("coregauge://pair?v=1&"));
        let parsed = parse_pair_uri(&uri).unwrap();
        assert_eq!(parsed.host, "192.168.1.213");
        assert_eq!(parsed.port, 8770);
        assert_eq!(parsed.token, "abc+123=/xyz");
        assert_eq!(parsed.name, "Liam PC");
        assert_eq!(parsed.code.len(), 4);
        let bad = uri.replace(&format!("code={}", parsed.code), "code=0000");
        if parsed.code != "0000" {
            assert!(parse_pair_uri(&bad).is_err());
        }
    }

    #[test]
    fn relay_link_skips_hash() {
        let uri = "coregauge://pair?relay=https%3A%2F%2Fr&agentId=a&deviceToken=d&token=t&code=1234&host=1.2.3.4&port=8770";
        let p = parse_pair_uri(uri).unwrap();
        assert_eq!(p.host, "1.2.3.4");
        assert_eq!(p.code, "1234");
        let good = pair_code("1.2.3.4", 8770, "t");
        let bad = format!("{:04}", (good.parse::<u32>().unwrap() + 1) % 10000);
        let lan = format!("coregauge://pair?token=t&code={bad}&host=1.2.3.4&port=8770");
        assert!(parse_pair_uri(&lan).is_err());
    }

    #[test]
    fn rejects_port_zero() {
        assert!(parse_pair_uri("coregauge://pair?host=h&port=0&token=t").is_err());
    }
}
