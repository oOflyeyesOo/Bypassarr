use crate::config::origin_allowed;
use crate::dto::ProxyConfig;
use crate::ssrf::validate_url_resolved;
use reqwest::header::{
    HeaderMap, HeaderName, HeaderValue, AUTHORIZATION, LOCATION, PROXY_AUTHORIZATION, USER_AGENT,
};
use reqwest::{redirect, Client, Method, Proxy};
use std::collections::HashMap;
use std::time::Duration;
use thiserror::Error;
use tokio::time::{timeout_at, Instant};
use url::Url;

pub const DEFAULT_MAX_REDIRECTS: usize = 10;
const DEFAULT_USER_AGENT: &str = concat!("bypassarr-rs-chrome/", env!("CARGO_PKG_VERSION"));

#[derive(Debug, Error)]
pub enum ProbeError {
    #[error("invalid probe configuration: {0}")]
    Config(String),
    #[error("url rejected by origin allowlist")]
    OriginNotAllowed,
    #[error("url rejected by SSRF check: {0}")]
    Ssrf(#[from] crate::ssrf::SsrfError),
    #[error("invalid header: {0}")]
    InvalidHeader(String),
    #[error("invalid redirect location")]
    InvalidRedirect,
    #[error("exceeded maximum redirects ({0})")]
    TooManyRedirects(usize),
    #[error("response body exceeds limit of {limit} bytes")]
    BodyTooLarge { limit: usize, actual: Option<u64> },
    #[error("probe timed out")]
    Timeout,
    #[error("http probe failed: {0}")]
    Http(String),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum ProbeMethod {
    #[default]
    Get,
    Head,
}

#[derive(Debug, Clone)]
pub struct ProbeConfig {
    pub origins: Vec<String>,
    pub allow_all_origins: bool,
    pub allow_private_urls: bool,
    pub timeout_secs: u64,
    pub max_body_bytes: usize,
    pub max_redirects: usize,
    pub ignore_cert_errors: bool,
    pub default_proxy: Option<ProxyConfig>,
}

#[derive(Debug, Clone, Default)]
pub struct ProbeRequest {
    pub url: String,
    pub method: ProbeMethod,
    pub headers: Option<HashMap<String, String>>,
    pub user_agent: Option<String>,
    pub proxy: Option<ProxyConfig>,
    pub ignore_cert_errors: Option<bool>,
    pub max_timeout_ms: Option<u64>,
}

#[derive(Debug, Clone)]
pub struct ProbeResponse {
    pub url: String,
    pub status: u16,
    pub headers: HashMap<String, String>,
    pub body: String,
    pub user_agent: String,
}

/// Plain HTTP GET/HEAD probe with manual redirect handling, shared monotonic
/// deadline across all hops, SSRF/origin validation on every hop, and bounded
/// streaming body reads. Does not store or replay cookies.
#[derive(Clone)]
pub struct HttpProbe {
    origins: Vec<String>,
    allow_all_origins: bool,
    allow_private_urls: bool,
    timeout: Duration,
    max_body_bytes: usize,
    max_redirects: usize,
    ignore_cert_errors: bool,
    default_proxy: Option<ProxyConfig>,
    default_client: Option<Client>,
}

impl HttpProbe {
    pub fn new(config: ProbeConfig) -> Result<Self, ProbeError> {
        // If a global SOCKS proxy is configured for Chrome, leave `default_client`
        // unset so the service can still boot and fall back to Chrome (or accept
        // per-request HTTP/HTTPS proxies).
        let default_client = match config.default_proxy.as_ref() {
            Some(proxy) if !is_http_proxy(proxy) => None,
            proxy => Some(build_client(proxy, config.ignore_cert_errors)?),
        };
        Ok(Self {
            origins: config.origins,
            allow_all_origins: config.allow_all_origins,
            allow_private_urls: config.allow_private_urls,
            timeout: Duration::from_secs(config.timeout_secs),
            max_body_bytes: config.max_body_bytes,
            max_redirects: config.max_redirects,
            ignore_cert_errors: config.ignore_cert_errors,
            default_proxy: config.default_proxy,
            default_client,
        })
    }

    pub async fn fetch(&self, req: &ProbeRequest) -> Result<ProbeResponse, ProbeError> {
        let effective_timeout = match req.max_timeout_ms {
            Some(ms) => self.timeout.min(Duration::from_millis(ms)),
            None => self.timeout,
        };
        if effective_timeout.is_zero() {
            return Err(ProbeError::Timeout);
        }
        let deadline = Instant::now() + effective_timeout;

        let effective_ignore_cert = req.ignore_cert_errors.unwrap_or(self.ignore_cert_errors);
        let client = self.select_client(req.proxy.as_ref(), effective_ignore_cert)?;

        let (mut headers, effective_ua) =
            build_request_headers(req.headers.as_ref(), req.user_agent.as_deref())?;
        let method = match req.method {
            ProbeMethod::Get => Method::GET,
            ProbeMethod::Head => Method::HEAD,
        };

        let mut current_url = self.validate_hop(&req.url, deadline).await?;
        let mut redirects = 0usize;

        loop {
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return Err(ProbeError::Timeout);
            }

            let req_builder = client
                .request(method.clone(), current_url.as_str())
                .headers(headers.clone())
                .timeout(remaining);

            let mut resp = timeout_at(deadline, req_builder.send())
                .await
                .map_err(|_| ProbeError::Timeout)?
                .map_err(map_reqwest_error)?;

            let status = resp.status();
            if matches!(status.as_u16(), 301 | 302 | 303 | 307 | 308) {
                if let Some(loc_val) = resp.headers().get(LOCATION) {
                    if redirects >= self.max_redirects {
                        return Err(ProbeError::TooManyRedirects(self.max_redirects));
                    }
                    let loc_str = loc_val.to_str().map_err(|_| ProbeError::InvalidRedirect)?;
                    let next_raw = current_url
                        .join(loc_str)
                        .map_err(|_| ProbeError::InvalidRedirect)?;
                    let next_url = self.validate_hop(next_raw.as_str(), deadline).await?;
                    if next_url.origin() != current_url.origin() {
                        headers.remove(AUTHORIZATION);
                        headers.remove(PROXY_AUTHORIZATION);
                    }
                    current_url = next_url;
                    redirects += 1;
                    continue;
                }
            }

            let resp_headers = collect_headers(resp.headers());
            let body = if method == Method::HEAD {
                String::new()
            } else {
                self.read_body_bounded(&mut resp, deadline).await?
            };
            return Ok(ProbeResponse {
                url: current_url.to_string(),
                status: status.as_u16(),
                headers: resp_headers,
                body,
                user_agent: effective_ua,
            });
        }
    }

    fn select_client(
        &self,
        req_proxy: Option<&ProxyConfig>,
        ignore_cert_errors: bool,
    ) -> Result<Client, ProbeError> {
        let effective_proxy = req_proxy.or(self.default_proxy.as_ref());
        let matches_default = ignore_cert_errors == self.ignore_cert_errors
            && proxy_eq(effective_proxy, self.default_proxy.as_ref());
        if matches_default {
            if let Some(client) = &self.default_client {
                return Ok(client.clone());
            }
        }
        build_client(effective_proxy, ignore_cert_errors)
    }

    async fn validate_hop(&self, raw_url: &str, deadline: Instant) -> Result<Url, ProbeError> {
        if !origin_allowed(&self.origins, self.allow_all_origins, raw_url) {
            return Err(ProbeError::OriginNotAllowed);
        }
        let mut parsed = timeout_at(
            deadline,
            validate_url_resolved(raw_url, self.allow_private_urls),
        )
        .await
        .map_err(|_| ProbeError::Timeout)?
        .map_err(ProbeError::from)?;
        parsed.set_fragment(None);
        Ok(parsed)
    }

    async fn read_body_bounded(
        &self,
        resp: &mut reqwest::Response,
        deadline: Instant,
    ) -> Result<String, ProbeError> {
        if let Some(content_len) = resp.content_length() {
            if content_len > self.max_body_bytes as u64 {
                return Err(ProbeError::BodyTooLarge {
                    limit: self.max_body_bytes,
                    actual: Some(content_len),
                });
            }
        }
        let mut buf = Vec::new();
        while let Some(chunk) = timeout_at(deadline, resp.chunk())
            .await
            .map_err(|_| ProbeError::Timeout)?
            .map_err(map_reqwest_error)?
        {
            if buf.len().saturating_add(chunk.len()) > self.max_body_bytes {
                return Err(ProbeError::BodyTooLarge {
                    limit: self.max_body_bytes,
                    actual: None,
                });
            }
            buf.extend_from_slice(&chunk);
        }
        Ok(String::from_utf8(buf)
            .unwrap_or_else(|e| String::from_utf8_lossy(e.as_bytes()).into_owned()))
    }
}

fn is_http_proxy(proxy: &ProxyConfig) -> bool {
    Url::parse(&proxy.url).is_ok_and(|u| matches!(u.scheme(), "http" | "https") && u.host_str().is_some())
}

fn proxy_eq(a: Option<&ProxyConfig>, b: Option<&ProxyConfig>) -> bool {
    match (a, b) {
        (None, None) => true,
        (Some(pa), Some(pb)) => {
            pa.url == pb.url && pa.username == pb.username && pa.password == pb.password
        }
        _ => false,
    }
}

fn build_client(proxy: Option<&ProxyConfig>, ignore_cert_errors: bool) -> Result<Client, ProbeError> {
    let mut builder = Client::builder()
        .redirect(redirect::Policy::none())
        .danger_accept_invalid_certs(ignore_cert_errors)
        .no_proxy();
    if let Some(p) = proxy {
        builder = builder.proxy(build_proxy(p)?);
    }
    builder
        .build()
        .map_err(|e| ProbeError::Config(format!("failed to build HTTP client: {}", e.without_url())))
}

fn build_proxy(proxy: &ProxyConfig) -> Result<Proxy, ProbeError> {
    let parsed =
        Url::parse(&proxy.url).map_err(|_| ProbeError::Config("invalid proxy URL".to_owned()))?;
    if !matches!(parsed.scheme(), "http" | "https") {
        return Err(ProbeError::Config(
            "plain HTTP probe supports only http/https proxies".to_owned(),
        ));
    }
    if parsed.host_str().is_none() {
        return Err(ProbeError::Config("proxy URL is missing host".to_owned()));
    }
    let mut rp = Proxy::all(proxy.url.as_str())
        .map_err(|_| ProbeError::Config("invalid proxy configuration".to_owned()))?;
    if let Some(username) = proxy.username.as_deref().filter(|u| !u.is_empty()) {
        rp = rp.basic_auth(username, proxy.password.as_deref().unwrap_or(""));
    }
    Ok(rp)
}

fn build_request_headers(
    custom: Option<&HashMap<String, String>>,
    user_agent: Option<&str>,
) -> Result<(HeaderMap, String), ProbeError> {
    let mut out = HeaderMap::new();
    let mut header_ua: Option<String> = None;

    if let Some(hdrs) = custom {
        for (raw_name, raw_val) in hdrs {
            if matches!(
                raw_name.to_ascii_lowercase().as_str(),
                "cookie" | "host" | "content-length" | "transfer-encoding" | "connection"
            ) {
                continue;
            }
            let name = HeaderName::from_bytes(raw_name.as_bytes())
                .map_err(|_| ProbeError::InvalidHeader(raw_name.clone()))?;
            let val = HeaderValue::from_str(raw_val)
                .map_err(|_| ProbeError::InvalidHeader(raw_name.clone()))?;
            if name == USER_AGENT {
                header_ua = Some(raw_val.clone());
            }
            out.insert(name, val);
        }
    }

    let effective_ua = if let Some(ua) = user_agent.filter(|s| !s.is_empty()) {
        let val = HeaderValue::from_str(ua)
            .map_err(|_| ProbeError::InvalidHeader("user-agent".to_owned()))?;
        out.insert(USER_AGENT, val);
        ua.to_owned()
    } else if let Some(ua) = header_ua {
        ua
    } else {
        out.insert(USER_AGENT, HeaderValue::from_static(DEFAULT_USER_AGENT));
        DEFAULT_USER_AGENT.to_owned()
    };

    Ok((out, effective_ua))
}

fn collect_headers(map: &HeaderMap) -> HashMap<String, String> {
    let mut out = HashMap::with_capacity(map.len());
    for (name, value) in map {
        if let Ok(val_str) = value.to_str() {
            out.insert(name.as_str().to_owned(), val_str.to_owned());
        }
    }
    out
}

fn map_reqwest_error(err: reqwest::Error) -> ProbeError {
    if err.is_timeout() {
        ProbeError::Timeout
    } else {
        ProbeError::Http(err.without_url().to_string())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;

    async fn spawn_server<F, Fut>(handler: F) -> (String, tokio::task::JoinHandle<()>)
    where
        F: Fn(String, String) -> Fut + Send + Sync + 'static,
        Fut: std::future::Future<Output = Vec<u8>> + Send + 'static,
    {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let handler = std::sync::Arc::new(handler);
        let handle = tokio::spawn(async move {
            loop {
                let Ok((mut socket, _)) = listener.accept().await else {
                    break;
                };
                let handler = std::sync::Arc::clone(&handler);
                tokio::spawn(async move {
                    let mut buf = Vec::with_capacity(1024);
                    let mut chunk = [0u8; 512];
                    loop {
                        match socket.read(&mut chunk).await {
                            Ok(0) | Err(_) => return,
                            Ok(n) => {
                                buf.extend_from_slice(&chunk[..n]);
                                if buf.windows(4).any(|w| w == b"\r\n\r\n") || buf.len() > 16_384 {
                                    break;
                                }
                            }
                        }
                    }
                    let req = String::from_utf8_lossy(&buf);
                    let first_line = req.lines().next().unwrap_or_default();
                    let path = first_line
                        .split_whitespace()
                        .nth(1)
                        .unwrap_or("/")
                        .to_owned();
                    let resp = handler(path, req.into_owned()).await;
                    let _ = socket.write_all(&resp).await;
                    let _ = socket.shutdown().await;
                });
            }
        });
        (format!("http://{addr}"), handle)
    }

    fn probe_for(origin: &str, max_body_bytes: usize, timeout_secs: u64) -> HttpProbe {
        HttpProbe::new(ProbeConfig {
            origins: vec![origin.to_owned()],
            allow_all_origins: false,
            allow_private_urls: true,
            timeout_secs,
            max_body_bytes,
            max_redirects: DEFAULT_MAX_REDIRECTS,
            ignore_cert_errors: false,
            default_proxy: None,
        })
        .unwrap()
    }

    #[tokio::test]
    async fn follows_redirects_and_strips_cookie_header() {
        let (origin, handle) = spawn_server(|path, raw_req| async move {
            if path == "/start" {
                b"HTTP/1.1 302 Found\r\nLocation: /final\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".to_vec()
            } else {
                let body = if raw_req.to_ascii_lowercase().contains("\ncookie:") {
                    "LEAKED"
                } else {
                    "hello probe"
                };
                format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                )
                .into_bytes()
            }
        })
        .await;

        let probe = probe_for(&origin, 1024, 5);
        let mut headers = HashMap::new();
        headers.insert("Cookie".to_owned(), "cf_clearance=should-be-dropped".to_owned());
        let resp = probe
            .fetch(&ProbeRequest {
                url: format!("{origin}/start"),
                headers: Some(headers),
                user_agent: Some("custom-probe/1".to_owned()),
                ..Default::default()
            })
            .await
            .unwrap();

        assert_eq!(resp.status, 200);
        assert_eq!(resp.url, format!("{origin}/final"));
        assert_eq!(resp.body, "hello probe");
        assert_eq!(resp.user_agent, "custom-probe/1");
        handle.abort();
    }

    #[tokio::test]
    async fn rejects_disallowed_redirect_and_too_many_redirects() {
        let (origin, handle) = spawn_server(|path, _| async move {
            if path == "/escape" {
                b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:1/nope\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".to_vec()
            } else {
                b"HTTP/1.1 302 Found\r\nLocation: /loop\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".to_vec()
            }
        })
        .await;

        let probe = probe_for(&origin, 1024, 5);
        let err = probe
            .fetch(&ProbeRequest {
                url: format!("{origin}/escape"),
                ..Default::default()
            })
            .await
            .unwrap_err();
        assert!(matches!(err, ProbeError::OriginNotAllowed));

        let err = probe
            .fetch(&ProbeRequest {
                url: format!("{origin}/loop"),
                ..Default::default()
            })
            .await
            .unwrap_err();
        assert!(matches!(err, ProbeError::TooManyRedirects(DEFAULT_MAX_REDIRECTS)));
        handle.abort();
    }

    #[tokio::test]
    async fn rejects_oversized_body_with_and_without_content_length() {
        let (origin, handle) = spawn_server(|path, _| async move {
            let body = "x".repeat(100);
            if path == "/cl" {
                format!(
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                )
                .into_bytes()
            } else {
                format!("HTTP/1.0 200 OK\r\nConnection: close\r\n\r\n{body}").into_bytes()
            }
        })
        .await;

        let probe = probe_for(&origin, 32, 5);
        let err_cl = probe
            .fetch(&ProbeRequest {
                url: format!("{origin}/cl"),
                ..Default::default()
            })
            .await
            .unwrap_err();
        assert!(matches!(
            err_cl,
            ProbeError::BodyTooLarge {
                limit: 32,
                actual: Some(100)
            }
        ));

        let err_stream = probe
            .fetch(&ProbeRequest {
                url: format!("{origin}/stream"),
                ..Default::default()
            })
            .await
            .unwrap_err();
        assert!(matches!(
            err_stream,
            ProbeError::BodyTooLarge {
                limit: 32,
                actual: None
            }
        ));
        handle.abort();
    }

    #[tokio::test]
    async fn enforces_shared_deadline_across_redirect_hops() {
        let (origin, handle) = spawn_server(|path, _| async move {
            tokio::time::sleep(Duration::from_millis(120)).await;
            if path == "/hop1" {
                b"HTTP/1.1 302 Found\r\nLocation: /hop2\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".to_vec()
            } else {
                b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok".to_vec()
            }
        })
        .await;

        // Each hop sleeps 120ms (< 180ms), so only a shared deadline catches 240ms > 180ms.
        let probe = probe_for(&origin, 1024, 5);
        let err = probe
            .fetch(&ProbeRequest {
                url: format!("{origin}/hop1"),
                max_timeout_ms: Some(180),
                ..Default::default()
            })
            .await
            .unwrap_err();
        assert!(matches!(err, ProbeError::Timeout));
        handle.abort();
    }

    #[tokio::test]
    async fn rejects_private_url_when_allow_private_false() {
        let probe = HttpProbe::new(ProbeConfig {
            origins: Vec::new(),
            allow_all_origins: true,
            allow_private_urls: false,
            timeout_secs: 5,
            max_body_bytes: 1024,
            max_redirects: DEFAULT_MAX_REDIRECTS,
            ignore_cert_errors: false,
            default_proxy: None,
        })
        .unwrap();
        let err = probe
            .fetch(&ProbeRequest {
                url: "http://127.0.0.1:8080/".to_owned(),
                ..Default::default()
            })
            .await
            .unwrap_err();
        assert!(matches!(err, ProbeError::Ssrf(_)));
    }
}
