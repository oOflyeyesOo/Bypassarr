use serde::{Deserialize, Serialize};
use std::collections::HashMap;

#[derive(Debug, Deserialize, Default)]
#[serde(rename_all = "camelCase")]
pub struct V1Request {
    pub cmd: Option<String>,
    pub url: Option<String>,
    pub session: Option<String>,
    #[serde(default)]
    pub max_timeout: Option<u64>,
    pub cookies: Option<Vec<RequestCookie>>,
    pub headers: Option<HashMap<String, String>>,
    pub user_agent: Option<String>,
    pub proxy: Option<ProxyConfig>,
    pub return_only_cookies: Option<bool>,
    pub return_screenshot: Option<bool>,
    pub wait_in_seconds: Option<u64>,
    #[allow(dead_code)] // Accepted for FlareSolverr request.post compatibility
    pub post_data: Option<String>,
    #[serde(rename = "tabs_till_verify")]
    pub tabs_till_verify: Option<u32>,
}

impl V1Request {
    /// Identity-bearing or special-mode requests must bypass anonymous probes and caches.
    pub fn is_anonymous_probe_allowed(&self) -> bool {
        self.session.as_deref().is_none_or(str::is_empty)
            && self.proxy.is_none()
            && self.cookies.as_ref().is_none_or(Vec::is_empty)
            && self.headers.as_ref().is_none_or(HashMap::is_empty)
            && self.user_agent.as_deref().is_none_or(str::is_empty)
            && !self.return_only_cookies.unwrap_or(false)
            && !self.return_screenshot.unwrap_or(false)
            && self.wait_in_seconds.unwrap_or(0) == 0
            && self.tabs_till_verify.is_none()
    }
}

#[derive(Debug, Deserialize, Serialize, Clone)]
pub struct RequestCookie {
    pub name: String,
    pub value: String,
    #[serde(default)]
    pub domain: Option<String>,
    #[serde(default)]
    pub path: Option<String>,
}

#[derive(Debug, Deserialize, Serialize, Clone)]
pub struct ProxyConfig {
    pub url: String,
    pub username: Option<String>,
    pub password: Option<String>,
}

#[derive(Debug, Serialize, Clone)]
#[serde(rename_all = "camelCase")]
pub struct V1Response {
    pub status: String,
    pub message: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub solution: Option<Solution>,
    pub start_timestamp: u128,
    pub end_timestamp: u128,
    pub version: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub sessions: Option<Vec<String>>,
}

#[derive(Debug, Serialize, Clone)]
#[serde(rename_all = "camelCase")]
pub struct Solution {
    pub url: String,
    pub status: u16,
    pub headers: HashMap<String, String>,
    pub response: String,
    pub cookies: Vec<ResponseCookie>,
    #[serde(rename = "turnstile_token", skip_serializing_if = "Option::is_none")]
    pub turnstile_token: Option<String>,
    pub user_agent: String,
}

#[derive(Debug, Serialize, Clone)]
#[serde(rename_all = "camelCase")]
pub struct ResponseCookie {
    pub name: String,
    pub value: String,
    pub domain: String,
    pub path: String,
    pub expires: i64,
    pub http_only: bool,
    pub secure: bool,
    pub same_site: String,
}

#[derive(Debug, Serialize)]
pub struct HealthResponse {
    pub status: &'static str,
    pub engine: &'static str,
    pub version: &'static str,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct RootResponse {
    pub msg: &'static str,
    pub version: &'static str,
    pub user_agent: String,
    pub engine: &'static str,
}

pub fn now_millis() -> u128 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0)
}
