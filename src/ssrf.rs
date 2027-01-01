use std::net::{IpAddr, Ipv4Addr};
use thiserror::Error;
use url::Url;

#[derive(Debug, Error)]
pub enum SsrfError {
    #[error("[invalid_url] Could not parse URL: {0}")]
    InvalidUrl(String),
    #[error("[invalid_url] Unsupported URL scheme: {0}")]
    UnsupportedScheme(String),
    #[error("[invalid_url] URL host is missing")]
    MissingHost,
    #[error("[invalid_url] Private or local network URLs are not allowed")]
    BlockedAddress,
    #[error("[invalid_url] Could not resolve URL host: {0}")]
    ResolutionFailed(String),
}

/// Validates that a URL uses http/https and (unless `allow_private` is true)
/// does not target loopback, private, link-local, or unspecified IP ranges.
pub fn validate_url(raw: &str, allow_private: bool) -> Result<Url, SsrfError> {
    let parsed = Url::parse(raw).map_err(|e| SsrfError::InvalidUrl(e.to_string()))?;
    match parsed.scheme() {
        "http" | "https" => {}
        other => return Err(SsrfError::UnsupportedScheme(other.to_string())),
    }
    let host = parsed
        .host_str()
        .ok_or(SsrfError::MissingHost)?
        .trim_matches(['[', ']']);
    if allow_private {
        return Ok(parsed);
    }

    let trimmed = host.trim_end_matches('.').to_ascii_lowercase();
    if trimmed == "localhost" || trimmed.ends_with(".localhost") {
        return Err(SsrfError::BlockedAddress);
    }

    if let Ok(ip) = trimmed.trim_matches(['[', ']']).parse::<IpAddr>() {
        if is_blocked_ip(ip) {
            return Err(SsrfError::BlockedAddress);
        }
        return Ok(parsed);
    }

    Ok(parsed)
}

pub async fn validate_url_resolved(raw: &str, allow_private: bool) -> Result<Url, SsrfError> {
    let parsed = validate_url(raw, allow_private)?;
    if allow_private {
        return Ok(parsed);
    }
    let host = parsed
        .host_str()
        .ok_or(SsrfError::MissingHost)?
        .trim_matches(['[', ']']);
    let port = parsed.port_or_known_default().unwrap_or(443);
    let addrs = tokio::net::lookup_host((host, port))
        .await
        .map_err(|e| SsrfError::ResolutionFailed(e.to_string()))?;
    let mut saw_any = false;
    for addr in addrs {
        saw_any = true;
        if is_blocked_ip(addr.ip()) {
            return Err(SsrfError::BlockedAddress);
        }
    }
    if !saw_any {
        return Err(SsrfError::ResolutionFailed(host.to_string()));
    }
    Ok(parsed)
}

pub fn is_blocked_ip(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => {
            v4.is_private()
                || v4.is_loopback()
                || v4.is_link_local()
                || v4.is_unspecified()
                || v4.is_broadcast()
                || v4.is_multicast()
                // "This host on this network" (0.0.0.0/8)
                || v4.octets()[0] == 0
                // Carrier-grade NAT (100.64.0.0/10)
                || (v4.octets()[0] == 100 && (64..=127).contains(&v4.octets()[1]))
        }
        IpAddr::V6(v6) => {
            v6.is_loopback()
                || v6.is_unspecified()
                || v6.is_multicast()
                // Unique local (fc00::/7)
                || (v6.segments()[0] & 0xfe00) == 0xfc00
                // Link-local (fe80::/10)
                || (v6.segments()[0] & 0xffc0) == 0xfe80
                // IPv4-mapped IPv6 (::ffff:0:0/96)
                || v6.to_ipv4_mapped().is_some_and(|v4| is_blocked_ip(IpAddr::V4(v4)))
                // Deprecated IPv4-compatible IPv6 (::/96)
                || (v6.segments()[..6] == [0; 6]
                    && is_blocked_ip(IpAddr::V4(Ipv4Addr::new(
                        (v6.segments()[6] >> 8) as u8,
                        v6.segments()[6] as u8,
                        (v6.segments()[7] >> 8) as u8,
                        v6.segments()[7] as u8,
                    ))))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn blocks_loopback_and_private_literals() {
        assert!(validate_url("http://127.0.0.1:8191/", false).is_err());
        assert!(validate_url("http://10.0.0.1/", false).is_err());
        assert!(validate_url("http://169.254.169.254/latest/meta-data/", false).is_err());
        assert!(validate_url("http://localhost/secret", false).is_err());
        assert!(validate_url("http://[::1]/", false).is_err());
    }

    #[test]
    fn allows_public_https_url() {
        assert!(validate_url("https://example.com/", false).is_ok());
    }

    #[test]
    fn blocks_non_http_schemes() {
        assert!(validate_url("file:///etc/passwd", true).is_err());
    }

    #[test]
    fn allows_private_when_flag_enabled() {
        assert!(validate_url("http://127.0.0.1:8080/", true).is_ok());
    }

    #[test]
    fn blocks_ipv4_mapped_and_special_ranges() {
        for url in [
            "http://0.0.0.0/",
            "http://0.1.2.3/",
            "http://172.16.0.1/",
            "http://192.168.1.1/",
            "http://100.64.0.1/",
            "http://224.0.0.1/",
            "http://[fc00::1]/",
            "http://[fd00:ec2::254]/",
            "http://[fe80::1]/",
            "http://[ff02::1]/",
            "http://[::]/",
            "http://[::ffff:127.0.0.1]/",
            "http://[::ffff:10.0.0.1]/",
            "http://[::ffff:172.16.0.1]/",
            "http://[::ffff:192.168.1.1]/",
            "http://[::ffff:169.254.169.254]/latest/meta-data/",
            "http://[::ffff:100.64.0.1]/",
            "http://[::ffff:0.0.0.0]/",
            "http://[::ffff:224.0.0.1]/",
            "http://[::127.0.0.1]/",
        ] {
            assert!(validate_url(url, false).is_err(), "expected {url} blocked");
        }
        assert!(validate_url("http://[::ffff:93.184.216.34]/", false).is_ok());
        assert!(validate_url("http://[2606:2800:220:1:248:1893:25c8:1946]/", false).is_ok());
    }
}
