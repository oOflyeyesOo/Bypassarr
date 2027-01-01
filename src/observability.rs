use axum::http::HeaderMap;
use serde::Serialize;
use std::collections::VecDeque;
use std::fmt;
use std::fmt::Write as _;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Instant, SystemTime, UNIX_EPOCH};
use url::Url;

pub const DEFAULT_MAX_RECENT_ERRORS: usize = 64;
pub const PROMETHEUS_CONTENT_TYPE: &str = "text/plain; version=0.0.4; charset=utf-8";

/// Sanitized error record. Stores only timestamp, HTTP status code, and host
/// name — never query strings, paths, tokens, proxy credentials, or bodies.
#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct ErrorEntry {
    pub timestamp_ms: u128,
    pub status: u16,
    pub host: String,
}

#[derive(Debug, Clone, Serialize, Default)]
pub struct MetricsSnapshot {
    pub uptime_seconds: u64,
    pub requests_total: u64,
    pub requests_ok: u64,
    pub requests_error: u64,
    pub requests_timeout: u64,
    pub cache_hits: u64,
    pub cache_misses: u64,
    pub probe_hits: u64,
    pub browser_renders: u64,
    pub active_requests: u64,
    pub active_sessions: u64,
    pub warm_pool_size: u64,
    pub warm_pool_ready: u64,
    pub recent_errors: Vec<ErrorEntry>,
}

struct MetricsInner {
    started_at: Instant,
    requests_total: AtomicU64,
    requests_ok: AtomicU64,
    requests_error: AtomicU64,
    requests_timeout: AtomicU64,
    cache_hits: AtomicU64,
    cache_misses: AtomicU64,
    probe_hits: AtomicU64,
    browser_renders: AtomicU64,
    active_requests: AtomicU64,
    active_sessions: AtomicU64,
    warm_pool_size: AtomicU64,
    warm_pool_ready: AtomicU64,
    max_recent_errors: usize,
    recent_errors: Mutex<VecDeque<ErrorEntry>>,
}

/// Thread-safe runtime metrics collector with a bounded sanitized error ring buffer.
#[derive(Clone)]
pub struct Metrics {
    inner: Arc<MetricsInner>,
}

impl Default for Metrics {
    fn default() -> Self {
        Self::new()
    }
}

/// RAII guard keeping `active_requests` accurate even on early return or cancellation.
pub struct ActiveRequestGuard {
    inner: Arc<MetricsInner>,
}

impl Drop for ActiveRequestGuard {
    fn drop(&mut self) {
        let _ = self
            .inner
            .active_requests
            .try_update(Ordering::Relaxed, Ordering::Relaxed, |v| {
                Some(v.saturating_sub(1))
            });
    }
}

impl Metrics {
    pub fn new() -> Self {
        Self::with_error_cap(DEFAULT_MAX_RECENT_ERRORS)
    }

    pub fn with_error_cap(max_recent_errors: usize) -> Self {
        Self {
            inner: Arc::new(MetricsInner {
                started_at: Instant::now(),
                requests_total: AtomicU64::new(0),
                requests_ok: AtomicU64::new(0),
                requests_error: AtomicU64::new(0),
                requests_timeout: AtomicU64::new(0),
                cache_hits: AtomicU64::new(0),
                cache_misses: AtomicU64::new(0),
                probe_hits: AtomicU64::new(0),
                browser_renders: AtomicU64::new(0),
                active_requests: AtomicU64::new(0),
                active_sessions: AtomicU64::new(0),
                warm_pool_size: AtomicU64::new(0),
                warm_pool_ready: AtomicU64::new(0),
                max_recent_errors,
                recent_errors: Mutex::new(VecDeque::new()),
            }),
        }
    }

    pub fn track_request(&self) -> ActiveRequestGuard {
        self.inner.requests_total.fetch_add(1, Ordering::Relaxed);
        self.inner.active_requests.fetch_add(1, Ordering::Relaxed);
        ActiveRequestGuard {
            inner: Arc::clone(&self.inner),
        }
    }

    pub fn record_ok(&self) {
        self.inner.requests_ok.fetch_add(1, Ordering::Relaxed);
    }

    pub fn record_error(&self, status: u16, url_or_host: &str) {
        self.inner.requests_error.fetch_add(1, Ordering::Relaxed);
        self.push_error(status, url_or_host);
    }

    pub fn record_timeout(&self, url_or_host: &str) {
        self.inner.requests_timeout.fetch_add(1, Ordering::Relaxed);
        self.inner.requests_error.fetch_add(1, Ordering::Relaxed);
        self.push_error(504, url_or_host);
    }

    pub fn record_cache_hit(&self) {
        self.inner.cache_hits.fetch_add(1, Ordering::Relaxed);
    }

    pub fn record_cache_miss(&self) {
        self.inner.cache_misses.fetch_add(1, Ordering::Relaxed);
    }

    pub fn record_probe_hit(&self) {
        self.inner.probe_hits.fetch_add(1, Ordering::Relaxed);
    }

    pub fn record_browser_render(&self) {
        self.inner.browser_renders.fetch_add(1, Ordering::Relaxed);
    }

    pub fn set_active_sessions(&self, count: u64) {
        self.inner.active_sessions.store(count, Ordering::Relaxed);
    }

    pub fn set_warm_pool(&self, size: u64, ready: u64) {
        self.inner.warm_pool_size.store(size, Ordering::Relaxed);
        self.inner.warm_pool_ready.store(ready, Ordering::Relaxed);
    }

    pub fn snapshot(&self) -> MetricsSnapshot {
        self.snapshot_with_pool(
            self.inner.active_sessions.load(Ordering::Relaxed),
            self.inner.warm_pool_size.load(Ordering::Relaxed),
            self.inner.warm_pool_ready.load(Ordering::Relaxed),
        )
    }

    pub fn snapshot_with_pool(
        &self,
        active_sessions: u64,
        warm_pool_size: u64,
        warm_pool_ready: u64,
    ) -> MetricsSnapshot {
        let recent_errors = self
            .inner
            .recent_errors
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .iter()
            .rev()
            .cloned()
            .collect();
        MetricsSnapshot {
            uptime_seconds: self.inner.started_at.elapsed().as_secs(),
            requests_total: self.inner.requests_total.load(Ordering::Relaxed),
            requests_ok: self.inner.requests_ok.load(Ordering::Relaxed),
            requests_error: self.inner.requests_error.load(Ordering::Relaxed),
            requests_timeout: self.inner.requests_timeout.load(Ordering::Relaxed),
            cache_hits: self.inner.cache_hits.load(Ordering::Relaxed),
            cache_misses: self.inner.cache_misses.load(Ordering::Relaxed),
            probe_hits: self.inner.probe_hits.load(Ordering::Relaxed),
            browser_renders: self.inner.browser_renders.load(Ordering::Relaxed),
            active_requests: self.inner.active_requests.load(Ordering::Relaxed),
            active_sessions,
            warm_pool_size,
            warm_pool_ready,
            recent_errors,
        }
    }

    fn push_error(&self, status: u16, url_or_host: &str) {
        if self.inner.max_recent_errors == 0 {
            return;
        }
        let entry = ErrorEntry {
            timestamp_ms: now_millis(),
            status,
            host: sanitize_host(url_or_host),
        };
        let mut buf = self
            .inner
            .recent_errors
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        while buf.len() >= self.inner.max_recent_errors {
            buf.pop_front();
        }
        buf.push_back(entry);
    }
}

/// Optional bearer / API-key authentication guard using constant-time comparison.
#[derive(Clone)]
pub struct AuthGuard {
    token: Option<Arc<Vec<u8>>>,
}

impl fmt::Debug for AuthGuard {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("AuthGuard")
            .field("enabled", &self.token.is_some())
            .finish()
    }
}

impl AuthGuard {
    /// Creates an auth guard. `None` or an empty token disables authentication.
    pub fn new(token: Option<String>) -> Self {
        let token = token
            .filter(|t| !t.is_empty())
            .map(|t| Arc::new(t.into_bytes()));
        Self { token }
    }

    pub fn is_enabled(&self) -> bool {
        self.token.is_some()
    }

    /// Validates `Authorization: Bearer <token>` or `X-API-Key: <token>`.
    pub fn check_headers(&self, headers: &HeaderMap) -> bool {
        let Some(expected) = self.token.as_deref() else {
            return true;
        };
        let auth_vals: Vec<&[u8]> = headers
            .get_all(axum::http::header::AUTHORIZATION)
            .iter()
            .map(|v| v.as_bytes())
            .collect();
        if !auth_vals.is_empty() {
            if auth_vals.len() != 1 {
                return false;
            }
            let raw = auth_vals[0];
            if raw.len() > 7 && raw[..7].eq_ignore_ascii_case(b"bearer ") {
                return constant_time_eq(&raw[7..], expected);
            }
            return false;
        }
        let key_vals: Vec<&[u8]> = headers
            .get_all("x-api-key")
            .iter()
            .map(|v| v.as_bytes())
            .collect();
        if key_vals.len() == 1 {
            return constant_time_eq(key_vals[0], expected);
        }
        false
    }
}

fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {
    let max_len = a.len().max(b.len());
    let mut diff: u8 = u8::from(a.len() != b.len());
    for i in 0..max_len {
        let ab = if i < a.len() { a[i] } else { 0 };
        let bb = if i < b.len() { b[i] } else { 0 };
        diff |= ab ^ bb;
    }
    std::hint::black_box(diff) == 0
}

/// Extracts only a sanitized lowercase host name (no scheme, credentials, path,
/// query string, or fragment). Unparseable or suspicious strings become `"invalid"`.
pub fn sanitize_host(raw: &str) -> String {
    if let Ok(parsed) = Url::parse(raw) {
        if let Some(host) = parsed.host_str() {
            let cleaned = clean_host(host);
            if !cleaned.is_empty() {
                return cleaned;
            }
        }
        return "invalid".to_owned();
    }
    if is_plain_hostname(raw) {
        return raw.to_ascii_lowercase();
    }
    "invalid".to_owned()
}

fn clean_host(host: &str) -> String {
    host.chars()
        .take(253)
        .filter(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '-' | ':' | '[' | ']'))
        .map(|c| c.to_ascii_lowercase())
        .collect()
}

fn is_plain_hostname(raw: &str) -> bool {
    !raw.is_empty()
        && raw.len() <= 253
        && !raw.starts_with('.')
        && !raw.ends_with('.')
        && raw
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'.' || b == b'-')
}

/// Escapes HTML text and attribute delimiters to prevent XSS.
pub fn escape_html(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    for ch in input.chars() {
        match ch {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            '\'' => out.push_str("&#39;"),
            _ => out.push(ch),
        }
    }
    out
}

pub fn stats_json(snapshot: &MetricsSnapshot) -> serde_json::Value {
    let total_lookups = snapshot.cache_hits.saturating_add(snapshot.cache_misses);
    let cache_hit_rate = if total_lookups == 0 {
        0.0
    } else {
        snapshot.cache_hits as f64 / total_lookups as f64
    };
    serde_json::json!({
        "uptimeSeconds": snapshot.uptime_seconds,
        "requestsTotal": snapshot.requests_total,
        "requestsOk": snapshot.requests_ok,
        "requestsError": snapshot.requests_error,
        "requestsTimeout": snapshot.requests_timeout,
        "cacheHits": snapshot.cache_hits,
        "cacheMisses": snapshot.cache_misses,
        "cacheHitRate": cache_hit_rate,
        "probeHits": snapshot.probe_hits,
        "browserRenders": snapshot.browser_renders,
        "activeRequests": snapshot.active_requests,
        "activeSessions": snapshot.active_sessions,
        "warmPoolSize": snapshot.warm_pool_size,
        "warmPoolReady": snapshot.warm_pool_ready,
        "recentErrors": snapshot.recent_errors,
    })
}

pub fn stats_html(snapshot: &MetricsSnapshot) -> String {
    let total_lookups = snapshot.cache_hits.saturating_add(snapshot.cache_misses);
    let hit_pct = if total_lookups == 0 {
        0.0
    } else {
        (snapshot.cache_hits as f64 / total_lookups as f64) * 100.0
    };

    let mut rows = String::new();
    if snapshot.recent_errors.is_empty() {
        rows.push_str(
            "<tr><td colspan=\"3\" class=\"empty\">No recent errors</td></tr>",
        );
    } else {
        for err in &snapshot.recent_errors {
            let ts = escape_html(&format_utc_millis(err.timestamp_ms));
            let host = escape_html(&err.host);
            let _ = write!(
                rows,
                "<tr><td class=\"mono\">{ts}</td><td class=\"mono status\">{}</td><td class=\"mono\">{host}</td></tr>",
                err.status
            );
        }
    }

    format!(
        r#"<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Bypassarr-rs Stats</title>
<style>
:root {{
  --bg: #f6f7f9;
  --card: #ffffff;
  --text: #111827;
  --muted: #6b7280;
  --border: #e5e7eb;
  --accent: #2563eb;
  --err: #b91c1c;
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    --bg: #0f172a;
    --card: #1e293b;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --border: #334155;
    --accent: #60a5fa;
    --err: #f87171;
  }}
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  padding: 2rem 1rem;
  font-family: ui-sans-serif, system-ui, -apple-system, sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.5;
}}
main {{ max-width: 960px; margin: 0 auto; }}
header {{
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: baseline;
  gap: 0.5rem;
  margin-bottom: 1.5rem;
}}
h1 {{ margin: 0; font-size: 1.5rem; }}
h2 {{ margin: 2rem 0 0.75rem; font-size: 1.1rem; }}
.muted {{ color: var(--muted); font-size: 0.9rem; }}
.grid {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: 0.75rem;
}}
.card {{
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 1rem;
}}
.label {{ color: var(--muted); font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.04em; }}
.value {{ font-size: 1.6rem; font-weight: 600; margin-top: 0.25rem; font-variant-numeric: tabular-nums; }}
table {{
  width: 100%;
  border-collapse: collapse;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 10px;
  overflow: hidden;
}}
th, td {{ text-align: left; padding: 0.65rem 0.9rem; border-bottom: 1px solid var(--border); font-size: 0.9rem; }}
th {{ color: var(--muted); font-weight: 600; }}
tr:last-child td {{ border-bottom: none; }}
.mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.85rem; }}
.status {{ color: var(--err); font-weight: 600; }}
.empty {{ color: var(--muted); text-align: center; }}
</style>
</head>
<body>
<main>
<header>
  <h1>Bypassarr-rs Chrome</h1>
  <span class="muted">Uptime: {uptime}s</span>
</header>
<section class="grid">
  <div class="card"><div class="label">Total Requests</div><div class="value">{total}</div></div>
  <div class="card"><div class="label">OK</div><div class="value">{ok}</div></div>
  <div class="card"><div class="label">Errors</div><div class="value">{errors}</div></div>
  <div class="card"><div class="label">Timeouts</div><div class="value">{timeouts}</div></div>
  <div class="card"><div class="label">Cache Hits</div><div class="value">{cache_hits}</div></div>
  <div class="card"><div class="label">Cache Misses</div><div class="value">{cache_misses}</div></div>
  <div class="card"><div class="label">Cache Hit Rate</div><div class="value">{hit_pct:.1}%</div></div>
  <div class="card"><div class="label">Probe Hits</div><div class="value">{probe_hits}</div></div>
  <div class="card"><div class="label">Browser Renders</div><div class="value">{browser_renders}</div></div>
  <div class="card"><div class="label">Active Requests</div><div class="value">{active_requests}</div></div>
  <div class="card"><div class="label">Active Sessions</div><div class="value">{active_sessions}</div></div>
  <div class="card"><div class="label">Warm Pool</div><div class="value">{warm_ready}/{warm_size}</div></div>
</section>
<h2>Recent Errors</h2>
<table>
  <thead><tr><th>Timestamp (UTC)</th><th>Status</th><th>Host</th></tr></thead>
  <tbody>{rows}</tbody>
</table>
</main>
</body>
</html>
"#,
        uptime = snapshot.uptime_seconds,
        total = snapshot.requests_total,
        ok = snapshot.requests_ok,
        errors = snapshot.requests_error,
        timeouts = snapshot.requests_timeout,
        cache_hits = snapshot.cache_hits,
        cache_misses = snapshot.cache_misses,
        hit_pct = hit_pct,
        probe_hits = snapshot.probe_hits,
        browser_renders = snapshot.browser_renders,
        active_requests = snapshot.active_requests,
        active_sessions = snapshot.active_sessions,
        warm_ready = snapshot.warm_pool_ready,
        warm_size = snapshot.warm_pool_size,
        rows = rows,
    )
}

/// Formats runtime metrics in Prometheus text exposition format 0.0.4.
pub fn prometheus_text(snapshot: &MetricsSnapshot) -> String {
    let mut out = String::with_capacity(1024);
    write_prom_metric(
        &mut out,
        "bypassarr_uptime_seconds",
        "gauge",
        "Process uptime in seconds.",
        snapshot.uptime_seconds,
    );
    write_prom_metric(
        &mut out,
        "bypassarr_requests_total",
        "counter",
        "Total /v1 requests received.",
        snapshot.requests_total,
    );
    write_prom_metric(
        &mut out,
        "bypassarr_requests_ok_total",
        "counter",
        "Total successful /v1 requests.",
        snapshot.requests_ok,
    );
    write_prom_metric(
        &mut out,
        "bypassarr_requests_error_total",
        "counter",
        "Total failed /v1 requests.",
        snapshot.requests_error,
    );
    write_prom_metric(
        &mut out,
        "bypassarr_requests_timeout_total",
        "counter",
        "Total timed-out /v1 requests.",
        snapshot.requests_timeout,
    );
    write_prom_metric(
        &mut out,
        "bypassarr_cache_hits_total",
        "counter",
        "Total response cache hits.",
        snapshot.cache_hits,
    );
    write_prom_metric(
        &mut out,
        "bypassarr_cache_misses_total",
        "counter",
        "Total response cache misses.",
        snapshot.cache_misses,
    );
    write_prom_metric(
        &mut out,
        "bypassarr_probe_hits_total",
        "counter",
        "Total requests satisfied by the plain HTTP probe.",
        snapshot.probe_hits,
    );
    write_prom_metric(
        &mut out,
        "bypassarr_browser_renders_total",
        "counter",
        "Total requests rendered with Chrome.",
        snapshot.browser_renders,
    );
    write_prom_metric(
        &mut out,
        "bypassarr_active_requests",
        "gauge",
        "In-flight /v1 requests.",
        snapshot.active_requests,
    );
    write_prom_metric(
        &mut out,
        "bypassarr_active_sessions",
        "gauge",
        "Active persistent browser sessions.",
        snapshot.active_sessions,
    );
    write_prom_metric(
        &mut out,
        "bypassarr_warm_pool_size",
        "gauge",
        "Configured or current warm browser pool capacity.",
        snapshot.warm_pool_size,
    );
    write_prom_metric(
        &mut out,
        "bypassarr_warm_pool_ready",
        "gauge",
        "Idle ready browsers in the warm pool.",
        snapshot.warm_pool_ready,
    );
    write_prom_metric(
        &mut out,
        "bypassarr_recent_errors",
        "gauge",
        "Count of sanitized errors currently retained in the ring buffer.",
        snapshot.recent_errors.len() as u64,
    );
    out
}

fn write_prom_metric(out: &mut String, name: &str, kind: &str, help: &str, value: u64) {
    let _ = writeln!(out, "# HELP {name} {help}");
    let _ = writeln!(out, "# TYPE {name} {kind}");
    let _ = writeln!(out, "{name} {value}");
}

fn now_millis() -> u128 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0)
}

fn format_utc_millis(ms: u128) -> String {
    let secs = (ms / 1000) as i64;
    let days = secs.div_euclid(86_400);
    let secs_of_day = secs.rem_euclid(86_400);
    let hour = secs_of_day / 3600;
    let minute = (secs_of_day % 3600) / 60;
    let second = secs_of_day % 60;
    let (year, month, day) = civil_from_days(days);
    format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}Z")
}

// Howard Hinnant's civil_from_days algorithm (days since 1970-01-01).
fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = y + i64::from(m <= 2);
    (y, m as u32, d as u32)
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::http::HeaderValue;

    #[test]
    fn auth_guard_checks_bearer_and_api_key_constant_time() {
        let disabled = AuthGuard::new(Some(String::new()));
        assert!(!disabled.is_enabled());
        assert!(disabled.check_headers(&HeaderMap::new()));

        let guard = AuthGuard::new(Some("s3cr3t-token".to_owned()));
        assert!(guard.is_enabled());
        assert!(!guard.check_headers(&HeaderMap::new()));

        let mut h = HeaderMap::new();
        h.insert(
            axum::http::header::AUTHORIZATION,
            HeaderValue::from_static("Bearer s3cr3t-token"),
        );
        assert!(guard.check_headers(&h));

        let mut h_bad = HeaderMap::new();
        h_bad.insert(
            axum::http::header::AUTHORIZATION,
            HeaderValue::from_static("Bearer wrong"),
        );
        assert!(!guard.check_headers(&h_bad));

        // Bogus Authorization must not fall through to valid X-API-Key.
        h_bad.insert("x-api-key", HeaderValue::from_static("s3cr3t-token"));
        assert!(!guard.check_headers(&h_bad));

        let mut h_key = HeaderMap::new();
        h_key.insert("x-api-key", HeaderValue::from_static("s3cr3t-token"));
        assert!(guard.check_headers(&h_key));

        let mut h_case = HeaderMap::new();
        h_case.insert(
            axum::http::header::AUTHORIZATION,
            HeaderValue::from_static("bearer s3cr3t-token"),
        );
        assert!(guard.check_headers(&h_case));

        assert!(constant_time_eq(b"abc", b"abc"));
        assert!(!constant_time_eq(b"abc", b"abd"));
        assert!(!constant_time_eq(b"abc", b"abcd"));
        assert!(!format!("{guard:?}").contains("s3cr3t-token"));
    }

    #[test]
    fn error_ring_buffer_sanitizes_and_caps() {
        let metrics = Metrics::with_error_cap(2);
        metrics.record_error(500, "https://user:pass@Example.COM:8443/path?token=secret#frag");
        metrics.record_error(502, "not-a-url?api_key=leak");
        metrics.record_timeout("https://third.example/secret?x=1");

        let snap = metrics.snapshot();
        assert_eq!(snap.requests_error, 3);
        assert_eq!(snap.requests_timeout, 1);
        assert_eq!(snap.recent_errors.len(), 2);
        // Newest-first order; oldest (500) evicted.
        assert_eq!(snap.recent_errors[0].status, 504);
        assert_eq!(snap.recent_errors[0].host, "third.example");
        assert_eq!(snap.recent_errors[1].status, 502);
        assert_eq!(snap.recent_errors[1].host, "invalid");
        assert!(!serde_json::to_string(&snap).unwrap().contains("leak"));
        assert!(!serde_json::to_string(&snap).unwrap().contains("pass"));
    }

    #[test]
    fn active_request_guard_decrements_on_drop() {
        let metrics = Metrics::new();
        let g1 = metrics.track_request();
        let g2 = metrics.track_request();
        assert_eq!(metrics.snapshot().active_requests, 2);
        assert_eq!(metrics.snapshot().requests_total, 2);
        drop(g1);
        assert_eq!(metrics.snapshot().active_requests, 1);
        drop(g2);
        assert_eq!(metrics.snapshot().active_requests, 0);
        assert_eq!(metrics.snapshot().requests_total, 2);
    }

    #[test]
    fn stats_html_escapes_dynamic_strings() {
        assert_eq!(
            escape_html("<script>alert(\"x\" & 'y')</script>"),
            "&lt;script&gt;alert(&quot;x&quot; &amp; &#39;y&#39;)&lt;/script&gt;"
        );
        let snap = MetricsSnapshot {
            recent_errors: vec![ErrorEntry {
                timestamp_ms: 0,
                status: 502,
                host: "<img src=x onerror=alert(1)>".to_owned(),
            }],
            ..Default::default()
        };
        let html = stats_html(&snap);
        assert!(html.contains("&lt;img src=x onerror=alert(1)&gt;"));
        assert!(!html.contains("<img src=x"));
        assert!(html.contains("1970-01-01T00:00:00Z"));
        assert!(html.contains("prefers-color-scheme: dark"));
    }

    #[test]
    fn prometheus_text_matches_exposition_format() {
        let snap = MetricsSnapshot {
            uptime_seconds: 12,
            requests_total: 10,
            requests_ok: 7,
            requests_error: 3,
            requests_timeout: 1,
            cache_hits: 4,
            cache_misses: 6,
            probe_hits: 2,
            browser_renders: 5,
            active_requests: 1,
            active_sessions: 2,
            warm_pool_size: 3,
            warm_pool_ready: 2,
            recent_errors: vec![ErrorEntry {
                timestamp_ms: 1_700_000_000_000,
                status: 502,
                host: "example.com".to_owned(),
            }],
        };
        let text = prometheus_text(&snap);
        assert!(text.ends_with('\n'));
        for expected in [
            "# HELP bypassarr_requests_total ",
            "# TYPE bypassarr_requests_total counter\nbypassarr_requests_total 10\n",
            "# TYPE bypassarr_cache_hits_total counter\nbypassarr_cache_hits_total 4\n",
            "# TYPE bypassarr_warm_pool_ready gauge\nbypassarr_warm_pool_ready 2\n",
            "# TYPE bypassarr_recent_errors gauge\nbypassarr_recent_errors 1\n",
        ] {
            assert!(text.contains(expected), "missing {expected}");
        }
        assert_eq!(format_utc_millis(1_700_000_000_000), "2023-11-14T22:13:20Z");
    }
}
