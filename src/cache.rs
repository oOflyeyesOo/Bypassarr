use crate::dto::Solution;
use dashmap::DashMap;
use std::collections::HashMap;
use std::time::{Duration, Instant};
use url::Url;

const CHALLENGE_MARKERS: &[&str] = &[
    "just a moment",
    "challenge-platform",
    "cf-challenge",
    "_cf_chl_opt",
    "checking your browser",
    "attention required",
    "cf-error-details",
    "ddos-guard",
];

const SPA_ROOT_MARKERS: &[&str] = &[
    "id=\"root\"",
    "id='root'",
    "id=\"app\"",
    "id='app'",
    "id=\"__next\"",
    "id='__next'",
    "id=\"__nuxt\"",
    "id='__nuxt'",
    "<app-root",
    "data-reactroot",
];

#[derive(Clone, Debug)]
pub struct CachedClearance {
    pub cf_clearance: String,
    pub user_agent: String,
    pub expires_at: Instant,
}

#[derive(Clone, Debug)]
pub struct CachedResponse {
    pub solution: Solution,
    pub expires_at: Instant,
}

pub struct AppCaches {
    clearances: DashMap<String, CachedClearance>,
    responses: DashMap<String, CachedResponse>,
    cookie_ttl: Duration,
    response_ttl: Duration,
}

impl AppCaches {
    pub fn new(cookie_ttl: Duration, response_ttl: Duration) -> Self {
        Self {
            clearances: DashMap::new(),
            responses: DashMap::new(),
            cookie_ttl,
            response_ttl,
        }
    }

    pub fn origin_key(raw_url: &str) -> Option<String> {
        let parsed = Url::parse(raw_url).ok()?;
        let scheme = parsed.scheme();
        let host = parsed.host_str()?;
        match parsed.port() {
            Some(port) => Some(format!("{scheme}://{host}:{port}")),
            None => Some(format!("{scheme}://{host}")),
        }
    }

    pub fn get_clearance(&self, raw_url: &str) -> Option<CachedClearance> {
        let key = Self::origin_key(raw_url)?;
        let entry = self.clearances.get(&key)?;
        if Instant::now() >= entry.expires_at {
            drop(entry);
            self.clearances.remove(&key);
            return None;
        }
        Some(entry.clone())
    }

    pub fn set_clearance(&self, raw_url: &str, cf_clearance: String, user_agent: String) {
        if let Some(key) = Self::origin_key(raw_url) {
            self.clearances.insert(
                key,
                CachedClearance {
                    cf_clearance,
                    user_agent,
                    expires_at: Instant::now() + self.cookie_ttl,
                },
            );
        }
    }

    pub fn invalidate_clearance(&self, raw_url: &str) {
        if let Some(key) = Self::origin_key(raw_url) {
            self.clearances.remove(&key);
        }
    }

    pub fn get_response(&self, url: &str) -> Option<Solution> {
        let entry = self.responses.get(url)?;
        if Instant::now() >= entry.expires_at {
            drop(entry);
            self.responses.remove(url);
            return None;
        }
        Some(entry.solution.clone())
    }

    pub fn set_response(&self, url: String, solution: Solution) {
        self.responses.insert(
            url,
            CachedResponse {
                solution,
                expires_at: Instant::now() + self.response_ttl,
            },
        );
    }
}

/// Returns true when the response status, headers, or body indicate an anti-bot challenge or error page.
pub fn looks_like_challenge(status: u16, body: &str, headers: &HashMap<String, String>) -> bool {
    if !(200..300).contains(&status) {
        return true;
    }
    if headers
        .get("cf-mitigated")
        .is_some_and(|v| v.to_ascii_lowercase().contains("challenge"))
    {
        return true;
    }
    let sample_end = body.len().min(65_536);
    let sample = body[..sample_end].to_ascii_lowercase();
    CHALLENGE_MARKERS.iter().any(|marker| sample.contains(marker))
}

/// Returns true when an HTML response looks like an unrendered JS/SPA shell.
/// Non-HTML responses (JSON/XML/RSS) are never treated as SPA shells.
pub fn looks_like_spa_shell(body: &str, headers: &HashMap<String, String>) -> bool {
    if let Some(ctype) = headers.get("content-type") {
        let lower_ctype = ctype.to_ascii_lowercase();
        if !lower_ctype.is_empty() && !lower_ctype.contains("html") {
            return false;
        }
    }
    let sample_end = body.len().min(200_000);
    let sample = body[..sample_end].to_ascii_lowercase();
    if !sample.contains("<script") {
        return false;
    }
    if sample.contains("you need to enable javascript to run this app") {
        return true;
    }
    if !SPA_ROOT_MARKERS.iter().any(|m| sample.contains(m)) {
        return false;
    }
    let body_slice = extract_body_inner(&sample);
    let visible = strip_tags_and_scripts(body_slice);
    visible.split_whitespace().collect::<Vec<_>>().join(" ").len() < 150
}

fn extract_body_inner(lower_html: &str) -> &str {
    let Some(start_tag) = lower_html.find("<body") else {
        return lower_html;
    };
    let Some(after_open) = lower_html[start_tag..].find('>') else {
        return lower_html;
    };
    let content_start = start_tag + after_open + 1;
    let content_end = lower_html[content_start..]
        .find("</body>")
        .map(|idx| content_start + idx)
        .unwrap_or(lower_html.len());
    &lower_html[content_start..content_end]
}

fn strip_tags_and_scripts(input: &str) -> String {
    let mut cleaned = input.to_string();
    for tag in ["script", "style", "noscript"] {
        let open = format!("<{tag}");
        let close = format!("</{tag}>");
        while let Some(start) = cleaned.find(&open) {
            let end = cleaned[start..]
                .find(&close)
                .map(|i| start + i + close.len())
                .unwrap_or(cleaned.len());
            cleaned.replace_range(start..end, " ");
        }
    }
    let mut out = String::with_capacity(cleaned.len());
    let mut in_tag = false;
    for ch in cleaned.chars() {
        match ch {
            '<' => in_tag = true,
            '>' => {
                in_tag = false;
                out.push(' ');
            }
            _ if !in_tag => out.push(ch),
            _ => {}
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn plain_page_is_not_challenge() {
        let headers = HashMap::new();
        assert!(!looks_like_challenge(200, "<html><body>hello</body></html>", &headers));
    }

    #[test]
    fn challenge_marker_and_non_2xx_are_challenges() {
        let headers = HashMap::new();
        assert!(looks_like_challenge(200, "<title>Just a moment...</title>", &headers));
        assert!(looks_like_challenge(403, "denied", &headers));
        assert!(looks_like_challenge(522, "origin timeout", &headers));
    }

    #[test]
    fn detects_empty_spa_root_shell() {
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/html; charset=utf-8".to_string());
        let html = "<html><body><div id=\"root\"></div><script src=\"/app.js\"></script></body></html>";
        assert!(looks_like_spa_shell(html, &headers));
    }

    #[test]
    fn ignores_xml_for_spa_detection() {
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "application/xml".to_string());
        let xml = "<rss><script>x</script><div id=\"root\"></div></rss>";
        assert!(!looks_like_spa_shell(xml, &headers));
    }

    #[test]
    fn rendered_spa_with_text_is_not_shell() {
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/html".to_string());
        let text = "rendered ".repeat(35);
        let html = format!("<html><body><div id=\"root\"><p>{text}</p></div><script src=\"/app.js\"></script></body></html>");
        assert!(!looks_like_spa_shell(&html, &headers));
    }
}
