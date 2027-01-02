use anyhow::{bail, Result};
use reqwest::header::{HeaderValue, CONTENT_TYPE};
use serde_json::{json, Value};
use std::{fmt, time::Duration};
use tokio::time::Instant;
use url::Url;

pub const DEFAULT_2CAPTCHA_BASE: &str = "https://2captcha.com";
pub const CAPSOLVER_BASE: &str = "https://api.capsolver.com";
pub const DEFAULT_HTTP_TIMEOUT_SECS: u64 = 30;
pub const DEFAULT_CAPSOLVER_POLL_INTERVAL_SECS: u64 = 2;
pub const DEFAULT_CAPSOLVER_MAX_POLLS: u32 = 45;
pub const DEFAULT_2CAPTCHA_POLL_INTERVAL_SECS: u64 = 5;
pub const DEFAULT_2CAPTCHA_MAX_POLLS: u32 = 18;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum CaptchaSolverKind {
    #[default]
    None,
    CapSolver,
    TwoCaptcha,
}

impl CaptchaSolverKind {
    pub fn parse(raw: &str) -> Result<Self> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "" | "none" => Ok(Self::None),
            "capsolver" => Ok(Self::CapSolver),
            "twocaptcha" => Ok(Self::TwoCaptcha),
            other => bail!(
                "Invalid CAPTCHA_SOLVER: {other:?} (expected none, capsolver, or twocaptcha)"
            ),
        }
    }
}

#[derive(Clone)]
pub struct CaptchaConfig {
    pub solver: CaptchaSolverKind,
    pub api_key: Option<String>,
    pub twocaptcha_base_url: String,
    pub capsolver_base_url: String,
    pub http_timeout: Duration,
    pub capsolver_poll_interval: Duration,
    pub capsolver_max_polls: u32,
    pub twocaptcha_poll_interval: Duration,
    pub twocaptcha_max_polls: u32,
}

impl CaptchaConfig {
    pub fn from_values(
        solver: CaptchaSolverKind,
        api_key: Option<String>,
        api_base: Option<String>,
    ) -> Self {
        let twocaptcha_base_url = api_base
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(|s| s.trim_end_matches('/').to_owned())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| DEFAULT_2CAPTCHA_BASE.to_owned());
        Self {
            solver,
            api_key: api_key.filter(|k| !k.is_empty()),
            twocaptcha_base_url,
            capsolver_base_url: CAPSOLVER_BASE.to_owned(),
            http_timeout: Duration::from_secs(DEFAULT_HTTP_TIMEOUT_SECS),
            capsolver_poll_interval: Duration::from_secs(DEFAULT_CAPSOLVER_POLL_INTERVAL_SECS),
            capsolver_max_polls: DEFAULT_CAPSOLVER_MAX_POLLS,
            twocaptcha_poll_interval: Duration::from_secs(DEFAULT_2CAPTCHA_POLL_INTERVAL_SECS),
            twocaptcha_max_polls: DEFAULT_2CAPTCHA_MAX_POLLS,
        }
    }
}

impl Default for CaptchaConfig {
    fn default() -> Self {
        Self::from_values(CaptchaSolverKind::None, None, None)
    }
}

impl fmt::Debug for CaptchaConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("CaptchaConfig")
            .field("solver", &self.solver)
            .field("api_key", &self.api_key.as_ref().map(|_| "[REDACTED]"))
            .field("twocaptcha_base_url", &self.twocaptcha_base_url)
            .field("capsolver_base_url", &self.capsolver_base_url)
            .field("http_timeout", &self.http_timeout)
            .field("capsolver_poll_interval", &self.capsolver_poll_interval)
            .field("capsolver_max_polls", &self.capsolver_max_polls)
            .field("twocaptcha_poll_interval", &self.twocaptcha_poll_interval)
            .field("twocaptcha_max_polls", &self.twocaptcha_max_polls)
            .finish()
    }
}

#[derive(Clone)]
pub struct CaptchaSolver {
    config: CaptchaConfig,
    client: Option<reqwest::Client>,
}

impl fmt::Debug for CaptchaSolver {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("CaptchaSolver")
            .field("config", &self.config)
            .field("client_ready", &self.client.is_some())
            .finish()
    }
}

impl CaptchaSolver {
    pub fn new(config: CaptchaConfig) -> Self {
        let client = reqwest::Client::builder().no_proxy().build().ok();
        Self { config, client }
    }

    pub fn is_configured(&self) -> bool {
        self.config.solver != CaptchaSolverKind::None
    }

    pub async fn solve_turnstile(
        &self,
        sitekey: &str,
        url: &str,
        deadline: Option<Instant>,
    ) -> Option<String> {
        if sitekey.is_empty() || url.is_empty() {
            return None;
        }
        match self.config.solver {
            CaptchaSolverKind::None => None,
            CaptchaSolverKind::CapSolver => self.solve_capsolver(sitekey, url, deadline).await,
            CaptchaSolverKind::TwoCaptcha => self.solve_twocaptcha(sitekey, url, deadline).await,
        }
    }

    fn api_key(&self) -> Option<&str> {
        self.config
            .api_key
            .as_deref()
            .filter(|key| !key.is_empty())
    }

    fn request_timeout(&self, deadline: Option<Instant>) -> Option<Duration> {
        let base = self.config.http_timeout;
        match deadline {
            None => (!base.is_zero()).then_some(base),
            Some(limit) => {
                let remaining = limit.saturating_duration_since(Instant::now());
                if remaining.is_zero() {
                    None
                } else if base.is_zero() {
                    Some(remaining)
                } else {
                    Some(base.min(remaining))
                }
            }
        }
    }

    async fn solve_capsolver(
        &self,
        sitekey: &str,
        url: &str,
        deadline: Option<Instant>,
    ) -> Option<String> {
        let Some(key) = self.api_key() else {
            tracing::warn!("CAPTCHA solver: API key is not configured");
            return None;
        };
        let Some(client) = self.client.as_ref() else {
            tracing::warn!("CAPTCHA solver: HTTP client is unavailable");
            return None;
        };
        let Some(timeout) = self.request_timeout(deadline) else {
            return None;
        };
        let base = self.config.capsolver_base_url.trim_end_matches('/');
        tracing::warn!("CAPTCHA solver: submitting CapSolver Turnstile task");
        let create_url = format!("{base}/createTask");
        let payload = json!({
            "clientKey": key,
            "task": {
                "type": "AntiTurnstileTaskProxyLess",
                "websiteURL": url,
                "websiteKey": sitekey,
            }
        });
        let Some(result) = post_json(client, &create_url, timeout, &payload).await else {
            tracing::warn!("CAPTCHA solver: CapSolver createTask request failed");
            return None;
        };
        if result.get("errorId").and_then(Value::as_i64) != Some(0) {
            tracing::warn!("CAPTCHA solver: CapSolver createTask returned an error");
            return None;
        }
        let Some(task_id) = result
            .get("taskId")
            .and_then(value_to_string)
            .filter(|s| !s.is_empty())
        else {
            tracing::warn!("CAPTCHA solver: CapSolver returned no taskId");
            return None;
        };

        for _ in 0..self.config.capsolver_max_polls {
            if !sleep_until(self.config.capsolver_poll_interval, deadline).await {
                return None;
            }
            let Some(timeout) = self.request_timeout(deadline) else {
                return None;
            };
            let poll_payload = json!({"clientKey": key, "taskId": task_id});
            let Some(result) =
                post_json(client, &format!("{base}/getTaskResult"), timeout, &poll_payload).await
            else {
                tracing::warn!("CAPTCHA solver: CapSolver getTaskResult request failed");
                return None;
            };
            match result.get("status").and_then(Value::as_str) {
                Some("ready") => {
                    let token = result
                        .get("solution")
                        .and_then(|solution| solution.get("token"))
                        .and_then(Value::as_str)
                        .filter(|token| !token.is_empty())
                        .map(str::to_owned);
                    if token.is_some() {
                        tracing::warn!("CAPTCHA solver: CapSolver returned a Turnstile token");
                    } else {
                        tracing::warn!("CAPTCHA solver: CapSolver result is missing a token");
                    }
                    return token;
                }
                Some("failed") => {
                    tracing::warn!("CAPTCHA solver: CapSolver task failed");
                    return None;
                }
                _ => {}
            }
        }
        tracing::warn!("CAPTCHA solver: CapSolver polling timed out");
        None
    }

    async fn solve_twocaptcha(
        &self,
        sitekey: &str,
        url: &str,
        deadline: Option<Instant>,
    ) -> Option<String> {
        let Some(key) = self.api_key() else {
            tracing::warn!("CAPTCHA solver: API key is not configured");
            return None;
        };
        let Some(client) = self.client.as_ref() else {
            tracing::warn!("CAPTCHA solver: HTTP client is unavailable");
            return None;
        };
        let Some(timeout) = self.request_timeout(deadline) else {
            return None;
        };
        let base = self.config.twocaptcha_base_url.trim_end_matches('/');
        tracing::warn!("CAPTCHA solver: submitting 2Captcha Turnstile task");
        let submit_url = with_query(
            &format!("{base}/in.php"),
            &[
                ("key", key),
                ("method", "turnstile"),
                ("sitekey", sitekey),
                ("pageurl", url),
                ("json", "1"),
            ],
        );
        let submit_response = client
            .post(&submit_url)
            .timeout(timeout)
            .send()
            .await
            .ok();
        let Some(result) = submit_response else {
            tracing::warn!("CAPTCHA solver: 2Captcha submit request failed");
            return None;
        };
        let Some(result) = read_json(result).await else {
            tracing::warn!("CAPTCHA solver: 2Captcha submit request failed");
            return None;
        };
        if !is_status_one(&result) {
            tracing::warn!("CAPTCHA solver: 2Captcha submit returned an error");
            return None;
        }
        let Some(captcha_id) = result
            .get("request")
            .and_then(value_to_string)
            .filter(|s| !s.is_empty())
        else {
            tracing::warn!("CAPTCHA solver: 2Captcha returned no captcha id");
            return None;
        };

        for _ in 0..self.config.twocaptcha_max_polls {
            if !sleep_until(self.config.twocaptcha_poll_interval, deadline).await {
                return None;
            }
            let Some(timeout) = self.request_timeout(deadline) else {
                return None;
            };
            let poll_url = with_query(
                &format!("{base}/res.php"),
                &[
                    ("key", key),
                    ("action", "get"),
                    ("id", captcha_id.as_str()),
                    ("json", "1"),
                ],
            );
            let poll_response = client
                .get(&poll_url)
                .timeout(timeout)
                .send()
                .await
                .ok();
            let Some(result) = poll_response else {
                tracing::warn!("CAPTCHA solver: 2Captcha poll request failed");
                return None;
            };
            let Some(result) = read_json(result).await else {
                tracing::warn!("CAPTCHA solver: 2Captcha poll request failed");
                return None;
            };
            if is_status_one(&result) {
                if let Some(token) = result
                    .get("request")
                    .and_then(value_to_string)
                    .filter(|token| !token.is_empty())
                {
                    tracing::warn!("CAPTCHA solver: 2Captcha returned a Turnstile token");
                    return Some(token);
                }
                tracing::warn!("CAPTCHA solver: 2Captcha result is missing a token");
                return None;
            }
            if result.get("request").and_then(Value::as_str) != Some("CAPCHA_NOT_READY") {
                tracing::warn!("CAPTCHA solver: 2Captcha polling returned an error");
                return None;
            }
        }
        tracing::warn!("CAPTCHA solver: 2Captcha polling timed out");
        None
    }
}

fn is_status_one(result: &Value) -> bool {
    match result.get("status") {
        Some(Value::Number(n)) => n.as_i64() == Some(1),
        Some(Value::String(s)) => s == "1",
        _ => false,
    }
}

async fn post_json(
    client: &reqwest::Client,
    url: &str,
    timeout: Duration,
    payload: &Value,
) -> Option<Value> {
    let response = client
        .post(url)
        .timeout(timeout)
        .header(CONTENT_TYPE, HeaderValue::from_static("application/json"))
        .body(payload.to_string())
        .send()
        .await
        .ok()?;
    read_json(response).await
}

async fn read_json(response: reqwest::Response) -> Option<Value> {
    let text = response.text().await.ok()?;
    serde_json::from_str::<Value>(&text).ok()
}

fn with_query(base: &str, pairs: &[(&str, &str)]) -> String {
    match Url::parse(base) {
        Ok(mut url) => {
            {
                let mut query = url.query_pairs_mut();
                for (key, value) in pairs {
                    query.append_pair(key, value);
                }
            }
            url.to_string()
        }
        Err(_) => {
            let joined = pairs
                .iter()
                .map(|(key, value)| format!("{key}={value}"))
                .collect::<Vec<_>>()
                .join("&");
            if joined.is_empty() {
                base.to_owned()
            } else if base.contains('?') {
                format!("{base}&{joined}")
            } else {
                format!("{base}?{joined}")
            }
        }
    }
}

fn value_to_string(value: &Value) -> Option<String> {
    match value {
        Value::String(s) => Some(s.clone()),
        Value::Number(n) => Some(n.to_string()),
        _ => None,
    }
}

async fn sleep_until(duration: Duration, deadline: Option<Instant>) -> bool {
    match deadline {
        None => {
            tokio::time::sleep(duration).await;
            true
        }
        Some(limit) => {
            let remaining = limit.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return false;
            }
            tokio::time::sleep(duration.min(remaining)).await;
            !limit.saturating_duration_since(Instant::now()).is_zero()
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::{Arc, Mutex};
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;

    type Recorded = Arc<Mutex<Vec<(String, String)>>>;

    async fn spawn_json_server(
        respond: fn(&str, usize) -> String,
    ) -> (String, Recorded, tokio::task::JoinHandle<()>) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let recorded: Recorded = Arc::new(Mutex::new(Vec::new()));
        let recorded_task = Arc::clone(&recorded);
        let handle = tokio::spawn(async move {
            let counter = Arc::new(Mutex::new(0usize));
            loop {
                let Ok((mut socket, _)) = listener.accept().await else {
                    break;
                };
                let recorded = Arc::clone(&recorded_task);
                let counter = Arc::clone(&counter);
                tokio::spawn(async move {
                    let mut buf = Vec::new();
                    let mut chunk = [0u8; 1024];
                    let mut header_end = None;
                    let mut content_length = 0usize;
                    loop {
                        match socket.read(&mut chunk).await {
                            Ok(0) | Err(_) => break,
                            Ok(n) => {
                                buf.extend_from_slice(&chunk[..n]);
                                if header_end.is_none() {
                                    if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n")
                                    {
                                        header_end = Some(pos + 4);
                                        let headers = String::from_utf8_lossy(&buf[..pos]);
                                        for line in headers.lines() {
                                            if let Some((k, v)) = line.split_once(':') {
                                                if k.eq_ignore_ascii_case("content-length") {
                                                    content_length =
                                                        v.trim().parse().unwrap_or(0);
                                                }
                                            }
                                        }
                                    }
                                }
                                if let Some(end) = header_end {
                                    if buf.len() >= end + content_length {
                                        break;
                                    }
                                }
                                if buf.len() > 65_536 {
                                    break;
                                }
                            }
                        }
                    }
                    let request = String::from_utf8_lossy(&buf[..header_end.unwrap_or(buf.len())]);
                    let first_line = request.lines().next().unwrap_or_default().to_owned();
                    let mut parts = first_line.split_whitespace();
                    let method = parts.next().unwrap_or_default().to_owned();
                    let path = parts.next().unwrap_or_default().to_owned();
                    let index = {
                        let mut c = counter.lock().unwrap();
                        let i = *c;
                        *c += 1;
                        i
                    };
                    recorded.lock().unwrap().push((method, path.clone()));
                    let body = respond(&path, index);
                    let resp = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                        body.len()
                    );
                    let _ = socket.write_all(resp.as_bytes()).await;
                    let _ = socket.shutdown().await;
                });
            }
        });
        (format!("http://{addr}"), recorded, handle)
    }

    fn fast_twocaptcha(base: &str) -> CaptchaConfig {
        let mut cfg = CaptchaConfig::from_values(
            CaptchaSolverKind::TwoCaptcha,
            Some("secret-key".to_owned()),
            Some(format!("{base}/api/")),
        );
        cfg.twocaptcha_poll_interval = Duration::from_millis(1);
        cfg.twocaptcha_max_polls = 5;
        cfg.http_timeout = Duration::from_secs(2);
        cfg
    }

    fn fast_capsolver(base: &str) -> CaptchaConfig {
        let mut cfg = CaptchaConfig::from_values(
            CaptchaSolverKind::CapSolver,
            Some("secret-key".to_owned()),
            None,
        );
        cfg.capsolver_base_url = base.to_owned();
        cfg.capsolver_poll_interval = Duration::from_millis(1);
        cfg.capsolver_max_polls = 5;
        cfg.http_timeout = Duration::from_secs(2);
        cfg
    }

    #[test]
    fn solver_kind_parses_and_rejects_unknown() {
        assert_eq!(CaptchaSolverKind::parse("none").unwrap(), CaptchaSolverKind::None);
        assert_eq!(CaptchaSolverKind::parse("").unwrap(), CaptchaSolverKind::None);
        assert_eq!(
            CaptchaSolverKind::parse(" CapSolver ").unwrap(),
            CaptchaSolverKind::CapSolver
        );
        assert_eq!(
            CaptchaSolverKind::parse("TWOCAPTCHA").unwrap(),
            CaptchaSolverKind::TwoCaptcha
        );
        assert!(CaptchaSolverKind::parse("bogus").is_err());
    }

    #[test]
    fn two_captcha_base_url_normalizes_and_falls_back() {
        assert_eq!(
            CaptchaConfig::from_values(
                CaptchaSolverKind::TwoCaptcha,
                Some("k".into()),
                Some(" https://solver.example/api/ ".into()),
            )
            .twocaptcha_base_url,
            "https://solver.example/api"
        );
        assert_eq!(
            CaptchaConfig::from_values(
                CaptchaSolverKind::TwoCaptcha,
                Some("k".into()),
                Some("   ".into()),
            )
            .twocaptcha_base_url,
            DEFAULT_2CAPTCHA_BASE
        );
        assert_eq!(
            CaptchaConfig::from_values(CaptchaSolverKind::TwoCaptcha, Some("k".into()), None)
                .twocaptcha_base_url,
            DEFAULT_2CAPTCHA_BASE
        );
    }

    #[test]
    fn debug_redacts_captcha_api_key() {
        let solver = CaptchaSolver::new(CaptchaConfig::from_values(
            CaptchaSolverKind::CapSolver,
            Some("super-secret-key".into()),
            None,
        ));
        let text = format!("{solver:?}");
        assert!(!text.contains("super-secret-key"));
        assert!(text.contains("[REDACTED]"));
    }

    #[tokio::test]
    async fn two_captcha_custom_base_retries_not_ready_and_returns_token() {
        let (base, recorded, handle) = spawn_json_server(|path, index| {
            if path.starts_with("/api/in.php") {
                json!({"status": 1, "request": "CAP123"}).to_string()
            } else if path.starts_with("/api/res.php") {
                if index < 2 {
                    json!({"status": 0, "request": "CAPCHA_NOT_READY"}).to_string()
                } else {
                    json!({"status": 1, "request": "TOKEN_ABC"}).to_string()
                }
            } else {
                "{}".to_owned()
            }
        })
        .await;
        let solver = CaptchaSolver::new(fast_twocaptcha(&base));
        let token = solver
            .solve_turnstile("sitekey", "https://example.com/login", None)
            .await;
        assert_eq!(token.as_deref(), Some("TOKEN_ABC"));
        let calls = recorded.lock().unwrap().clone();
        assert!(calls.len() >= 3, "{calls:?}");
        assert_eq!(calls[0].0, "POST");
        assert!(calls[0].1.starts_with("/api/in.php"));
        assert!(calls[0].1.contains("method=turnstile"));
        assert!(calls[0].1.contains("sitekey=sitekey"));
        assert!(calls[0].1.contains("json=1"));
        assert_eq!(calls[1].0, "GET");
        assert!(calls[1].1.starts_with("/api/res.php"));
        assert!(calls[1].1.contains("action=get"));
        handle.abort();
    }

    #[tokio::test]
    async fn two_captcha_error_returns_none_without_leaking_key() {
        let (base, _recorded, handle) = spawn_json_server(|_path, _index| {
            json!({"status": 0, "request": "bad api_key=secret-key"}).to_string()
        })
        .await;
        let solver = CaptchaSolver::new(fast_twocaptcha(&base));
        assert!(solver
            .solve_turnstile("sitekey", "https://example.com", None)
            .await
            .is_none());
        handle.abort();
    }

    #[tokio::test]
    async fn capsolver_creates_task_polls_and_returns_token() {
        let (base, recorded, handle) = spawn_json_server(|path, _index| {
            if path.starts_with("/createTask") {
                json!({"errorId": 0, "taskId": "TASK-1"}).to_string()
            } else if path.starts_with("/getTaskResult") {
                json!({"status": "ready", "solution": {"token": "CAP-TOKEN"}}).to_string()
            } else {
                "{}".to_owned()
            }
        })
        .await;
        let solver = CaptchaSolver::new(fast_capsolver(&base));
        let token = solver
            .solve_turnstile("sitekey", "https://example.com", None)
            .await;
        assert_eq!(token.as_deref(), Some("CAP-TOKEN"));
        let calls = recorded.lock().unwrap().clone();
        assert_eq!(calls[0].0, "POST");
        assert!(calls[0].1.starts_with("/createTask"));
        assert!(calls[1].1.starts_with("/getTaskResult"));
        handle.abort();
    }

    #[tokio::test]
    async fn capsolver_error_and_failed_status_return_none() {
        let (base, _rec, handle) = spawn_json_server(|_path, _index| {
            json!({"errorId": 1, "errorDescription": "invalid clientKey=secret-key"}).to_string()
        })
        .await;
        assert!(CaptchaSolver::new(fast_capsolver(&base))
            .solve_turnstile("sk", "https://example.com", None)
            .await
            .is_none());
        handle.abort();

        let (base, _rec, handle) = spawn_json_server(|path, _index| {
            if path.starts_with("/createTask") {
                json!({"errorId": 0, "taskId": "T"}).to_string()
            } else {
                json!({"status": "failed", "errorDescription": "bad"}).to_string()
            }
        })
        .await;
        assert!(CaptchaSolver::new(fast_capsolver(&base))
            .solve_turnstile("sk", "https://example.com", None)
            .await
            .is_none());
        handle.abort();
    }

    #[tokio::test]
    async fn expired_deadline_returns_none() {
        let (base, recorded, handle) =
            spawn_json_server(|_path, _index| json!({"status": 1, "request": "TOKEN"}).to_string())
                .await;
        let solver = CaptchaSolver::new(fast_twocaptcha(&base));
        let past = Instant::now() - Duration::from_secs(1);
        assert!(solver
            .solve_turnstile("sitekey", "https://example.com", Some(past))
            .await
            .is_none());
        assert!(recorded.lock().unwrap().is_empty());
        handle.abort();
    }
}
