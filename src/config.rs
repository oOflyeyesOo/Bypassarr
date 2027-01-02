use crate::{
    captcha::{CaptchaConfig, CaptchaSolverKind},
    dto::ProxyConfig,
    ssrf,
};
use anyhow::{anyhow, bail, ensure, Result};
use std::{env, fmt};
use url::Url;

pub const DEFAULT_MAX_RESPONSE_BYTES: usize = 3_145_728;
pub const MAX_ALLOWED_RESPONSE_BYTES: usize = 8_388_608;
/// Default aggregate cap for retained anonymous GET response bodies: 64 MiB.
pub const DEFAULT_MAX_RESPONSE_CACHE_TOTAL_BYTES: usize = 67_108_864;
pub const DEFAULT_HTTP_PROBE_TIMEOUT: u64 = 15;
pub const MAX_HTTP_PROBE_TIMEOUT: u64 = 120;

#[derive(Clone)]
pub struct Config {
    pub host: String,
    pub port: u16,
    pub render_origins: Vec<String>,
    pub allow_all_origins: bool,
    pub allow_private_urls: bool,
    pub ignore_certificate_errors: bool,
    pub chrome_bin: Option<String>,
    pub chrome_no_sandbox: bool,
    pub chrome_background_ui: bool,
    pub chrome_spare_renderer: bool,
    pub chrome_timings: bool,
    pub chrome_prewarm: bool,
    pub disable_media: bool,
    pub headless: bool,
    pub max_response_bytes: usize,
    pub probe_max_body_bytes: usize,
    pub max_concurrent_solves: usize,
    pub warm_pool_size: usize,
    pub warm_pool_recycle_uses: u64,
    pub warm_pool_recycle_seconds: u64,
    pub warm_pool_idle_timeout: u64,
    pub max_sessions: usize,
    pub session_idle_ttl_seconds: u64,
    pub api_token: Option<String>,
    pub http_probe_first: bool,
    pub http_probe_timeout: u64,
    pub response_cache_ttl: u64,
    pub max_response_cache_entries: usize,
    pub max_response_cache_body_bytes: usize,
    pub max_response_cache_total_bytes: usize,
    pub proxy_url: Option<String>,
    pub proxy_username: Option<String>,
    pub proxy_password: Option<String>,
    pub prometheus_enabled: bool,
    pub prometheus_host: String,
    pub prometheus_port: u16,
    pub log_level: String,
    pub captcha: CaptchaConfig,
    pub turnstile_cache_ttl: u64,
    pub turnstile_cache_max_entries: usize,
    pub solve_wait_secs: u64,
}

impl fmt::Debug for Config {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Config")
            .field("host", &self.host)
            .field("port", &self.port)
            .field("render_origins", &self.render_origins)
            .field("allow_all_origins", &self.allow_all_origins)
            .field("allow_private_urls", &self.allow_private_urls)
            .field("ignore_certificate_errors", &self.ignore_certificate_errors)
            .field("chrome_bin", &self.chrome_bin)
            .field("chrome_no_sandbox", &self.chrome_no_sandbox)
            .field("chrome_background_ui", &self.chrome_background_ui)
            .field("chrome_spare_renderer", &self.chrome_spare_renderer)
            .field("chrome_timings", &self.chrome_timings)
            .field("chrome_prewarm", &self.chrome_prewarm)
            .field("disable_media", &self.disable_media)
            .field("headless", &self.headless)
            .field("max_response_bytes", &self.max_response_bytes)
            .field("probe_max_body_bytes", &self.probe_max_body_bytes)
            .field("max_concurrent_solves", &self.max_concurrent_solves)
            .field("warm_pool_size", &self.warm_pool_size)
            .field("warm_pool_recycle_uses", &self.warm_pool_recycle_uses)
            .field("warm_pool_recycle_seconds", &self.warm_pool_recycle_seconds)
            .field("warm_pool_idle_timeout", &self.warm_pool_idle_timeout)
            .field("max_sessions", &self.max_sessions)
            .field("session_idle_ttl_seconds", &self.session_idle_ttl_seconds)
            .field("api_token", &self.api_token.as_ref().map(|_| "[REDACTED]"))
            .field("http_probe_first", &self.http_probe_first)
            .field("http_probe_timeout", &self.http_probe_timeout)
            .field("response_cache_ttl", &self.response_cache_ttl)
            .field(
                "max_response_cache_entries",
                &self.max_response_cache_entries,
            )
            .field(
                "max_response_cache_body_bytes",
                &self.max_response_cache_body_bytes,
            )
            .field(
                "max_response_cache_total_bytes",
                &self.max_response_cache_total_bytes,
            )
            .field(
                "proxy_url",
                &self.proxy_url.as_deref().map(redact_url_userinfo),
            )
            .field(
                "proxy_username",
                &self.proxy_username.as_ref().map(|_| "[REDACTED]"),
            )
            .field(
                "proxy_password",
                &self.proxy_password.as_ref().map(|_| "[REDACTED]"),
            )
            .field("prometheus_enabled", &self.prometheus_enabled)
            .field("prometheus_host", &self.prometheus_host)
            .field("prometheus_port", &self.prometheus_port)
            .field("log_level", &self.log_level)
            .field("captcha", &self.captcha)
            .field("turnstile_cache_ttl", &self.turnstile_cache_ttl)
            .field(
                "turnstile_cache_max_entries",
                &self.turnstile_cache_max_entries,
            )
            .field("solve_wait_secs", &self.solve_wait_secs)
            .finish()
    }
}

impl Config {
    pub fn from_env() -> Result<Self> {
        Self::from_lookup(|key| env::var(key).ok())
    }

    pub fn default_proxy(&self) -> Option<ProxyConfig> {
        self.proxy_url.as_ref().map(|url| ProxyConfig {
            url: url.clone(),
            username: self.proxy_username.clone(),
            password: self.proxy_password.clone(),
        })
    }

    fn from_lookup<F>(get: F) -> Result<Self>
    where
        F: Fn(&str) -> Option<String>,
    {
        let host = parse_string(&get, "HOST", "0.0.0.0");
        let port = parse_num::<u16>(&get, "PORT", 8191)?;

        let allow_all_origins = parse_bool(&get, "ALLOW_ALL_ORIGINS", false)?;
        let render_origins = get("RENDER_ORIGINS")
            .unwrap_or_default()
            .split(',')
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(parse_origin)
            .collect::<Result<Vec<_>>>()?;
        if render_origins.is_empty() && !allow_all_origins {
            bail!(
                "Set RENDER_ORIGINS to trusted, comma-separated HTTP(S) origins (or set ALLOW_ALL_ORIGINS=true)"
            );
        }

        let allow_private_urls = parse_bool(&get, "ALLOW_PRIVATE_URLS", false)?;
        let ignore_certificate_errors = parse_bool(&get, "IGNORE_CERTIFICATE_ERRORS", false)?;

        let chrome_bin = parse_opt_trimmed(&get, "CHROME_BIN");
        let chrome_no_sandbox = parse_bool(&get, "CHROME_NO_SANDBOX", false)?;
        let chrome_background_ui = parse_bool(&get, "CHROME_BACKGROUND_UI", false)?;
        let chrome_spare_renderer = parse_bool(&get, "CHROME_SPARE_RENDERER", false)?;
        let chrome_timings = parse_bool(&get, "CHROME_TIMINGS", false)?;
        let chrome_prewarm = parse_bool(&get, "CHROME_PREWARM", false)?;
        let disable_media = parse_bool(&get, "DISABLE_MEDIA", false)?;
        let headless = parse_bool(&get, "HEADLESS", true)?;

        let max_response_bytes =
            parse_num::<usize>(&get, "MAX_RESPONSE_BYTES", DEFAULT_MAX_RESPONSE_BYTES)?;
        ensure!(
            (1..=MAX_ALLOWED_RESPONSE_BYTES).contains(&max_response_bytes),
            "MAX_RESPONSE_BYTES must be 1..={MAX_ALLOWED_RESPONSE_BYTES}"
        );
        let probe_max_body_bytes =
            parse_num::<usize>(&get, "PROBE_MAX_BODY_BYTES", max_response_bytes)?;
        ensure!(
            (1..=MAX_ALLOWED_RESPONSE_BYTES).contains(&probe_max_body_bytes),
            "PROBE_MAX_BODY_BYTES must be 1..={MAX_ALLOWED_RESPONSE_BYTES}"
        );

        let max_concurrent_solves = parse_num::<usize>(&get, "MAX_CONCURRENT_SOLVES", 1)?;
        ensure!(
            max_concurrent_solves >= 1,
            "MAX_CONCURRENT_SOLVES must be >= 1"
        );
        let warm_pool_size = parse_num::<usize>(&get, "WARM_POOL_SIZE", 1)?;
        ensure!(warm_pool_size >= 1, "WARM_POOL_SIZE must be >= 1");
        let warm_pool_recycle_uses = parse_num::<u64>(&get, "WARM_POOL_RECYCLE_USES", 0)?;
        let warm_pool_recycle_seconds = parse_num::<u64>(&get, "WARM_POOL_RECYCLE_SECONDS", 0)?;
        let warm_pool_idle_timeout = parse_num::<u64>(&get, "WARM_POOL_IDLE_TIMEOUT", 0)?;

        let max_sessions = parse_num::<usize>(&get, "MAX_SESSIONS", 8)?;
        let session_idle_ttl_seconds = parse_num::<u64>(&get, "SESSION_IDLE_TTL_SECONDS", 1800)?;

        let api_token = parse_opt_trimmed(&get, "BYPASSARR_API_TOKEN");

        let http_probe_first = parse_bool(&get, "HTTP_PROBE_FIRST", false)?;
        let http_probe_timeout =
            parse_num::<u64>(&get, "HTTP_PROBE_TIMEOUT", DEFAULT_HTTP_PROBE_TIMEOUT)?;
        ensure!(
            (1..=MAX_HTTP_PROBE_TIMEOUT).contains(&http_probe_timeout),
            "HTTP_PROBE_TIMEOUT must be 1..={MAX_HTTP_PROBE_TIMEOUT}"
        );

        let response_cache_ttl = parse_num::<u64>(&get, "RESPONSE_CACHE_TTL", 300)?;
        let max_response_cache_entries =
            parse_num::<usize>(&get, "MAX_RESPONSE_CACHE_ENTRIES", 256)?;
        let max_response_cache_body_bytes = parse_num::<usize>(
            &get,
            "MAX_RESPONSE_CACHE_BODY_BYTES",
            DEFAULT_MAX_RESPONSE_BYTES,
        )?;
        // Zero is accepted and disables the response cache; no upper bound is
        // imposed beyond the platform's `usize` parsing.
        let max_response_cache_total_bytes = parse_num::<usize>(
            &get,
            "MAX_RESPONSE_CACHE_TOTAL_BYTES",
            DEFAULT_MAX_RESPONSE_CACHE_TOTAL_BYTES,
        )?;

        let proxy_url = parse_opt_trimmed(&get, "PROXY_URL");
        if let Some(ref raw_proxy) = proxy_url {
            validate_proxy_url(raw_proxy)?;
        }
        let proxy_username = parse_opt_nonempty(&get, "PROXY_USERNAME");
        let proxy_password = parse_opt_nonempty(&get, "PROXY_PASSWORD");

        let prometheus_enabled = parse_bool(&get, "PROMETHEUS_ENABLED", false)?;
        let prometheus_host = parse_string(&get, "PROMETHEUS_HOST", "127.0.0.1");
        let prometheus_port = parse_num::<u16>(&get, "PROMETHEUS_PORT", 8192)?;

        let log_level = parse_string(&get, "LOG_LEVEL", "info").to_ascii_lowercase();
        ensure!(
            crate::logging::level_filter(&log_level).is_some(),
            "Invalid LOG_LEVEL: {log_level:?} (expected error, warn, info, debug, or trace)"
        );
        let captcha_solver = CaptchaSolverKind::parse(
            &get("CAPTCHA_SOLVER").unwrap_or_else(|| "none".to_owned()),
        )?;
        let captcha_api_key = parse_opt_trimmed(&get, "CAPTCHA_API_KEY");
        let captcha_api_url = parse_opt_trimmed(&get, "CAPTCHA_API_URL");
        let captcha = CaptchaConfig::from_values(captcha_solver, captcha_api_key, captcha_api_url);
        let turnstile_cache_ttl = parse_num::<u64>(&get, "TURNSTILE_CACHE_TTL", 240)?;
        let turnstile_cache_max_entries =
            parse_num::<usize>(&get, "TURNSTILE_CACHE_MAX_ENTRIES", 256)?;
        let solve_wait_secs = parse_num::<u64>(&get, "SOLVE_WAIT", 0)?;

        Ok(Self {
            host,
            port,
            render_origins,
            allow_all_origins,
            allow_private_urls,
            ignore_certificate_errors,
            chrome_bin,
            chrome_no_sandbox,
            chrome_background_ui,
            chrome_spare_renderer,
            chrome_timings,
            chrome_prewarm,
            disable_media,
            headless,
            max_response_bytes,
            probe_max_body_bytes,
            max_concurrent_solves,
            warm_pool_size,
            warm_pool_recycle_uses,
            warm_pool_recycle_seconds,
            warm_pool_idle_timeout,
            max_sessions,
            session_idle_ttl_seconds,
            api_token,
            http_probe_first,
            http_probe_timeout,
            response_cache_ttl,
            max_response_cache_entries,
            max_response_cache_body_bytes,
            max_response_cache_total_bytes,
            proxy_url,
            proxy_username,
            proxy_password,
            prometheus_enabled,
            prometheus_host,
            prometheus_port,
            log_level,
            captcha,
            turnstile_cache_ttl,
            turnstile_cache_max_entries,
            solve_wait_secs,
        })
    }
}

pub fn parse_origin(s: &str) -> Result<String> {
    let u = ssrf::validate_url(s, true)?;
    ensure!(
        u.username().is_empty()
            && u.password().is_none()
            && u.path() == "/"
            && u.query().is_none()
            && u.fragment().is_none(),
        "expected an origin without credentials, path, query or fragment"
    );
    let origin = u.origin().ascii_serialization();
    ensure!(
        origin
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b":/.-_[]".contains(&b)),
        "invalid origin"
    );
    Ok(origin)
}

pub fn origin_allowed(origins: &[String], allow_all: bool, raw: &str) -> bool {
    Url::parse(raw).is_ok_and(|u| {
        matches!(u.scheme(), "http" | "https")
            && u.username().is_empty()
            && u.password().is_none()
            && u.host_str().is_some()
            && (allow_all || origins.contains(&u.origin().ascii_serialization()))
    })
}

fn parse_bool(get: &impl Fn(&str) -> Option<String>, key: &str, default: bool) -> Result<bool> {
    match get(key) {
        None => Ok(default),
        Some(raw) => match raw.trim().to_ascii_lowercase().as_str() {
            "" => Ok(default),
            "true" | "1" => Ok(true),
            "false" | "0" => Ok(false),
            other => bail!("Invalid boolean for {key}: {other:?} (expected true/false/1/0)"),
        },
    }
}

fn parse_num<T>(get: &impl Fn(&str) -> Option<String>, key: &str, default: T) -> Result<T>
where
    T: std::str::FromStr,
    T::Err: fmt::Display,
{
    match get(key) {
        None => Ok(default),
        Some(raw) => {
            let trimmed = raw.trim();
            if trimmed.is_empty() {
                Ok(default)
            } else {
                trimmed
                    .parse::<T>()
                    .map_err(|e| anyhow!("Invalid {key}: {e}"))
            }
        }
    }
}

fn parse_string(get: &impl Fn(&str) -> Option<String>, key: &str, default: &str) -> String {
    get(key)
        .map(|v| v.trim().to_owned())
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| default.to_owned())
}

fn parse_opt_trimmed(get: &impl Fn(&str) -> Option<String>, key: &str) -> Option<String> {
    get(key)
        .map(|v| v.trim().to_owned())
        .filter(|v| !v.is_empty())
}

fn parse_opt_nonempty(get: &impl Fn(&str) -> Option<String>, key: &str) -> Option<String> {
    get(key).filter(|v| !v.is_empty())
}

fn validate_proxy_url(raw: &str) -> Result<()> {
    ensure!(
        !raw.bytes().any(|b| b < 0x20 || b == 0x7f),
        "Invalid PROXY_URL: contains control characters"
    );
    let parsed = Url::parse(raw).map_err(|e| anyhow!("Invalid PROXY_URL: {e}"))?;
    ensure!(
        matches!(parsed.scheme(), "http" | "https" | "socks5" | "socks5h"),
        "Unsupported PROXY_URL scheme"
    );
    ensure!(
        parsed.host_str().is_some(),
        "Invalid PROXY_URL: host is missing"
    );
    Ok(())
}

fn redact_url_userinfo(raw: &str) -> String {
    match Url::parse(raw) {
        Ok(mut u) if !u.username().is_empty() || u.password().is_some() => {
            let _ = u.set_username("redacted");
            let _ = u.set_password(Some("redacted"));
            u.to_string()
        }
        Ok(_) => raw.to_owned(),
        Err(_) => "[INVALID]".to_owned(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    fn load(pairs: &[(&str, &str)]) -> Result<Config> {
        let map: HashMap<String, String> = pairs
            .iter()
            .map(|(k, v)| ((*k).to_owned(), (*v).to_owned()))
            .collect();
        Config::from_lookup(|k| map.get(k).cloned())
    }

    #[test]
    fn requires_render_origins_unless_allow_all() {
        assert!(load(&[]).is_err());
        assert!(load(&[("RENDER_ORIGINS", " , ")]).is_err());
        let cfg = load(&[("ALLOW_ALL_ORIGINS", "true")]).unwrap();
        assert!(cfg.allow_all_origins);
        assert!(cfg.render_origins.is_empty());
    }

    #[test]
    fn parses_defaults_with_render_origins() {
        let cfg = load(&[("RENDER_ORIGINS", "https://EXAMPLE.org:443/, http://127.0.0.1:8080")]).unwrap();
        assert_eq!(cfg.host, "0.0.0.0");
        assert_eq!(cfg.port, 8191);
        assert_eq!(
            cfg.render_origins,
            vec!["https://example.org", "http://127.0.0.1:8080"]
        );
        assert!(!cfg.allow_all_origins);
        assert!(!cfg.allow_private_urls);
        assert!(!cfg.ignore_certificate_errors);
        assert!(cfg.chrome_bin.is_none());
        assert!(!cfg.chrome_no_sandbox);
        assert!(!cfg.chrome_background_ui);
        assert!(!cfg.chrome_spare_renderer);
        assert!(!cfg.chrome_timings);
        assert!(!cfg.chrome_prewarm);
        assert!(!cfg.disable_media);
        assert!(cfg.headless);
        assert_eq!(cfg.max_response_bytes, 3_145_728);
        assert_eq!(cfg.probe_max_body_bytes, 3_145_728);
        assert_eq!(cfg.max_concurrent_solves, 1);
        assert_eq!(cfg.warm_pool_size, 1);
        assert_eq!(cfg.warm_pool_recycle_uses, 0);
        assert_eq!(cfg.warm_pool_recycle_seconds, 0);
        assert_eq!(cfg.warm_pool_idle_timeout, 0);
        assert_eq!(cfg.max_sessions, 8);
        assert_eq!(cfg.session_idle_ttl_seconds, 1800);
        assert!(cfg.api_token.is_none());
        assert!(!cfg.http_probe_first);
        assert_eq!(cfg.http_probe_timeout, 15);
        assert_eq!(cfg.response_cache_ttl, 300);
        assert_eq!(cfg.max_response_cache_entries, 256);
        assert_eq!(cfg.max_response_cache_body_bytes, 3_145_728);
        assert_eq!(cfg.max_response_cache_total_bytes, 67_108_864);
        assert_eq!(
            cfg.max_response_cache_total_bytes,
            DEFAULT_MAX_RESPONSE_CACHE_TOTAL_BYTES
        );
        assert!(cfg.default_proxy().is_none());
        assert!(!cfg.prometheus_enabled);
        assert_eq!(cfg.prometheus_host, "127.0.0.1");
        assert_eq!(cfg.prometheus_port, 8192);
        assert_eq!(cfg.log_level, "info");
        assert_eq!(cfg.captcha.solver, CaptchaSolverKind::None);
        assert!(cfg.captcha.api_key.is_none());
        assert_eq!(cfg.captcha.twocaptcha_base_url, "https://2captcha.com");
        assert_eq!(cfg.captcha.capsolver_base_url, "https://api.capsolver.com");
        assert_eq!(cfg.turnstile_cache_ttl, 240);
        assert_eq!(cfg.turnstile_cache_max_entries, 256);
        assert_eq!(cfg.solve_wait_secs, 0);
    }

    #[test]
    fn parses_captcha_and_turnstile_settings() {
        let cfg = load(&[
            ("ALLOW_ALL_ORIGINS", "true"),
            ("CAPTCHA_SOLVER", "twocaptcha"),
            ("CAPTCHA_API_KEY", " k-123 "),
            ("CAPTCHA_API_URL", " https://solver.example/api/ "),
            ("TURNSTILE_CACHE_TTL", "0"),
            ("TURNSTILE_CACHE_MAX_ENTRIES", "0"),
            ("SOLVE_WAIT", "2"),
        ])
        .unwrap();
        assert_eq!(cfg.captcha.solver, CaptchaSolverKind::TwoCaptcha);
        assert_eq!(cfg.captcha.api_key.as_deref(), Some("k-123"));
        assert_eq!(cfg.captcha.twocaptcha_base_url, "https://solver.example/api");
        assert_eq!(cfg.turnstile_cache_ttl, 0);
        assert_eq!(cfg.turnstile_cache_max_entries, 0);
        assert_eq!(cfg.solve_wait_secs, 2);
        assert!(load(&[
            ("ALLOW_ALL_ORIGINS", "true"),
            ("CAPTCHA_SOLVER", "not-a-solver"),
        ])
        .is_err());
    }

    #[test]
    fn probe_max_body_bytes_inherits_max_response_bytes() {
        let cfg = load(&[
            ("ALLOW_ALL_ORIGINS", "true"),
            ("MAX_RESPONSE_BYTES", "1048576"),
        ])
        .unwrap();
        assert_eq!(cfg.max_response_bytes, 1_048_576);
        assert_eq!(cfg.probe_max_body_bytes, 1_048_576);

        let overridden = load(&[
            ("ALLOW_ALL_ORIGINS", "true"),
            ("MAX_RESPONSE_BYTES", "1048576"),
            ("PROBE_MAX_BODY_BYTES", "2097152"),
        ])
        .unwrap();
        assert_eq!(overridden.probe_max_body_bytes, 2_097_152);
    }

    #[test]
    fn parses_response_cache_total_bytes_default_explicit_and_zero() {
        let defaulted = load(&[("ALLOW_ALL_ORIGINS", "true")]).unwrap();
        assert_eq!(
            defaulted.max_response_cache_total_bytes,
            DEFAULT_MAX_RESPONSE_CACHE_TOTAL_BYTES
        );
        assert_eq!(defaulted.max_response_cache_total_bytes, 67_108_864);

        let explicit = load(&[
            ("ALLOW_ALL_ORIGINS", "true"),
            ("MAX_RESPONSE_CACHE_TOTAL_BYTES", "1048576"),
        ])
        .unwrap();
        assert_eq!(explicit.max_response_cache_total_bytes, 1_048_576);

        // Zero is accepted: it disables the response cache at runtime.
        let zero = load(&[
            ("ALLOW_ALL_ORIGINS", "true"),
            ("MAX_RESPONSE_CACHE_TOTAL_BYTES", "0"),
        ])
        .unwrap();
        assert_eq!(zero.max_response_cache_total_bytes, 0);

        // Whitespace-only values fall back to the default.
        let blank = load(&[
            ("ALLOW_ALL_ORIGINS", "true"),
            ("MAX_RESPONSE_CACHE_TOTAL_BYTES", "  "),
        ])
        .unwrap();
        assert_eq!(
            blank.max_response_cache_total_bytes,
            DEFAULT_MAX_RESPONSE_CACHE_TOTAL_BYTES
        );

        assert!(load(&[
            ("ALLOW_ALL_ORIGINS", "true"),
            ("MAX_RESPONSE_CACHE_TOTAL_BYTES", "not-a-number"),
        ])
        .is_err());
    }

    #[test]
    fn validates_numeric_bounds() {
        for (k, v) in [
            ("MAX_RESPONSE_BYTES", "0"),
            ("MAX_RESPONSE_BYTES", "8388609"),
            ("PROBE_MAX_BODY_BYTES", "0"),
            ("PROBE_MAX_BODY_BYTES", "8388609"),
            ("MAX_CONCURRENT_SOLVES", "0"),
            ("WARM_POOL_SIZE", "0"),
            ("HTTP_PROBE_TIMEOUT", "0"),
            ("HTTP_PROBE_TIMEOUT", "121"),
            ("PORT", "99999"),
            ("PROMETHEUS_PORT", "not-a-port"),
        ] {
            assert!(
                load(&[("ALLOW_ALL_ORIGINS", "true"), (k, v)]).is_err(),
                "expected {k}={v} to fail"
            );
        }
        let zero_sessions = load(&[
            ("ALLOW_ALL_ORIGINS", "true"),
            ("MAX_SESSIONS", "0"),
            ("SESSION_IDLE_TTL_SECONDS", "0"),
        ])
        .unwrap();
        assert_eq!(zero_sessions.max_sessions, 0);
        assert_eq!(zero_sessions.session_idle_ttl_seconds, 0);
    }

    #[test]
    fn validates_booleans_and_empty_token() {
        let cfg = load(&[
            ("ALLOW_ALL_ORIGINS", "TRUE"),
            ("HEADLESS", "0"),
            ("CHROME_PREWARM", "1"),
            ("DISABLE_MEDIA", "False"),
            ("BYPASSARR_API_TOKEN", "   "),
            ("CHROME_BIN", ""),
            ("PROXY_URL", "http://proxy.example.com:8080"),
            ("PROXY_USERNAME", "alice"),
            ("PROXY_PASSWORD", "secret"),
        ])
        .unwrap();
        assert!(!cfg.headless);
        assert!(cfg.chrome_prewarm);
        assert!(!cfg.disable_media);
        assert!(cfg.api_token.is_none());
        assert!(cfg.chrome_bin.is_none());
        let proxy = cfg.default_proxy().unwrap();
        assert_eq!(proxy.url, "http://proxy.example.com:8080");
        assert_eq!(proxy.username.as_deref(), Some("alice"));
        assert_eq!(proxy.password.as_deref(), Some("secret"));

        assert!(load(&[("ALLOW_ALL_ORIGINS", "true"), ("HEADLESS", "maybe")]).is_err());
        assert!(load(&[("ALLOW_ALL_ORIGINS", "true"), ("PROXY_URL", "ftp://proxy:21")]).is_err());
    }

    #[test]
    fn validates_invalid_render_origins_even_when_allow_all() {
        assert!(load(&[
            ("ALLOW_ALL_ORIGINS", "true"),
            ("RENDER_ORIGINS", "https://example.org/path"),
        ])
        .is_err());
    }

    #[test]
    fn debug_redacts_secrets() {
        let cfg = load(&[
            ("ALLOW_ALL_ORIGINS", "true"),
            ("BYPASSARR_API_TOKEN", "super-secret-token"),
            ("CAPTCHA_API_KEY", "captcha-super-secret"),
            ("PROXY_URL", "http://bob:pw@proxy.example.com:8080"),
            ("PROXY_USERNAME", "bob-user"),
            ("PROXY_PASSWORD", "bob-pass"),
        ])
        .unwrap();
        let formatted = format!("{cfg:?}");
        assert!(!formatted.contains("super-secret-token"));
        assert!(!formatted.contains("captcha-super-secret"));
        assert!(!formatted.contains("bob:pw"));
        assert!(!formatted.contains("bob-user"));
        assert!(!formatted.contains("bob-pass"));
        assert!(formatted.contains("[REDACTED]"));
    }

    #[test]
    fn parse_origin_rejects_non_origins() {
        assert_eq!(
            parse_origin("https://EXAMPLE.org:443/").unwrap(),
            "https://example.org"
        );
        assert_eq!(
            parse_origin("http://[::1]:8080").unwrap(),
            "http://[::1]:8080"
        );
        for s in [
            "*",
            "http://*.org",
            "https://example.org/path",
            "https://example.org?q=1",
            "https://example.org#frag",
            "https://user@example.org",
            "http://a;example.org",
            "file:///",
        ] {
            assert!(parse_origin(s).is_err(), "expected {s} to fail");
        }
    }

    #[test]
    fn origin_allowed_enforces_exact_match_and_scheme_and_no_creds() {
        let list = [parse_origin("https://EXAMPLE.org:443/").unwrap()];
        assert!(origin_allowed(&list, false, "https://example.org/path?q=1"));
        for u in [
            "https://example.org.evil/",
            "http://example.org/",
            "https://example.org:444/",
            "file:///etc/hosts",
            "https://user@example.org/",
            "https://user:pass@example.org/",
            "blob:https://example.org/id",
            "javascript:alert(1)",
        ] {
            assert!(!origin_allowed(&list, false, u), "expected {u} blocked");
        }

        assert!(origin_allowed(&list, true, "https://other.example/foo"));
        assert!(origin_allowed(&list, true, "http://127.0.0.1:8080/"));
        for u in [
            "file:///etc/passwd",
            "ftp://example.org/",
            "blob:https://example.org/id",
            "javascript:alert(1)",
            "data:text/html,hi",
            "https://user@example.org/",
            "https://user:pass@example.org/",
        ] {
            assert!(
                !origin_allowed(&list, true, u),
                "expected {u} blocked even when allow_all=true"
            );
        }
    }
}
