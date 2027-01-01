use std::net::IpAddr;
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
    let host = parsed.host_str().ok_or(SsrfError::MissingHost)?;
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
    let host = parsed.host_str().ok_or(SsrfError::MissingHost)?;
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
                // IPv4-mapped IPv6
                || v6.to_ipv4_mapped().is_some_and(|v4| is_blocked_ip(IpAddr::V4(v4)))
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
}
