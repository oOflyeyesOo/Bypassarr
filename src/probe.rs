use crate::cache::{looks_like_challenge, looks_like_spa_shell, AppCaches};
use crate::config::Config;
use crate::dto::{ResponseCookie, Solution};
use crate::ssrf::validate_url_resolved;
use std::collections::HashMap;
use std::time::{Duration, Instant};
use url::Url;

pub struct ProbeOutcome {
    pub solution: Solution,
    /// True when cached clearance credentials were attached. Credentialed
    /// responses must never be placed in the anonymous response cache.
    pub used_clearance: bool,
}

fn remaining_budget(deadline: Instant) -> Option<Duration> {
    let now = Instant::now();
    if now >= deadline {
        return None;
    }
    let rem = deadline.saturating_duration_since(now);
    if rem < Duration::from_millis(1) {
        return None;
    }
    Some(rem)
}

/// Attempts a fast HTTP GET before touching Camoufox.
/// Tracks a single monotonic deadline across all redirect hops, revalidates
/// every redirect target against SSRF rules, strips Cookie on cross-origin
/// redirects, and rejects bodies exceeding `config.max_response_bytes`.
pub async fn probe_without_browser(
    client: &reqwest::Client,
    config: &Config,
    caches: &AppCaches,
    target_url: &str,
    default_ua: &str,
    max_timeout: Duration,
) -> Option<ProbeOutcome> {
    let budget = config.http_probe_timeout.min(max_timeout);
    let deadline = Instant::now() + budget;

    let initial_url = validate_url_resolved(target_url, config.allow_private_urls)
        .await
        .ok()?;
    let start_origin = AppCaches::origin_key(initial_url.as_str())?;

    let cached_clearance = if config.clearance_replay {
        caches.get_clearance(initial_url.as_str())
    } else {
        None
    };
    let used_clearance = cached_clearance.is_some();
    let ua = cached_clearance
        .as_ref()
        .map(|c| c.user_agent.as_str())
        .unwrap_or(default_ua);

    let mut current: Url = initial_url;
    let mut send_cookie = cached_clearance
        .as_ref()
        .map(|c| format!("cf_clearance={}", c.cf_clearance));

    for _ in 0..6 {
        let rem = remaining_budget(deadline)?;
        let mut req = client
            .get(current.clone())
            .header("User-Agent", ua)
            .header(
                "Accept",
                "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            )
            .timeout(rem);
        if let Some(cookie_hdr) = send_cookie.as_deref() {
            req = req.header("Cookie", cookie_hdr);
        }

        let mut resp = req.send().await.ok()?;
        let status = resp.status().as_u16();
        let headers = headers_to_map(resp.headers());

        if matches!(status, 301 | 302 | 303 | 307 | 308) {
            let loc = headers.get("location")?;
            let next_url = current.join(loc).ok()?;
            let next_url = validate_url_resolved(next_url.as_str(), config.allow_private_urls)
                .await
                .ok()?;
            if AppCaches::origin_key(next_url.as_str()).as_deref() != Some(start_origin.as_str()) {
                send_cookie = None;
            }
            current = next_url;
            continue;
        }

        let mut buf: Vec<u8> = Vec::new();
        while let Some(chunk) = resp.chunk().await.ok()? {
            remaining_budget(deadline)?;
            if buf.len().saturating_add(chunk.len()) > config.max_response_bytes {
                tracing::debug!(url = %current, "HTTP probe exceeded byte limit; falling back to browser");
                return None;
            }
            buf.extend_from_slice(&chunk);
        }

        let body = String::from_utf8_lossy(&buf).into_owned();
        if body.is_empty() || looks_like_challenge(status, &body, &headers) {
            if used_clearance {
                caches.invalidate_clearance(target_url);
            }
            return None;
        }
        if looks_like_spa_shell(&body, &headers) {
            // Clearance worked, but this HTML needs JS execution; preserve the cached cookie.
            tracing::debug!(url = %current, "HTTP probe detected SPA shell; falling back to browser");
            return None;
        }

        let cookies = parse_set_cookies(resp.headers(), current.host_str().unwrap_or(""));
        return Some(ProbeOutcome {
            solution: Solution {
                url: current.to_string(),
                status,
                headers,
                response: body,
                cookies,
                turnstile_token: None,
                user_agent: ua.to_string(),
            },
            used_clearance,
        });
    }

    None
}

fn headers_to_map(headers: &reqwest::header::HeaderMap) -> HashMap<String, String> {
    let mut map = HashMap::new();
    for (k, v) in headers {
        if let Ok(val) = v.to_str() {
            map.insert(k.as_str().to_ascii_lowercase(), val.to_string());
        }
    }
    map
}

fn parse_set_cookies(headers: &reqwest::header::HeaderMap, default_host: &str) -> Vec<ResponseCookie> {
    let mut out = Vec::new();
    for raw in headers.get_all(reqwest::header::SET_COOKIE) {
        let Ok(s) = raw.to_str() else { continue };
        let mut parts = s.split(';');
        let Some(first) = parts.next() else { continue };
        let Some((name, value)) = first.split_once('=') else { continue };
        let mut domain = default_host.to_string();
        let mut path = "/".to_string();
        let mut secure = false;
        let mut http_only = false;
        for attr in parts {
            let trimmed = attr.trim();
            let lower = trimmed.to_ascii_lowercase();
            if lower == "secure" {
                secure = true;
            } else if lower == "httponly" {
                http_only = true;
            } else if let Some(val) = trimmed.strip_prefix("Domain=").or_else(|| trimmed.strip_prefix("domain=")) {
                domain = val.trim().to_string();
            } else if let Some(val) = trimmed.strip_prefix("Path=").or_else(|| trimmed.strip_prefix("path=")) {
                path = val.trim().to_string();
            }
        }
        out.push(ResponseCookie {
            name: name.trim().to_string(),
            value: value.trim().to_string(),
            domain,
            path,
            expires: -1,
            http_only,
            secure,
            same_site: "None".to_string(),
        });
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn remaining_budget_rejects_expired_deadline() {
        let expired = Instant::now() - Duration::from_millis(50);
        assert!(remaining_budget(expired).is_none());
    }

    #[test]
    fn parses_basic_set_cookie_header() {
        let mut headers = reqwest::header::HeaderMap::new();
        headers.insert(
            reqwest::header::SET_COOKIE,
            "cf_clearance=abc123; Path=/; Secure; HttpOnly".parse().unwrap(),
        );
        let cookies = parse_set_cookies(&headers, "example.com");
        assert_eq!(cookies.len(), 1);
        assert_eq!(cookies[0].name, "cf_clearance");
        assert_eq!(cookies[0].value, "abc123");
        assert!(cookies[0].secure);
        assert!(cookies[0].http_only);
    }
}
