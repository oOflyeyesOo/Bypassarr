use std::env;
use std::time::Duration;

#[derive(Debug, Clone)]
pub struct Config {
    pub host: String,
    pub port: u16,
    pub headless: bool,
    pub http_probe_first: bool,
    pub clearance_replay: bool,
    pub http_probe_timeout: Duration,
    pub max_response_bytes: usize,
    pub allow_private_urls: bool,
    pub cookie_cache_ttl: Duration,
    pub response_cache_ttl: Duration,
    pub default_max_timeout_ms: u64,
}

impl Config {
    pub fn from_env() -> Self {
        let host = env::var("HOST").unwrap_or_else(|_| "0.0.0.0".to_string());
        let port = parse_env("PORT", 8191u16);
        let headless = parse_bool("HEADLESS", true);
        let http_probe_first = parse_bool("HTTP_PROBE_FIRST", false);
        let clearance_replay = parse_bool("CLEARANCE_REPLAY", true);
        let probe_secs = parse_env("HTTP_PROBE_TIMEOUT", 10u64).max(1);
        let max_response_bytes = parse_env("MAX_RESPONSE_CACHE_BODY_BYTES", 3 * 1024 * 1024usize);
        let allow_private_urls = parse_bool("ALLOW_PRIVATE_URLS", false);
        let cookie_cache_ttl = Duration::from_secs(parse_env("COOKIE_CACHE_TTL", 900u64));
        let response_cache_ttl = Duration::from_secs(parse_env("RESPONSE_CACHE_TTL", 30u64));
        let default_max_timeout_ms = parse_env("DEFAULT_MAX_TIMEOUT_MS", 60_000u64);

        Self {
            host,
            port,
            headless,
            http_probe_first,
            clearance_replay,
            http_probe_timeout: Duration::from_secs(probe_secs),
            max_response_bytes,
            allow_private_urls,
            cookie_cache_ttl,
            response_cache_ttl,
            default_max_timeout_ms,
        }
    }
}

fn parse_bool(key: &str, default: bool) -> bool {
    match env::var(key) {
        Ok(val) => matches!(val.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on"),
        Err(_) => default,
    }
}

fn parse_env<T: std::str::FromStr>(key: &str, default: T) -> T {
    env::var(key)
        .ok()
        .and_then(|v| v.trim().parse::<T>().ok())
        .unwrap_or(default)
}
