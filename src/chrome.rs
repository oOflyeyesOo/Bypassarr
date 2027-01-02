use crate::{
    config::origin_allowed,
    dto::{ProxyConfig, RequestCookie, ResponseCookie, Solution},
    ssrf,
    turnstile::{
        self, ChallengeType, ClickRect, ClickState, PageChallengeState, PageReadyState,
        PageSnapshot, SubmitState, TurnstileEventState, TurnstileRuntime,
        ACCESS_DENIED_TITLES, CHALLENGE_SELECTORS, CHALLENGE_SOLVE_MARGIN_SECS, CHALLENGE_TITLES,
        TURNSTILE_CLICK_ABSENT_DELAY_MS, TURNSTILE_CLICK_FIRST_DELAY_MS, TURNSTILE_CLICK_MAX,
        TURNSTILE_CLICK_RETRY_DELAY_MS, TURNSTILE_INTERACTIVE_FALLBACK_DELAY_MS,
        TURNSTILE_INTERACTIVE_RETRY_DELAY_MS, TURNSTILE_SELECTORS,
    },
};
use anyhow::{anyhow, bail, ensure, Context, Result};
use base64::{engine::general_purpose::STANDARD, Engine as _};
use serde_json::{json, Map, Value};
use std::{
    collections::{HashMap, HashSet},
    fmt,
    process::Stdio,
    time::Duration,
};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    process::{Child, ChildStdin, ChildStdout, Command},
    time::Instant,
};
use url::Url;

const MAX_MESSAGE: u64 = 64 * 1024 * 1024;
const MAX_RESPONSE_HEADERS: usize = 128;
const MAX_RESPONSE_HEADER_VALUE_BYTES: usize = 8192;
const MAX_SCREENSHOT_DECODED_BYTES: usize = 16 * 1024 * 1024;
const MAX_AUTH_ATTEMPT_TRACKING: usize = 1024;

#[derive(Debug, thiserror::Error)]
#[error("[{tag}] {message}")]
pub struct ChallengeFailure {
    pub tag: &'static str,
    pub message: &'static str,
}

pub fn challenge_failure(tag: &'static str, message: &'static str) -> anyhow::Error {
    anyhow::Error::new(ChallengeFailure { tag, message })
}

const MSG_TURNSTILE_UNSOLVED_SOLVER: &str = "Turnstile/managed challenge was not solved within the time budget (the configured CAPTCHA solver did not return a token).";
const MSG_TURNSTILE_UNSOLVED_CLICK: &str =
    "Turnstile checkbox was clicked but no token was acquired within the time budget.";
const MSG_CAPTCHA_REQUIRED: &str = "Interactive Turnstile challenge is present and no CAPTCHA solver is configured. Set CAPTCHA_SOLVER and CAPTCHA_API_KEY to handle this tier.";
const MSG_DDOS_GUARD: &str = "DDoS-Guard challenge did not clear within the time budget.";
const MSG_JS_TIMEOUT: &str = "JavaScript challenge did not clear before the deadline.";
const MSG_IP_BANNED: &str = "Cloudflare has blocked this request. Probably your IP is banned for this site, check in your web browser.";

fn unsolved_failure(challenge_type: ChallengeType, has_solver: bool) -> anyhow::Error {
    match challenge_type {
        ChallengeType::Turnstile => {
            if has_solver {
                challenge_failure("turnstile_unsolved", MSG_TURNSTILE_UNSOLVED_SOLVER)
            } else {
                challenge_failure("captcha_required", MSG_CAPTCHA_REQUIRED)
            }
        }
        ChallengeType::DdosGuard => challenge_failure("ddos_guard", MSG_DDOS_GUARD),
        ChallengeType::Js => challenge_failure("js_timeout", MSG_JS_TIMEOUT),
    }
}

#[derive(Clone)]
pub struct BrowserLaunchConfig {
    pub origins: Vec<String>,
    pub allow_all_origins: bool,
    pub allow_private_urls: bool,
    pub chrome_bin: Option<String>,
    pub no_sandbox: bool,
    pub background_ui: bool,
    pub spare_renderer: bool,
    pub timings: bool,
    pub ignore_cert_errors: bool,
    pub headless: bool,
    pub default_proxy: Option<ProxyConfig>,
    pub turnstile: TurnstileRuntime,
}

impl Default for BrowserLaunchConfig {
    fn default() -> Self {
        Self {
            origins: Vec::new(),
            allow_all_origins: false,
            allow_private_urls: false,
            chrome_bin: None,
            no_sandbox: false,
            background_ui: false,
            spare_renderer: false,
            timings: false,
            ignore_cert_errors: false,
            headless: true,
            default_proxy: None,
            turnstile: TurnstileRuntime::disabled(),
        }
    }
}

impl fmt::Debug for BrowserLaunchConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let proxy_redacted = self.default_proxy.as_ref().map(|p| {
            let has_creds = p.username.as_deref().is_some_and(|s| !s.is_empty())
                || p.password.as_deref().is_some_and(|s| !s.is_empty());
            format!("<proxy configured, explicit_creds={has_creds}>")
        });
        f.debug_struct("BrowserLaunchConfig")
            .field("origins", &self.origins)
            .field("allow_all_origins", &self.allow_all_origins)
            .field("allow_private_urls", &self.allow_private_urls)
            .field("chrome_bin", &self.chrome_bin)
            .field("no_sandbox", &self.no_sandbox)
            .field("background_ui", &self.background_ui)
            .field("spare_renderer", &self.spare_renderer)
            .field("timings", &self.timings)
            .field("ignore_cert_errors", &self.ignore_cert_errors)
            .field("headless", &self.headless)
            .field("default_proxy", &proxy_redacted)
            .field("turnstile", &self.turnstile)
            .finish()
    }
}

impl BrowserLaunchConfig {
    pub fn with_proxy(&self, proxy: Option<ProxyConfig>) -> Self {
        let mut cloned = self.clone();
        cloned.default_proxy = proxy;
        cloned
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum RequestMethod {
    #[default]
    Get,
    Post,
}

impl RequestMethod {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Get => "GET",
            Self::Post => "POST",
        }
    }
}

#[derive(Clone)]
pub struct RenderOptions {
    pub url: String,
    pub method: RequestMethod,
    pub post_data: Option<String>,
    pub headers: Option<HashMap<String, String>>,
    pub cookies: Option<Vec<RequestCookie>>,
    pub user_agent: Option<String>,
    pub wait_secs: u64,
    pub max_bytes: usize,
    pub return_only_cookies: bool,
    pub return_screenshot: bool,
    pub block_media: bool,
    pub ignore_cert_errors: bool,
    pub proxy: Option<ProxyConfig>,
    pub tabs_till_verify: Option<u32>,
    pub deadline: Option<Instant>,
    pub turnstile_anonymous: bool,
}

impl RenderOptions {
    pub fn get(url: impl Into<String>, wait_secs: u64, max_bytes: usize) -> Self {
        Self {
            url: url.into(),
            method: RequestMethod::Get,
            post_data: None,
            headers: None,
            cookies: None,
            user_agent: None,
            wait_secs,
            max_bytes,
            return_only_cookies: false,
            return_screenshot: false,
            block_media: false,
            ignore_cert_errors: false,
            proxy: None,
            tabs_till_verify: None,
            deadline: None,
            turnstile_anonymous: true,
        }
    }
}

impl fmt::Debug for RenderOptions {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("RenderOptions")
            .field("url", &self.url)
            .field("method", &self.method)
            .field("post_data_len", &self.post_data.as_ref().map(String::len))
            .field("headers_count", &self.headers.as_ref().map(HashMap::len))
            .field("cookies_count", &self.cookies.as_ref().map(Vec::len))
            .field("has_user_agent", &self.user_agent.is_some())
            .field("wait_secs", &self.wait_secs)
            .field("max_bytes", &self.max_bytes)
            .field("return_only_cookies", &self.return_only_cookies)
            .field("return_screenshot", &self.return_screenshot)
            .field("block_media", &self.block_media)
            .field("ignore_cert_errors", &self.ignore_cert_errors)
            .field("has_proxy", &self.proxy.is_some())
            .field("tabs_till_verify", &self.tabs_till_verify)
            .field("has_deadline", &self.deadline.is_some())
            .field("turnstile_anonymous", &self.turnstile_anonymous)
            .finish()
    }
}

pub struct SessionContext {
    pub id: String,
    browser_context_id: String,
    session_id: String,
    frame_id: String,
    default_user_agent: String,
    applied_user_agent: String,
    ignore_cert_errors_active: bool,
}

#[derive(Clone, PartialEq, Eq)]
struct ResolvedProxy {
    server: String,
    username: Option<String>,
    password: Option<String>,
}

impl ResolvedProxy {
    fn has_auth(&self) -> bool {
        self.username.is_some() || self.password.is_some()
    }
}

impl fmt::Debug for ResolvedProxy {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ResolvedProxy")
            .field("server", &self.server)
            .field("has_auth", &self.has_auth())
            .finish()
    }
}

struct Prepared {
    context_id: String,
    context_us: u128,
    target_us: u128,
    setup_us: u128,
}

struct PendingPost {
    post_data: Vec<u8>,
    content_type: String,
    consumed: bool,
}

pub struct Browser {
    config: BrowserLaunchConfig,
    proxy: Option<ResolvedProxy>,
    prepared: Option<Prepared>,
    child: Child,
    _profile: tempfile::TempDir,
    input: ChildStdin,
    output: BufReader<ChildStdout>,
    partial: Vec<u8>,
    id: u64,
    session: Option<String>,
    frame: String,
    status: Option<u16>,
    headers: HashMap<String, String>,
    loaded: bool,
    healthy: bool,
    block_media: bool,
    block_turnstile_media: bool,
    pending_post: Option<PendingPost>,
    auth_attempted: HashSet<String>,
    pub ua: String,
}

/// Returns whether a request's optional proxy override matches a browser's
/// configured launch proxy. `None` always matches the browser's existing proxy.
pub fn proxy_configs_match(
    launch_default: Option<&ProxyConfig>,
    requested: Option<&ProxyConfig>,
) -> Result<bool> {
    let Some(req_cfg) = requested else {
        return Ok(true);
    };
    let req_resolved = parse_proxy(req_cfg)?;
    let default_resolved = match launch_default {
        Some(cfg) => Some(parse_proxy(cfg)?),
        None => None,
    };
    Ok(default_resolved.as_ref() == Some(&req_resolved))
}

impl Browser {
    pub async fn launch(config: &BrowserLaunchConfig) -> Result<Self> {
        let proxy = match config.default_proxy.as_ref() {
            Some(cfg) => Some(parse_proxy(cfg)?),
            None => None,
        };
        let profile = tempfile::tempdir()?;
        let chrome_program = config
            .chrome_bin
            .as_deref()
            .filter(|s| !s.is_empty())
            .unwrap_or("google-chrome");
        let launch_ua = Command::new(chrome_program)
            .arg("--version")
            .output()
            .await
            .ok()
            .and_then(|out| {
                let mut text = String::from_utf8_lossy(&out.stdout).into_owned();
                text.push_str(&String::from_utf8_lossy(&out.stderr));
                text.split_whitespace()
                    .find(|word| {
                        word.chars().next().is_some_and(|c| c.is_ascii_digit())
                            && word.contains('.')
                    })
                    .and_then(|version| version.split('.').next())
                    .map(str::to_owned)
            })
            .map(|major| {
                format!(
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
                )
            });
        // Chrome expects fd 3 for CDP input and fd 4 for output. The script is
        // constant: all dynamic arguments are passed separately, never parsed.
        let mut cmd = Command::new("/bin/sh");
        cmd.args([
            "-c",
            r#"exec "$@" 3<&0 4>&1 </dev/null >/dev/null"#,
            "chrome",
        ])
        .arg(chrome_program);
        if config.headless {
            cmd.arg("--headless");
        }
        if let Some(ref ua) = launch_ua {
            cmd.arg(format!("--user-agent={ua}"));
        }
        cmd.args([
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-dev-shm-usage",
            "--disable-breakpad",
            "--disable-infobars",
            "--disable-search-engine-choice-screen",
            "--disable-session-crashed-bubble",
            "--homepage=about:blank",
            "--no-pings",
            "--password-store=basic",
            "--no-service-autorun",
            "--disable-background-timer-throttling",
            "--disable-blink-features=AutomationControlled",
            "--disable-setuid-sandbox",
            "--remote-allow-origins=*",
            "--remote-debugging-pipe",
            "--window-size=1919,1079",
            "--window-position=0,0",
            "--lang=C.UTF-8",
            "--accept-lang=C.UTF-8",
            "--use-gl=angle",
            "--use-angle=swiftshader-webgl",
            "--enable-unsafe-swiftshader",
        ]);
        if let Some(ref resolved) = proxy {
            // Never place proxy credentials on the command line; auth is
            // supplied through CDP Fetch.authRequired.
            cmd.arg(format!("--proxy-server={}", resolved.server));
            cmd.arg("--proxy-bypass-list=<-loopback>");
        } else if !config.allow_all_origins {
            cmd.arg("--proxy-server=http://127.0.0.1:1");
            let mut bypass = config.origins.clone();
            if !bypass
                .iter()
                .any(|origin| turnstile::is_cloudflare_challenge_asset(origin))
            {
                bypass.push("https://challenges.cloudflare.com".to_owned());
            }
            cmd.arg(format!(
                "--proxy-bypass-list=<-loopback>;{}",
                bypass.join(";")
            ));
        }
        cmd.arg(format!("--user-data-dir={}", profile.path().display()))
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .kill_on_drop(true);
        if config.no_sandbox {
            cmd.arg("--no-sandbox");
        }
        // Match the Chrome feature set used by the headed Python fork.
        let mut disabled = vec![
            "IsolateOrigins".to_owned(),
            "site-per-process".to_owned(),
        ];
        if !config.background_ui {
            disabled.extend([
                "WebUIOmniboxFullPopup".to_owned(),
                "WebUIOmniboxPopup".to_owned(),
                "WebUIOmniboxAimPopup".to_owned(),
            ]);
        }
        if !config.spare_renderer {
            disabled.push("SpareRendererForSitePerProcess".to_owned());
        }
        cmd.arg(format!("--disable-features={}", disabled.join(",")));
        let mut child = cmd.spawn()?;
        let mut b = Self {
            config: config.clone(),
            proxy,
            prepared: None,
            input: child.stdin.take().context("missing browser input")?,
            output: BufReader::new(child.stdout.take().context("missing browser output")?),
            partial: Vec::new(),
            child,
            _profile: profile,
            id: 0,
            session: None,
            frame: String::new(),
            status: None,
            headers: HashMap::new(),
            loaded: false,
            healthy: true,
            block_media: false,
            block_turnstile_media: false,
            pending_post: None,
            auth_attempted: HashSet::new(),
            ua: String::new(),
        };
        let version = b.call("Browser.getVersion", json!({})).await?;
        let raw_ua = version["userAgent"]
            .as_str()
            .context("missing browser version")?
            .to_owned();
        b.ua = raw_ua.replace("HeadlessChrome/", "Chrome/");
        Ok(b)
    }

    pub fn alive(&mut self) -> bool {
        self.healthy && matches!(self.child.try_wait(), Ok(None))
    }

    pub fn matches_proxy(&self, requested: Option<&ProxyConfig>) -> Result<bool> {
        let Some(req_cfg) = requested else {
            return Ok(true);
        };
        let req_resolved = parse_proxy(req_cfg)?;
        Ok(self.proxy.as_ref() == Some(&req_resolved))
    }

    async fn send(&mut self, method: &str, params: Value) -> Result<u64> {
        self.id += 1;
        let mut message = json!({"id": self.id, "method": method, "params": params});
        if let Some(session) = &self.session {
            message["sessionId"] = json!(session);
        }
        let mut bytes = serde_json::to_vec(&message)?;
        bytes.push(0);
        if let Err(err) = self.input.write_all(&bytes).await {
            self.healthy = false;
            return Err(err.into());
        }
        Ok(self.id)
    }

    async fn read_message(&mut self) -> Result<Value> {
        // read_until is cancellation safe when the partial bytes survive the timer.
        let remaining = MAX_MESSAGE - self.partial.len() as u64;
        if let Err(err) = (&mut self.output)
            .take(remaining)
            .read_until(0, &mut self.partial)
            .await
        {
            self.healthy = false;
            return Err(err.into());
        }
        if self.partial.pop() != Some(0) {
            self.healthy = false;
            bail!("Chrome pipe closed or message too large");
        }
        let msg = match parse_cdp_message(&self.partial) {
            Ok(msg) => msg,
            Err(err) => {
                self.partial.clear();
                self.healthy = false;
                return Err(err.into());
            }
        };
        self.partial.clear();
        // Do not retain multi-megabyte event buffers for the life of Chrome.
        if self.partial.capacity() > 1024 * 1024 {
            self.partial = Vec::new();
        }
        Ok(msg)
    }

    async fn next(&mut self) -> Result<Value> {
        let msg = self.read_message().await?;
        self.process(msg).await
    }

    async fn process(&mut self, msg: Value) -> Result<Value> {
        if self.session.is_some() && msg["sessionId"].as_str() == self.session.as_deref() {
            let p = &msg["params"];
            match msg["method"].as_str().unwrap_or("") {
                "Fetch.requestPaused" => self.handle_request_paused(p).await?,
                "Fetch.authRequired" => self.handle_auth_required(p).await?,
                "Network.requestWillBeSent"
                    if p["type"] == "Document" && p["frameId"] == self.frame =>
                {
                    self.status = None;
                    self.headers.clear();
                    self.loaded = false;
                }
                "Network.responseReceived"
                    if p["type"] == "Document" && p["frameId"] == self.frame =>
                {
                    self.status = p["response"]["status"].as_f64().map(|n| n as u16);
                    self.headers = extract_response_headers(&p["response"]["headers"]);
                }
                "Page.domContentEventFired" if self.status.is_some() => self.loaded = true,
                "Inspector.targetCrashed" => {
                    self.healthy = false;
                    bail!("Chrome page crashed");
                }
                _ => (),
            }
        }
        Ok(msg)
    }

    async fn handle_request_paused(&mut self, p: &Value) -> Result<()> {
        let request_id = p["requestId"].as_str().unwrap_or("");
        let url = p["request"]["url"].as_str().unwrap_or("");
        let method = p["request"]["method"].as_str().unwrap_or("");
        let resource_type = p["resourceType"].as_str().unwrap_or("");
        let frame_id = p["frameId"].as_str().unwrap_or("");

        let challenge_asset = turnstile::is_cloudflare_challenge_asset(url);
        let mut allowed_req = challenge_asset;
        if !allowed_req {
            allowed_req = origin_allowed(&self.config.origins, self.config.allow_all_origins, url)
                && ssrf::validate_url(url, self.config.allow_private_urls).is_ok();
        }
        if allowed_req
            && !challenge_asset
            && resource_type == "Document"
            && !self.config.allow_private_urls
            && self.proxy.is_none()
        {
            allowed_req = matches!(
                tokio::time::timeout(
                    Duration::from_secs(5),
                    ssrf::validate_url_resolved(url, false),
                )
                .await,
                Ok(Ok(_))
            );
        }

        if !allowed_req {
            self.send(
                "Fetch.failRequest",
                json!({"requestId": request_id, "errorReason": "BlockedByClient"}),
            )
            .await?;
            return Ok(());
        }

        if !challenge_asset
            && ((self.block_media
                && matches!(resource_type, "Image" | "Stylesheet" | "Font" | "Media"))
                || (self.block_turnstile_media
                    && matches!(resource_type, "Image" | "Font" | "Media")))
        {
            self.send(
                "Fetch.failRequest",
                json!({"requestId": request_id, "errorReason": "BlockedByClient"}),
            )
            .await?;
            return Ok(());
        }

        let is_initial_post = resource_type == "Document"
            && frame_id == self.frame
            && self
                .pending_post
                .as_ref()
                .is_some_and(|post| !post.consumed);

        if is_initial_post {
            let mut override_params = json!({
                "requestId": request_id,
                "method": "POST",
            });
            if let Some(post) = self.pending_post.as_mut() {
                post.consumed = true;
                let headers = build_post_headers(&p["request"]["headers"], &post.content_type);
                override_params["headers"] = Value::Array(headers);
                if !post.post_data.is_empty() {
                    override_params["postData"] = Value::String(STANDARD.encode(&post.post_data));
                }
            }
            self.send("Fetch.continueRequest", override_params).await?;
            return Ok(());
        }

        if challenge_asset || matches!(method, "GET" | "HEAD" | "POST") {
            self.send("Fetch.continueRequest", json!({"requestId": request_id}))
                .await?;
        } else {
            tracing::debug!(method, resource_type, "blocking disallowed request method");
            self.send(
                "Fetch.failRequest",
                json!({"requestId": request_id, "errorReason": "BlockedByClient"}),
            )
            .await?;
        }
        Ok(())
    }

    async fn handle_auth_required(&mut self, p: &Value) -> Result<()> {
        let request_id = p["requestId"].as_str().unwrap_or("");
        let source = p["authChallenge"]["source"].as_str().unwrap_or("");
        let creds = if source == "Proxy" && !self.auth_attempted.contains(request_id) {
            self.proxy
                .as_ref()
                .filter(|proxy| proxy.has_auth())
                .map(|proxy| {
                    (
                        proxy.username.clone().unwrap_or_default(),
                        proxy.password.clone().unwrap_or_default(),
                    )
                })
        } else {
            None
        };
        if let Some((username, password)) = creds {
            if self.auth_attempted.len() >= MAX_AUTH_ATTEMPT_TRACKING {
                self.auth_attempted.clear();
            }
            self.auth_attempted.insert(request_id.to_owned());
            let params = json!({
                "requestId": request_id,
                "authChallengeResponse": {
                    "response": "ProvideCredentials",
                    "username": username,
                    "password": password,
                }
            });
            self.send("Fetch.continueWithAuth", params).await?;
            return Ok(());
        }
        self.send(
            "Fetch.continueWithAuth",
            json!({
                "requestId": request_id,
                "authChallengeResponse": {
                    "response": "CancelAuth",
                }
            }),
        )
        .await?;
        Ok(())
    }

    async fn call_best_effort(&mut self, method: &str, params: Value) {
        let _ = self.call(method, params).await;
    }

    async fn eval_value(&mut self, expression: &str, await_promise: bool) -> Result<Value> {
        let mut params = json!({
            "expression": expression,
            "returnByValue": true,
        });
        if await_promise {
            params["awaitPromise"] = json!(true);
        }
        let result = self.call("Runtime.evaluate", params).await?;
        if result
            .get("exceptionDetails")
            .is_some_and(|details| details.is_object())
        {
            bail!("document evaluation failed");
        }
        Ok(result["result"]["value"].clone())
    }

    async fn eval_string(&mut self, expression: &str) -> Option<String> {
        match self.eval_value(expression, false).await {
            Ok(Value::String(text)) => Some(text),
            _ => None,
        }
    }

    async fn focus_page(&mut self) {
        self.call_best_effort("Page.bringToFront", json!({})).await;
        self.call_best_effort(
            "Emulation.setFocusEmulationEnabled",
            json!({"enabled": true}),
        )
        .await;
    }

    /// Fast path: locate the challenges.cloudflare.com child frame via
    /// Page.getFrameTree, resolve its owner element, and box it. This avoids
    /// the full pierced DOM.getDocument walk on large pages. Returns the
    /// checkbox click point (owner_x + 30, owner_center_y).
    async fn frame_tree_turnstile_box(&mut self) -> Option<(f64, f64)> {
        let tree = self.call("Page.getFrameTree", json!({})).await.ok()?;
        let frame_id = find_challenge_frame_id(&tree)?;
        // The cf-chl-widget placeholder exists before the challenge iframe
        // navigates; its box is not yet clickable. Only treat navigated
        // challenges.cloudflare.com frames as click targets.
        if !frame_tree_has_navigated_challenge(&tree) {
            return None;
        }
        let owner = self
            .call("DOM.getFrameOwner", json!({"frameId": frame_id}))
            .await
            .ok()?;
        let node_id = owner["backendNodeId"]
            .as_i64()
            .filter(|id| *id != 0)
            .or_else(|| owner["nodeId"].as_i64().filter(|id| *id != 0))?;
        // getFrameOwner returns a backendNodeId; getBoxModel accepts either
        // nodeId or backendNodeId. Try backendNodeId first.
        if let Ok(model) = self
            .call("DOM.getBoxModel", json!({"backendNodeId": node_id}))
            .await
        {
            if let Some(quad) = model["model"]["content"].as_array() {
                let coords: Vec<f64> = quad.iter().filter_map(Value::as_f64).collect();
                if let Some(pt) = box_center_from_quad(&coords) {
                    return Some(pt);
                }
            }
        }
        let model = self
            .call("DOM.getBoxModel", json!({"nodeId": node_id}))
            .await
            .ok()?;
        let quad = model["model"]["content"].as_array()?;
        let coords: Vec<f64> = quad.iter().filter_map(Value::as_f64).collect();
        box_center_from_quad(&coords)
    }

    async fn pierced_turnstile_box(&mut self) -> Option<(f64, f64)> {
        let document = self
            .call("DOM.getDocument", json!({"depth": -1, "pierce": true}))
            .await
            .ok()?;
        let node_id = find_turnstile_iframe_node_id(&document["root"])?;
        let model = self
            .call("DOM.getBoxModel", json!({"nodeId": node_id}))
            .await
            .ok()?;
        let quad = model["model"]["content"].as_array()?;
        let coords: Vec<f64> = quad.iter().filter_map(Value::as_f64).collect();
        box_center_from_quad(&coords)
    }

    async fn click_turnstile_checkbox(&mut self) -> bool {
        self.focus_page().await;
        let deadline = Instant::now() + Duration::from_secs(2);
        let mut next_pierced_at = Instant::now();
        let mut rect: Option<ClickRect> = None;
        let mut pierced: Option<(f64, f64)> = None;
        while Instant::now() < deadline && rect.is_none() && pierced.is_none() {
            // JS rect first (live layout, scroll-aware), then frame-tree owner
            // box (cheap, navigated frames only), pierced DOM walk last as a
            // throttled fallback — it costs 45-300ms per call on large pages.
            // Frame-tree must not pre-empt the JS rect: its owner box can be
            // stale for widgets that resize/move after navigation.
            if let Ok(value) = self
                .eval_value(turnstile::JS_TURNSTILE_IFRAME_RECT, false)
                .await
            {
                if let Value::String(raw) = value {
                    if let Ok(parsed) = serde_json::from_str::<Value>(&raw) {
                        rect = ClickRect::from_value(&parsed);
                    }
                }
            }
            if rect.is_none() && pierced.is_none() {
                pierced = self.frame_tree_turnstile_box().await;
                if pierced.is_some() {
                    break;
                }
            }
            if rect.is_none()
                && pierced.is_none()
                && Instant::now() >= next_pierced_at
            {
                pierced = self.pierced_turnstile_box().await;
                if pierced.is_some() {
                    break;
                }
                next_pierced_at = Instant::now()
                    + Duration::from_millis(turnstile::TURNSTILE_FAST_FRAME_PIERCED_FALLBACK_MS);
            }
            if rect.is_none() && pierced.is_none() {
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
        }
        let (x, y) = if let Some(rect) = rect {
            let (x, y) = rect.checkbox_point();
            (x + jitter(-2.0, 2.0), y + jitter(-1.0, 1.0))
        } else if let Some((x, y)) = pierced {
            (x + jitter(-2.0, 2.0), y + jitter(-1.0, 1.0))
        } else {
            return false;
        };
        if std::env::var_os("DISPLAY").is_some() {
            if let Some(raw) = self
                .eval_string(
                    "JSON.stringify({sx: window.screenX, sy: window.screenY, dx: window.outerWidth - window.innerWidth, dy: window.outerHeight - window.innerHeight})",
                )
                .await
            {
                if let Ok(geo) = serde_json::from_str::<Value>(&raw) {
                    let sx = geo.get("sx").and_then(Value::as_f64).unwrap_or(0.0)
                        + geo.get("dx").and_then(Value::as_f64).unwrap_or(0.0)
                        + x;
                    let sy = geo.get("sy").and_then(Value::as_f64).unwrap_or(0.0)
                        + geo.get("dy").and_then(Value::as_f64).unwrap_or(0.0)
                        + y;
                    let sx_arg = format!("{}", sx.round() as i64);
                    let sy_arg = format!("{}", sy.round() as i64);
                    if let Ok(Ok(output)) = tokio::time::timeout(
                        Duration::from_secs(3),
                        Command::new("xdotool")
                            .args([
                                "mousemove",
                                sx_arg.as_str(),
                                sy_arg.as_str(),
                                "sleep",
                                "0.03",
                                "click",
                                "1",
                            ])
                            .output(),
                    )
                    .await
                    {
                        if output.status.success() {
                            return true;
                        }
                    }
                }
            }
        }
        let start_x = x - jitter_range(40.0, 90.0);
        let start_y = y + jitter(-25.0, 25.0);
        let ctrl_x = (start_x + x) / 2.0 + jitter(-15.0, 15.0);
        let ctrl_y = (start_y + y) / 2.0 + jitter(-20.0, 20.0);
        for step in 1..=6 {
            let t = step as f64 / 6.0;
            let mx = (1.0 - t).powi(2) * start_x + 2.0 * (1.0 - t) * t * ctrl_x + t * t * x;
            let my = (1.0 - t).powi(2) * start_y + 2.0 * (1.0 - t) * t * ctrl_y + t * t * y;
            if self
                .call(
                    "Input.dispatchMouseEvent",
                    json!({"type": "mouseMoved", "x": mx, "y": my}),
                )
                .await
                .is_err()
            {
                return false;
            }
            tokio::time::sleep(Duration::from_millis(30)).await;
        }
        let pressed = self
            .call(
                "Input.dispatchMouseEvent",
                json!({
                    "type": "mousePressed", "x": x, "y": y,
                    "button": "left", "buttons": 1, "clickCount": 1
                }),
            )
            .await;
        let released = self
            .call(
                "Input.dispatchMouseEvent",
                json!({
                    "type": "mouseReleased", "x": x, "y": y,
                    "button": "left", "buttons": 0, "clickCount": 1
                }),
            )
            .await;
        let pressed_ok = pressed.is_ok();
        let released_ok = released.is_ok();
        pressed_ok && released_ok
    }

    async fn click_verify(&mut self, tabs: u32) -> bool {
        if self.click_turnstile_checkbox().await {
            return true;
        }
        for _ in 0..tabs {
            let _ = self
                .call(
                    "Input.dispatchKeyEvent",
                    json!({
                        "type": "keyDown", "key": "Tab", "code": "Tab",
                        "windowsVirtualKeyCode": 9, "nativeVirtualKeyCode": 9
                    }),
                )
                .await;
            let _ = self
                .call(
                    "Input.dispatchKeyEvent",
                    json!({
                        "type": "keyUp", "key": "Tab", "code": "Tab",
                        "windowsVirtualKeyCode": 9, "nativeVirtualKeyCode": 9
                    }),
                )
                .await;
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        let _ = self
            .call(
                "Input.dispatchKeyEvent",
                json!({
                    "type": "keyDown", "key": " ", "code": "Space",
                    "windowsVirtualKeyCode": 32, "nativeVirtualKeyCode": 32
                }),
            )
            .await;
        let _ = self
            .call(
                "Input.dispatchKeyEvent",
                json!({
                    "type": "keyUp", "key": " ", "code": "Space",
                    "windowsVirtualKeyCode": 32, "nativeVirtualKeyCode": 32
                }),
            )
            .await;
        let _ = self
            .eval_value(turnstile::JS_VERIFY_HUMAN_BUTTON, false)
            .await;
        false
    }

    async fn read_turnstile_token(&mut self) -> String {
        self.eval_string(turnstile::JS_READ_TURNSTILE_TOKEN)
            .await
            .unwrap_or_default()
    }

    async fn inject_turnstile_token(&mut self, token: &str) -> Result<()> {
        let literal = serde_json::to_string(token)?;
        let expression = format!(
            "document.querySelector(\"input[name='cf-turnstile-response']\").value = {literal}"
        );
        self.eval_value(&expression, false).await.map(|_| ())
    }

    async fn wait_turnstile_token(&mut self, wait_ms: u64) -> Option<String> {
        let js = turnstile::turnstile_wait_js(wait_ms);
        match self.eval_value(&js, true).await {
            Ok(Value::String(token)) if !token.is_empty() => Some(token),
            _ => None,
        }
    }

    async fn submit_turnstile_owner_form(
        &mut self,
        deadline: Option<Instant>,
        max_wait: Duration,
    ) -> &'static str {
        let initial_url = self
            .eval_string("window.location.href")
            .await
            .unwrap_or_default();
        let mut wait_deadline = Instant::now() + max_wait;
        if let Some(limit) = deadline {
            if limit < wait_deadline {
                wait_deadline = limit;
            }
        }
        loop {
            if let Some(limit) = deadline {
                if Instant::now() >= limit {
                    return "budget";
                }
            }
            let state = match self
                .eval_value(turnstile::JS_OWNER_FORM_STATE, false)
                .await
            {
                Ok(value) => SubmitState::from_value(&value),
                Err(_) => return "proceeded",
            };
            let Some(current_url) = self.eval_string("window.location.href").await else {
                return "proceeded";
            };
            if current_url != initial_url {
                return "proceeded";
            }
            let Some(info) = state else {
                return "proceeded";
            };
            if !info.present || !info.attached || !info.has_value() {
                return "proceeded";
            }
            if Instant::now() >= wait_deadline {
                if let Some(limit) = deadline {
                    if Instant::now() >= limit {
                        return "budget";
                    }
                }
                break;
            }
            tokio::time::sleep(Duration::from_millis(150)).await;
        }
        if let Some(limit) = deadline {
            if Instant::now() >= limit {
                return "budget";
            }
        }
        let outcome = match self.eval_value(turnstile::JS_OWNER_FORM_SUBMIT, false).await {
            Ok(Value::String(text)) => text,
            _ => return "no-owner",
        };
        match outcome.as_str() {
            "submitted" | "submitted-event" | "submit-canceled" => "submitted",
            "no-input" => "proceeded",
            _ => "no-owner",
        }
    }

    async fn install_turnstile_event_hook(&mut self) -> Option<String> {
        let result = self
            .call(
                "Page.addScriptToEvaluateOnNewDocument",
                json!({"source": turnstile::JS_TURNSTILE_EVENT_HOOK}),
            )
            .await
            .ok()?;
        result["identifier"].as_str().map(str::to_owned)
    }

    async fn remove_turnstile_event_hook(&mut self, identifier: &str) {
        let _ = self
            .call(
                "Page.removeScriptToEvaluateOnNewDocument",
                json!({"identifier": identifier}),
            )
            .await;
    }

    async fn turnstile_event_state(&mut self) -> Option<TurnstileEventState> {
        let value = self
            .eval_value(turnstile::JS_EVENT_STATE, false)
            .await
            .ok()?;
        TurnstileEventState::from_value(&value)
    }

    async fn turnstile_click_state(&mut self) -> (bool, bool) {
        let js = turnstile::turnstile_click_state_js();
        if let Ok(value) = self.eval_value(&js, false).await {
            if let Some(state) = ClickState::from_value(&value) {
                let mut present = state.present;
                let verifying = state.verifying;
                if !present && !verifying {
                    present = self.pierced_turnstile_box().await.is_some();
                }
                return (present, verifying);
            }
        }
        (false, false)
    }

    async fn sitekey(&mut self) -> String {
        self.eval_string(turnstile::JS_SITEKEY)
            .await
            .unwrap_or_default()
    }

    async fn turnstile_selector_match(&mut self) -> Option<String> {
        let js = turnstile::turnstile_selector_match_js();
        if let Ok(Value::String(matched)) = self.eval_value(&js, false).await {
            if TURNSTILE_SELECTORS.contains(&matched.as_str()) {
                return Some(matched);
            }
            if matched.is_empty() {
                return None;
            }
        }
        for selector in TURNSTILE_SELECTORS {
            let literal = serde_json::to_string(selector).unwrap_or_else(|_| "\"\"".to_owned());
            let expression = format!("Boolean(document.querySelector({literal}))");
            if let Ok(Value::Bool(true)) = self.eval_value(&expression, false).await {
                return Some((*selector).to_owned());
            }
        }
        None
    }

    async fn challenge_selector_match(&mut self) -> Option<String> {
        let js = turnstile::challenge_selector_match_js();
        if let Ok(Value::String(matched)) = self.eval_value(&js, false).await {
            if CHALLENGE_SELECTORS.contains(&matched.as_str()) {
                return Some(matched);
            }
            if matched.is_empty() {
                return None;
            }
        }
        for selector in CHALLENGE_SELECTORS {
            let literal = serde_json::to_string(selector).unwrap_or_else(|_| "\"\"".to_owned());
            let expression = format!("Boolean(document.querySelector({literal}))");
            if let Ok(Value::Bool(true)) = self.eval_value(&expression, false).await {
                return Some((*selector).to_owned());
            }
        }
        None
    }

    async fn has_cf_clearance(&mut self, url: &str) -> bool {
        let Ok(parsed) = Url::parse(url) else {
            return false;
        };
        let Some(host) = parsed.host_str().map(|h| h.to_ascii_lowercase()) else {
            return false;
        };
        let Ok(result) = self
            .call("Network.getCookies", json!({"urls": [url]}))
            .await
        else {
            return false;
        };
        let Some(cookies) = result["cookies"].as_array() else {
            return false;
        };
        let now = unix_now_secs();
        for cookie in cookies {
            if !cookie
                .get("name")
                .and_then(Value::as_str)
                .is_some_and(|name| name.eq_ignore_ascii_case("cf_clearance"))
            {
                continue;
            }
            if cookie
                .get("value")
                .and_then(Value::as_str)
                .map_or(true, |value| value.is_empty())
            {
                continue;
            }
            let raw_domain = cookie
                .get("domain")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_ascii_lowercase();
            if raw_domain.is_empty() {
                continue;
            }
            let domain_cookie = raw_domain.starts_with('.');
            let domain = raw_domain.trim_start_matches('.');
            if domain.is_empty() {
                continue;
            }
            if host != domain && !(domain_cookie && host.ends_with(&format!(".{domain}"))) {
                continue;
            }
            if let Some(expires) = cookie.get("expires").and_then(Value::as_f64) {
                if expires > 0.0 && expires < now {
                    continue;
                }
            }
            return true;
        }
        false
    }

    async fn page_snapshot(&mut self) -> PageSnapshot {
        let js = turnstile::page_snapshot_js();
        if let Ok(value) = self.eval_value(&js, false).await {
            if let Some(snapshot) = PageSnapshot::from_value(&value) {
                return snapshot;
            }
        }
        PageSnapshot {
            title: self
                .eval_string("document.title")
                .await
                .unwrap_or_default(),
            denied_sel: None,
            challenge_sel: None,
        }
    }

    async fn classify_challenge(&mut self, title: &str) -> ChallengeType {
        if title.trim().eq_ignore_ascii_case("ddos-guard") {
            return ChallengeType::DdosGuard;
        }
        if self.turnstile_selector_match().await.is_some() {
            return ChallengeType::Turnstile;
        }
        if self.pierced_turnstile_box().await.is_some() {
            return ChallengeType::Turnstile;
        }
        ChallengeType::Js
    }

    async fn challenge_scripts_gone(&mut self) -> bool {
        match self
            .eval_value(turnstile::JS_CHALLENGE_SCRIPTS_GONE, false)
            .await
        {
            Ok(Value::Bool(gone)) => gone,
            _ => false,
        }
    }

    async fn page_is_challenge(&mut self) -> bool {
        let Ok(value) = self
            .eval_value(turnstile::JS_PAGE_IS_CHALLENGE, false)
            .await
        else {
            return false;
        };
        let Some(info) = PageChallengeState::from_value(&value) else {
            return false;
        };
        if turnstile::title_looks_like_challenge(&info.title) {
            return true;
        }
        if !info.scripts_gone {
            return true;
        }
        if info.has_structural {
            return true;
        }
        info.near_empty && (info.has_script_marker || info.has_passive)
    }

    async fn has_passive_cf_artifacts(&mut self) -> bool {
        match self
            .eval_value(turnstile::JS_PASSIVE_CF_ARTIFACTS, false)
            .await
        {
            Ok(Value::Bool(present)) => present,
            _ => false,
        }
    }

    async fn wait_page_ready(&mut self, deadline: Instant, max_wait: Duration) {
        let now = Instant::now();
        let limit = max_wait.min(deadline.saturating_duration_since(now));
        if limit.is_zero() {
            return;
        }
        let end = now + limit;
        let mut stable_rounds = 0u32;
        let mut last_len: Option<u64> = None;
        loop {
            let now = Instant::now();
            if now >= end || now >= deadline {
                return;
            }
            let state = match self
                .eval_value(turnstile::JS_WAIT_PAGE_READY, false)
                .await
            {
                Ok(value) => PageReadyState::from_value(&value),
                Err(_) => return,
            };
            if let Some(info) = state {
                if info.ready_state.eq_ignore_ascii_case("complete") {
                    return;
                }
                if last_len == Some(info.len) && info.len != 0 {
                    stable_rounds += 1;
                    if stable_rounds >= 2 {
                        return;
                    }
                } else {
                    stable_rounds = 0;
                    last_len = Some(info.len);
                }
            }
            let now = Instant::now();
            if now >= end || now >= deadline {
                return;
            }
            let remaining = end
                .saturating_duration_since(now)
                .min(deadline.saturating_duration_since(now));
            if remaining.is_zero() {
                return;
            }
            tokio::time::sleep(Duration::from_millis(100).min(remaining)).await;
        }
    }

    async fn navigate_to(&mut self, url: &str, deadline: Option<Instant>) -> Result<()> {
        self.status = None;
        self.headers.clear();
        self.loaded = false;
        let nav = self.call("Page.navigate", json!({"url": url})).await?;
        if nav.get("errorText").is_some() {
            bail!("navigation failed");
        }
        while !self.loaded {
            if let Some(limit) = deadline {
                let now = Instant::now();
                if now >= limit {
                    bail!("navigation deadline exceeded");
                }
                let wait = limit
                    .saturating_duration_since(now)
                    .min(Duration::from_secs(5));
                match tokio::time::timeout(wait, self.next()).await {
                    Ok(result) => {
                        result?;
                    }
                    Err(_) => bail!("navigation load timed out"),
                }
            } else {
                self.next().await?;
            }
        }
        Ok(())
    }

    async fn wait_loaded(&mut self, event_hook_id: &mut Option<String>) -> Result<()> {
        while !self.loaded {
            if let Err(err) = self.next().await {
                if let Some(identifier) = event_hook_id.take() {
                    self.remove_turnstile_event_hook(&identifier).await;
                }
                return Err(err);
            }
        }
        Ok(())
    }

    async fn get_turnstile_token(
        &mut self,
        tabs: u32,
        url: &str,
        deadline: Instant,
        anonymous: bool,
    ) -> Result<String> {
        let runtime = self.config.turnstile.clone();
        let sitekey = self.sitekey().await;
        if !sitekey.is_empty() {
            if let Some(cached) = runtime.tokens.get(&sitekey, url, anonymous) {
                let _ = self.inject_turnstile_token(&cached).await;
                return Ok(cached);
            }
        }
        let current_value = self.read_turnstile_token().await;
        let mut verify_clicks: u32 = 0;
        let mut miss_retries: u32 = 0;
        loop {
            let mut expired = Instant::now() >= deadline;
            let mut did_click = false;
            if !expired && verify_clicks < TURNSTILE_CLICK_MAX && miss_retries < 8 {
                let remaining = deadline.saturating_duration_since(Instant::now());
                match tokio::time::timeout(
                    remaining.max(Duration::from_millis(1)),
                    self.click_verify(tabs),
                )
                .await
                {
                    Ok(clicked) => did_click = clicked,
                    Err(_) => expired = true,
                }
                if did_click {
                    verify_clicks += 1;
                } else {
                    miss_retries += 1;
                }
            }
            let cap_ms = if did_click {
                if verify_clicks == 1 {
                    3_500u64
                } else {
                    7_000u64
                }
            } else if !expired && verify_clicks < TURNSTILE_CLICK_MAX && miss_retries < 8 {
                350u64
            } else {
                3_500u64
            };
            let remaining_ms = deadline
                .saturating_duration_since(Instant::now())
                .as_millis()
                .min(u64::MAX as u128) as u64;
            let wait_ms = 100u64.max(cap_ms.min(remaining_ms));
            let token_value = self.wait_turnstile_token(wait_ms).await.unwrap_or_default();
            if !token_value.is_empty() && token_value != current_value {
                if !sitekey.is_empty() {
                    runtime
                        .tokens
                        .put(&sitekey, url, &token_value, anonymous);
                }
                return Ok(token_value);
            }
            if expired {
                return Err(challenge_failure(
                    "turnstile_unsolved",
                    MSG_TURNSTILE_UNSOLVED_CLICK,
                ));
            }
            let _ = self.eval_value(turnstile::JS_FOCUS_RESET, false).await;
        }
    }

    async fn resolve_turnstile_widget(
        &mut self,
        tabs: u32,
        url: &str,
        deadline: Instant,
        anonymous: bool,
    ) -> Result<Option<String>> {
        let runtime = self.config.turnstile.clone();
        let poll_end = (Instant::now() + Duration::from_millis(10_000)).min(deadline);
        let mut found = false;
        while Instant::now() < poll_end && !found {
            if self.turnstile_selector_match().await.is_some() {
                found = true;
                break;
            }
            if Instant::now() >= deadline {
                break;
            }
            tokio::time::sleep(Duration::from_millis(150)).await;
        }
        if !found {
            return Ok(None);
        }
        if runtime.has_solver() {
            let sitekey = self.sitekey().await;
            if !sitekey.is_empty() {
                let mut token = runtime.tokens.get(&sitekey, url, anonymous);
                if token.is_none() {
                    token = runtime
                        .solver
                        .solve_turnstile(&sitekey, url, Some(deadline))
                        .await;
                }
                if let Some(token) = token {
                    runtime.tokens.put(&sitekey, url, &token, anonymous);
                    if self.inject_turnstile_token(&token).await.is_ok() {
                        let _ = self
                            .submit_turnstile_owner_form(
                                Some(deadline),
                                Duration::from_secs(3),
                            )
                            .await;
                        return Ok(Some(token));
                    }
                }
            }
        }
        let token = self.get_turnstile_token(tabs, url, deadline, anonymous).await?;
        Ok(Some(token))
    }

    async fn resolve_after_navigation(
        &mut self,
        opts: &RenderOptions,
        deadline: Instant,
        event_hook_id: &mut Option<String>,
    ) -> Result<Option<String>> {
        let mut turnstile_token = None;
        if opts.method == RequestMethod::Get {
            if let Some(tabs) = opts.tabs_till_verify {
                turnstile_token = self
                    .resolve_turnstile_widget(
                        tabs,
                        &opts.url,
                        deadline,
                        opts.turnstile_anonymous,
                    )
                    .await?;
            }
        }
        if let Some(token) = self
            .solve_challenge(opts, deadline, event_hook_id)
            .await?
        {
            turnstile_token = Some(token);
        }
        Ok(turnstile_token)
    }

    async fn solve_challenge(
        &mut self,
        opts: &RenderOptions,
        deadline: Instant,
        event_hook_id: &mut Option<String>,
    ) -> Result<Option<String>> {
        let runtime = self.config.turnstile.clone();
        let request_url = opts.url.as_str();
        let snapshot = self.page_snapshot().await;
        let page_title = snapshot.title.clone();
        for title in ACCESS_DENIED_TITLES {
            if !page_title.is_empty() && page_title.starts_with(title) {
                return Err(challenge_failure("ip_banned", MSG_IP_BANNED));
            }
        }
        if snapshot.denied_sel.is_some() {
            return Err(challenge_failure("ip_banned", MSG_IP_BANNED));
        }
        let mut challenge_found = turnstile::title_looks_like_challenge(&page_title);
        if !challenge_found && snapshot.challenge_sel.is_some() {
            challenge_found = true;
        }
        if !challenge_found {
            if self.has_passive_cf_artifacts().await {
                let grace = Duration::from_secs(5).min(deadline.saturating_duration_since(Instant::now()));
                let grace_end = Instant::now() + grace;
                while Instant::now() < grace_end {
                    if self.has_cf_clearance(request_url).await {
                        return Ok(None);
                    }
                    let now = Instant::now();
                    if now >= grace_end {
                        break;
                    }
                    let remaining = grace_end.saturating_duration_since(now);
                    if remaining.is_zero() {
                        break;
                    }
                    tokio::time::sleep(remaining.min(Duration::from_millis(150))).await;
                }
            }
            return Ok(None);
        }

        let has_solver = runtime.has_solver();
        let challenge_type = self.classify_challenge(&page_title).await;
        let clearance_at_start = self.has_cf_clearance(request_url).await;
        tracing::debug!(
            challenge_type = ?challenge_type,
            has_solver,
            clearance_at_start,
            event_hook = event_hook_id.is_some(),
            "challenge solve starting"
        );
        self.wait_page_ready(deadline, Duration::from_secs(2)).await;
        let mut clearance_persist_since: Option<Instant> = None;
        let mut stale_clearance_reload_done = false;
        let mut attempt: u32 = 0;
        let mut last_click_at: Option<Instant> = None;
        let mut verify_clicks: u32 = 0;
        let turnstile_event_gate = event_hook_id.is_some();
        let mut turnstile_interactive_ready = false;
        let mut turnstile_interactive_ended = false;
        let mut next_click_at: Option<Instant> = Some(if turnstile_event_gate {
            Instant::now() + Duration::from_millis(TURNSTILE_INTERACTIVE_FALLBACK_DELAY_MS)
        } else {
            Instant::now() + Duration::from_millis(TURNSTILE_CLICK_FIRST_DELAY_MS)
        });
        let mut turnstile_token: Option<String> = None;

        loop {
            attempt += 1;
            let current_title = self.eval_string("document.title").await.unwrap_or_default();
            let title_is_challenge = CHALLENGE_TITLES
                .iter()
                .any(|title| title.eq_ignore_ascii_case(current_title.trim()));
            if !title_is_challenge {
                let token_value = self.read_turnstile_token().await;
                if !token_value.is_empty() {
                    turnstile_token = Some(token_value);
                    break;
                }
            }
            if !title_is_challenge
                && !clearance_at_start
                && self.has_cf_clearance(request_url).await
            {
                break;
            }
            if !title_is_challenge {
                clearance_persist_since = None;
            } else {
                let has_clearance = self.has_cf_clearance(request_url).await;
                if has_clearance {
                    if clearance_persist_since.is_none() {
                        clearance_persist_since = Some(Instant::now());
                    } else if !stale_clearance_reload_done
                        && clearance_persist_since
                            .is_some_and(|since| since.elapsed() >= Duration::from_secs(5))
                    {
                        let now = Instant::now();
                        let recently_clicked = last_click_at.is_some_and(|last| {
                            now.saturating_duration_since(last)
                                < Duration::from_millis(TURNSTILE_CLICK_RETRY_DELAY_MS)
                        });
                        let mut verifying = false;
                        if !recently_clicked && now < deadline {
                            let (_, state_verifying) = self.turnstile_click_state().await;
                            verifying = state_verifying;
                        }
                        if recently_clicked || verifying {
                            clearance_persist_since = Some(Instant::now());
                        } else if now < deadline {
                            stale_clearance_reload_done = true;
                            clearance_persist_since = None;
                            if self.navigate_to(request_url, Some(deadline)).await.is_ok() {
                                self.focus_page().await;
                                self.wait_page_ready(deadline, Duration::from_secs(2)).await;
                            }
                            continue;
                        }
                    }
                } else {
                    clearance_persist_since = None;
                }
            }
            if Instant::now() >= deadline {
                let final_title = self.eval_string("document.title").await.unwrap_or_default();
                let final_type = self.classify_challenge(&final_title).await;
                return Err(unsolved_failure(final_type, has_solver));
            }

            tokio::time::sleep(Duration::from_millis(100)).await;
            let current_title = match self.eval_string("document.title").await {
                Some(title) => title,
                None => {
                    let retry_end = (Instant::now() + Duration::from_secs(2)).min(deadline);
                    let mut recovered = None;
                    while Instant::now() < retry_end && Instant::now() < deadline {
                        tokio::time::sleep(Duration::from_millis(100)).await;
                        if let Some(title) = self.eval_string("document.title").await {
                            recovered = Some(title);
                            break;
                        }
                    }
                    match recovered {
                        Some(title) => title,
                        None => continue,
                    }
                }
            };
            let title_changed = !CHALLENGE_TITLES
                .iter()
                .any(|title| title.eq_ignore_ascii_case(current_title.trim()));
            if title_changed {
                let selectors_absent = self.challenge_selector_match().await.is_none();
                if selectors_absent && self.challenge_scripts_gone().await {
                    let now = Instant::now();
                    let grace = deadline
                        .saturating_duration_since(now)
                        .min(Duration::from_secs(5));
                    let grace_end = now + grace;
                    while !(!clearance_at_start && self.has_cf_clearance(request_url).await) {
                        let now = Instant::now();
                        if now >= grace_end || now >= deadline {
                            break;
                        }
                        let remaining = grace_end.saturating_duration_since(now);
                        if remaining.is_zero() {
                            break;
                        }
                        tokio::time::sleep(Duration::from_millis(100).min(remaining)).await;
                    }
                    break;
                }
            }

            let now = Instant::now();
            if turnstile_event_gate
                && !(turnstile_interactive_ready && turnstile_interactive_ended)
            {
                if let Some(event_state) = self.turnstile_event_state().await {
                    if event_state.begin && !turnstile_interactive_ready {
                        turnstile_interactive_ready = true;
                        next_click_at = Some(now);
                    }
                    if event_state.end && !turnstile_interactive_ended {
                        turnstile_interactive_ended = true;
                        if verify_clicks > 0 {
                            if let Some(last) = last_click_at {
                                let candidate = last
                                    + Duration::from_millis(TURNSTILE_CLICK_RETRY_DELAY_MS);
                                next_click_at = Some(match next_click_at {
                                    Some(existing) if existing > candidate => existing,
                                    _ => candidate,
                                });
                            }
                        }
                    }
                }
            }
            if verify_clicks >= TURNSTILE_CLICK_MAX {
                // click budget spent
            } else if next_click_at.is_some_and(|next| now < next) {
                // click rate-limited
            } else {
                let (turnstile_present, verifying) = self.turnstile_click_state().await;
                if !turnstile_present || verifying {
                    next_click_at = Some(
                        Instant::now() + Duration::from_millis(TURNSTILE_CLICK_ABSENT_DELAY_MS),
                    );
                } else {
                    let remaining = deadline.saturating_duration_since(Instant::now());
                    let interactive_short = turnstile_event_gate
                        && turnstile_interactive_ready
                        && !turnstile_interactive_ended;
                    if remaining.is_zero() {
                        last_click_at = Some(Instant::now());
                        let delay = if interactive_short {
                            TURNSTILE_INTERACTIVE_RETRY_DELAY_MS
                        } else {
                            TURNSTILE_CLICK_RETRY_DELAY_MS
                        };
                        next_click_at = Some(Instant::now() + Duration::from_millis(delay));
                    } else {
                        match tokio::time::timeout(remaining, self.click_verify(1)).await {
                            Ok(did_click) => {
                                if did_click {
                                    let clicked_at = Instant::now();
                                    last_click_at = Some(clicked_at);
                                    verify_clicks += 1;
                                    let delay = if interactive_short {
                                        TURNSTILE_INTERACTIVE_RETRY_DELAY_MS
                                    } else {
                                        TURNSTILE_CLICK_RETRY_DELAY_MS
                                    };
                                    next_click_at = Some(clicked_at + Duration::from_millis(delay));
                                } else {
                                    let delay = if interactive_short {
                                        TURNSTILE_INTERACTIVE_RETRY_DELAY_MS
                                    } else {
                                        TURNSTILE_CLICK_ABSENT_DELAY_MS
                                    };
                                    next_click_at = Some(Instant::now() + Duration::from_millis(delay));
                                }
                            }
                            Err(_) => {
                                let clicked_at = Instant::now();
                                last_click_at = Some(clicked_at);
                                let delay = if interactive_short {
                                    TURNSTILE_INTERACTIVE_RETRY_DELAY_MS
                                } else {
                                    TURNSTILE_CLICK_RETRY_DELAY_MS
                                };
                                next_click_at = Some(clicked_at + Duration::from_millis(delay));
                            }
                        }
                    }
                }
            }

            if attempt % 3 == 0 && has_solver {
                let sitekey = self.sitekey().await;
                if !sitekey.is_empty() {
                    let mut token = runtime.tokens.get(
                        &sitekey,
                        request_url,
                        opts.turnstile_anonymous,
                    );
                    if token.is_none() {
                        token = runtime
                            .solver
                            .solve_turnstile(&sitekey, request_url, Some(deadline))
                            .await;
                    }
                    if let Some(token) = token {
                        runtime.tokens.put(
                            &sitekey,
                            request_url,
                            &token,
                            opts.turnstile_anonymous,
                        );
                        if self.inject_turnstile_token(&token).await.is_ok() {
                            let _ = self
                                .submit_turnstile_owner_form(
                                    Some(deadline),
                                    Duration::from_secs(3),
                                )
                                .await;
                            turnstile_token = Some(token);
                        }
                    }
                }
            }
        }

        if let Some(identifier) = event_hook_id.take() {
            self.remove_turnstile_event_hook(&identifier).await;
        }
        if opts.method != RequestMethod::Post
            && !(challenge_type == ChallengeType::Turnstile && turnstile_token.is_some())
        {
            let mut still_challenge = self.page_is_challenge().await;
            if still_challenge {
                let settle = deadline
                    .saturating_duration_since(Instant::now())
                    .min(Duration::from_millis(350));
                let settle_end = Instant::now() + settle;
                while Instant::now() < settle_end {
                    tokio::time::sleep(Duration::from_millis(50)).await;
                    still_challenge = self.page_is_challenge().await;
                    if !still_challenge {
                        break;
                    }
                }
            }
            if still_challenge {
                let _ = self.navigate_to(request_url, Some(deadline)).await;
                still_challenge = self.page_is_challenge().await;
            }
            if still_challenge {
                let final_title = self.eval_string("document.title").await.unwrap_or_default();
                let final_type = self.classify_challenge(&final_title).await;
                return Err(unsolved_failure(final_type, has_solver));
            }
        }
        if runtime.solve_wait_secs > 0 {
            let wait = Duration::from_secs(runtime.solve_wait_secs)
                .min(deadline.saturating_duration_since(Instant::now()));
            if !wait.is_zero() {
                tokio::time::sleep(wait).await;
            }
        }
        Ok(turnstile_token)
    }

    async fn call(&mut self, method: &str, params: Value) -> Result<Value> {
        let id = self.send(method, params).await?;
        loop {
            let mut msg = self.next().await?;
            if msg["id"].as_u64() == Some(id) {
                ensure!(
                    msg.get("error").is_none(),
                    "Chrome command failed: {method}"
                );
                return Ok(msg["result"].take());
            }
        }
    }

    // Send independent setup commands together. Chrome can reply out of order.
    // Never navigate until every command (including Fetch.enable) succeeded.
    async fn enable_page(&mut self) -> Result<Value> {
        let handle_auth = self.proxy.as_ref().is_some_and(ResolvedProxy::has_auth);
        let mut commands = vec![
            ("Page.enable", json!({})),
            ("Network.enable", json!({})),
            ("Network.setBypassServiceWorker", json!({"bypass": true})),
            (
                "Emulation.setDeviceMetricsOverride",
                json!({
                    "width": 1919,
                    "height": 992,
                    "screenWidth": 1920,
                    "screenHeight": 1080,
                    "deviceScaleFactor": 1,
                    "mobile": false,
                }),
            ),
            (
                "Fetch.enable",
                json!({
                    "patterns": [{"urlPattern": "*", "requestStage": "Request"}],
                    "handleAuthRequests": handle_auth,
                }),
            ),
            ("Page.getFrameTree", json!({})),
        ];
        if self.config.ignore_cert_errors {
            commands.push(("Security.setIgnoreCertificateErrors", json!({"ignore": true})));
        }
        let mut pending = Vec::with_capacity(commands.len());
        for (method, params) in commands {
            pending.push((self.send(method, params).await?, method));
        }
        let mut tree = Value::Null;
        while !pending.is_empty() {
            let mut msg = self.next().await?;
            let Some(id) = msg["id"].as_u64() else {
                continue;
            };
            if let Some(idx) = pending.iter().position(|(n, _)| *n == id) {
                let (_, method) = pending.swap_remove(idx);
                ensure!(
                    msg.get("error").is_none(),
                    "Chrome command failed: {method}"
                );
                if method == "Page.getFrameTree" {
                    tree = msg["result"].take();
                }
            }
        }
        Ok(tree)
    }

    async fn validate_request_preflight(&self, opts: &RenderOptions) -> Result<(Url, Map<String, Value>, String, Vec<Value>)> {
        ensure!(
            self.matches_proxy(opts.proxy.as_ref())?,
            "requested proxy does not match browser proxy"
        );
        ensure!(
            origin_allowed(&self.config.origins, self.config.allow_all_origins, &opts.url),
            "URL is outside the configured origins"
        );
        let target_url = if !self.config.allow_private_urls && self.proxy.is_none() {
            tokio::time::timeout(
                Duration::from_secs(5),
                ssrf::validate_url_resolved(&opts.url, false),
            )
            .await
            .context("URL DNS resolution timed out")??
        } else {
            ssrf::validate_url(&opts.url, self.config.allow_private_urls)?
        };
        if opts.method == RequestMethod::Get && opts.post_data.is_some() {
            bail!("post_data is only supported for POST requests");
        }
        if let Some(ref ua) = opts.user_agent {
            ensure!(!has_crlf_or_nul(ua), "invalid user_agent");
        }
        let (extra_headers, content_type) =
            prepare_headers(opts.headers.as_ref(), opts.method == RequestMethod::Post)?;
        let cdp_cookies = match opts.cookies.as_deref() {
            Some(list) if !list.is_empty() => build_cdp_cookies(list, &target_url)?,
            _ => Vec::new(),
        };
        Ok((target_url, extra_headers, content_type, cdp_cookies))
    }

    pub async fn prepare(&mut self) -> Result<()> {
        ensure!(
            self.prepared.is_none() && self.session.is_none(),
            "tab already allocated"
        );
        self.status = None;
        self.headers.clear();
        self.loaded = false;
        let res: Result<Prepared> = async {
            let start = Instant::now();
            let context = self
                .call(
                    "Target.createBrowserContext",
                    json!({"disposeOnDetach": true}),
                )
                .await?;
            let id = context["browserContextId"]
                .as_str()
                .context("missing context id")?
                .to_owned();
            let created = Instant::now();
            let options = json!({"url": "about:blank", "browserContextId": id, "newWindow": true});
            let target = self.call("Target.createTarget", options).await?;
            let opened = Instant::now();
            let attached = self
                .call(
                    "Target.attachToTarget",
                    json!({"targetId": target["targetId"], "flatten": true}),
                )
                .await?;
            self.session = Some(
                attached["sessionId"]
                    .as_str()
                    .context("missing tab session")?
                    .to_owned(),
            );
            let tree = self.enable_page().await?;
            self.frame = tree["frameTree"]["frame"]["id"]
                .as_str()
                .context("missing frame")?
                .to_owned();
            Ok(Prepared {
                context_id: id,
                context_us: (created - start).as_micros(),
                target_us: (opened - created).as_micros(),
                setup_us: opened.elapsed().as_micros(),
            })
        }
        .await;
        match res {
            Ok(tab) => {
                self.prepared = Some(tab);
                Ok(())
            }
            Err(err) => {
                self.session = None;
                self.frame.clear();
                self.healthy = false;
                Err(err)
            }
        }
    }

    pub async fn render(&mut self, opts: &RenderOptions) -> Result<Solution> {
        let render_start = Instant::now();
        let (target_url, extra_headers, content_type, cdp_cookies) =
            self.validate_request_preflight(opts).await?;
        let prebuilt = self.prepared.is_some();
        if !prebuilt {
            self.prepare().await?;
        }
        let tab = self.prepared.take().context("missing fresh tab")?;
        let default_ua = self.ua.clone();
        let mut applied_ua = default_ua.clone();
        let mut ignore_certs_active = self.config.ignore_cert_errors;
        let render_res = self
            .render_on_active_session(
                opts,
                &target_url,
                extra_headers,
                content_type,
                cdp_cookies,
                &default_ua,
                &mut applied_ua,
                &mut ignore_certs_active,
            )
            .await;
        self.clear_render_state();
        self.session = None;
        self.frame.clear();
        let (solution, timings) = match render_res {
            Ok(out) => out,
            Err(err) => {
                let classified = err.downcast_ref::<ChallengeFailure>().is_some();
                if classified {
                    self.call_best_effort(
                        "Target.disposeBrowserContext",
                        json!({"browserContextId": tab.context_id}),
                    )
                    .await;
                } else {
                    self.healthy = false;
                }
                return Err(err);
            }
        };
        let dispose_start = Instant::now();
        self.call(
            "Target.disposeBrowserContext",
            json!({"browserContextId": tab.context_id}),
        )
        .await?;
        let render_us = render_start.elapsed().as_micros();
        let dispose_us = dispose_start.elapsed().as_micros();
        crate::logging::log_render_timing(
            self.config.timings,
            render_us,
            tab.context_us,
            tab.target_us,
            tab.setup_us,
            timings.load_us,
            timings.snapshot_us,
            dispose_us,
            prebuilt,
        );
        Ok(solution)
    }

    pub async fn create_session_context(
        &mut self,
        name: &str,
        user_agent: Option<&str>,
    ) -> Result<SessionContext> {
        ensure!(
            self.prepared.is_none() && self.session.is_none(),
            "browser already has an active session or prepared tab"
        );
        if let Some(ua) = user_agent {
            ensure!(!has_crlf_or_nul(ua), "invalid user_agent");
        }
        let res: Result<SessionContext> = async {
            // disposeOnDetach is false so the context persists across calls
            // until destroy_session_context disposes it (or Chrome exits).
            let context = self
                .call(
                    "Target.createBrowserContext",
                    json!({"disposeOnDetach": false}),
                )
                .await?;
            let context_id = context["browserContextId"]
                .as_str()
                .context("missing context id")?
                .to_owned();
            let target = self
                .call(
                    "Target.createTarget",
                    json!({"url": "about:blank", "browserContextId": context_id, "newWindow": true}),
                )
                .await?;
            let attached = self
                .call(
                    "Target.attachToTarget",
                    json!({"targetId": target["targetId"], "flatten": true}),
                )
                .await?;
            let session_id = attached["sessionId"]
                .as_str()
                .context("missing tab session")?
                .to_owned();
            self.session = Some(session_id.clone());
            let tree = self.enable_page().await?;
            let frame_id = tree["frameTree"]["frame"]["id"]
                .as_str()
                .context("missing frame")?
                .to_owned();
            let default_user_agent = user_agent.unwrap_or(&self.ua).to_owned();
            if let Some(ua) = user_agent {
                self.call(
                    "Emulation.setUserAgentOverride",
                    json!({"userAgent": ua}),
                )
                .await?;
            }
            Ok(SessionContext {
                id: name.to_owned(),
                browser_context_id: context_id,
                session_id,
                frame_id,
                default_user_agent: default_user_agent.clone(),
                applied_user_agent: default_user_agent,
                ignore_cert_errors_active: self.config.ignore_cert_errors,
            })
        }
        .await;
        self.session = None;
        self.frame.clear();
        if res.is_err() {
            self.healthy = false;
        }
        res
    }

    pub async fn render_in_session(
        &mut self,
        ctx: &mut SessionContext,
        opts: &RenderOptions,
    ) -> Result<Solution> {
        ensure!(
            self.prepared.is_none() && self.session.is_none(),
            "browser is currently busy"
        );
        // Run preflight checks before mutating session state so invalid caller
        // inputs leave the persistent browser context healthy and untouched.
        let (target_url, extra_headers, content_type, cdp_cookies) =
            self.validate_request_preflight(opts).await?;
        self.session = Some(ctx.session_id.clone());
        self.frame = ctx.frame_id.clone();
        let res = self
            .render_on_active_session(
                opts,
                &target_url,
                extra_headers,
                content_type,
                cdp_cookies,
                &ctx.default_user_agent,
                &mut ctx.applied_user_agent,
                &mut ctx.ignore_cert_errors_active,
            )
            .await;
        self.clear_render_state();
        self.session = None;
        self.frame.clear();
        res.map(|(solution, _)| solution)
    }

    pub async fn destroy_session_context(&mut self, ctx: SessionContext) -> Result<()> {
        self.clear_render_state();
        self.session = None;
        self.frame.clear();
        self.call(
            "Target.disposeBrowserContext",
            json!({"browserContextId": ctx.browser_context_id}),
        )
        .await?;
        Ok(())
    }

    fn clear_render_state(&mut self) {
        self.block_media = false;
        self.block_turnstile_media = false;
        self.pending_post = None;
        self.auth_attempted.clear();
    }

    #[allow(clippy::too_many_arguments)]
    async fn render_on_active_session(
        &mut self,
        opts: &RenderOptions,
        target_url: &Url,
        extra_headers: Map<String, Value>,
        content_type: String,
        cdp_cookies: Vec<Value>,
        default_ua: &str,
        applied_ua: &mut String,
        ignore_certs_active: &mut bool,
    ) -> Result<(Solution, RenderTimings)> {
        self.status = None;
        self.headers.clear();
        self.loaded = false;
        self.block_media = opts.block_media;
        self.block_turnstile_media = opts.tabs_till_verify.is_some();
        self.auth_attempted.clear();
        self.pending_post = if opts.method == RequestMethod::Post {
            Some(PendingPost {
                post_data: opts.post_data.as_deref().unwrap_or("").as_bytes().to_vec(),
                content_type,
                consumed: false,
            })
        } else {
            None
        };

        let effective_ua = opts.user_agent.as_deref().unwrap_or(default_ua).to_owned();
        if effective_ua != *applied_ua {
            if let Err(err) = self
                .call(
                    "Emulation.setUserAgentOverride",
                    json!({"userAgent": effective_ua}),
                )
                .await
            {
                self.healthy = false;
                return Err(err);
            }
            *applied_ua = effective_ua.clone();
        }

        if let Err(err) = self
            .call(
                "Network.setExtraHTTPHeaders",
                json!({"headers": Value::Object(extra_headers)}),
            )
            .await
        {
            self.healthy = false;
            return Err(err);
        }

        if !cdp_cookies.is_empty() {
            if let Err(err) = self
                .call("Network.setCookies", json!({"cookies": cdp_cookies}))
                .await
            {
                self.healthy = false;
                return Err(err);
            }
        }

        let want_ignore_certs = self.config.ignore_cert_errors || opts.ignore_cert_errors;
        if want_ignore_certs != *ignore_certs_active {
            if let Err(err) = self
                .call(
                    "Security.setIgnoreCertificateErrors",
                    json!({"ignore": want_ignore_certs}),
                )
                .await
            {
                self.healthy = false;
                return Err(err);
            }
            *ignore_certs_active = want_ignore_certs;
        }

        let mut event_hook_id = if opts.method == RequestMethod::Get {
            self.install_turnstile_event_hook().await
        } else {
            None
        };

        let ready = Instant::now();
        let nav = match self
            .call("Page.navigate", json!({"url": target_url.as_str()}))
            .await
        {
            Ok(nav) => nav,
            Err(err) => {
                if let Some(identifier) = event_hook_id.take() {
                    self.remove_turnstile_event_hook(&identifier).await;
                }
                self.healthy = false;
                return Err(err);
            }
        };
        if nav.get("errorText").is_some() {
            if let Some(identifier) = event_hook_id.take() {
                self.remove_turnstile_event_hook(&identifier).await;
            }
            self.healthy = false;
            bail!("navigation failed");
        }
        self.wait_loaded(&mut event_hook_id).await?;

        let now = Instant::now();
        let raw_deadline = opts
            .deadline
            .unwrap_or_else(|| now + Duration::from_secs(60));
        let solve_deadline = now
            + raw_deadline
                .saturating_duration_since(now)
                .saturating_sub(Duration::from_secs(CHALLENGE_SOLVE_MARGIN_SECS));
        let resolve_result = self
            .resolve_after_navigation(opts, solve_deadline, &mut event_hook_id)
            .await;
        if let Some(identifier) = event_hook_id.take() {
            self.remove_turnstile_event_hook(&identifier).await;
        }
        let turnstile_token = match resolve_result {
            Ok(token) => token,
            Err(err) => {
                if err.downcast_ref::<ChallengeFailure>().is_none() {
                    self.healthy = false;
                }
                return Err(err);
            }
        };

        let until = Instant::now() + Duration::from_secs(opts.wait_secs);
        // Keep processing paused requests during delayed rendering.
        while Instant::now() < until {
            match tokio::time::timeout_at(until, self.read_message()).await {
                Ok(msg) => {
                    self.process(msg?).await?;
                }
                Err(_) => break,
            }
        }
        self.wait_loaded(&mut event_hook_id).await?;
        if self
            .pending_post
            .as_ref()
            .is_some_and(|post| !post.consumed)
        {
            self.healthy = false;
            bail!("POST payload was not sent on initial document navigation");
        }
        let loaded = Instant::now();

        let (final_url, body) = if opts.return_only_cookies {
            let mut snapshot = self
                .call(
                    "Runtime.evaluate",
                    json!({"expression": "location.href", "returnByValue": true}),
                )
                .await?;
            let Value::String(final_url) = snapshot["result"]["value"].take() else {
                bail!("missing document URL");
            };
            (final_url, String::new())
        } else {
            let mut snapshot = self
                .call(
                    "Runtime.evaluate",
                    json!({
                        "expression": "[location.href, document.documentElement ? document.documentElement.outerHTML : '']",
                        "returnByValue": true
                    }),
                )
                .await?;
            let values = snapshot["result"]["value"]
                .as_array_mut()
                .context("missing document snapshot")?;
            ensure!(values.len() == 2, "invalid document snapshot");
            let Value::String(final_url) = values[0].take() else {
                bail!("missing document URL");
            };
            let Value::String(body) = values[1].take() else {
                bail!("missing document");
            };
            (final_url, body)
        };

        ensure!(
            origin_allowed(
                &self.config.origins,
                self.config.allow_all_origins,
                &final_url
            ) && ssrf::validate_url(&final_url, self.config.allow_private_urls).is_ok(),
            "disallowed final URL"
        );
        if !opts.return_only_cookies {
            ensure!(body.len() <= opts.max_bytes, "rendered document too large");
        }
        let status = self.status.context("missing HTTP status")?;
        ensure!((100..=599).contains(&status), "invalid document status");

        let cookies_val = self
            .call("Network.getCookies", json!({"urls": [final_url]}))
            .await?;
        let cookies = map_cdp_cookies(&cookies_val);

        let screenshot = if opts.return_screenshot {
            let shot = self
                .call("Page.captureScreenshot", json!({"format": "png"}))
                .await?;
            let b64 = shot["data"].as_str().context("missing screenshot data")?;
            let raw = STANDARD.decode(b64).context("invalid screenshot base64")?;
            ensure!(
                !raw.is_empty() && raw.len() <= MAX_SCREENSHOT_DECODED_BYTES,
                "screenshot size out of bounds"
            );
            Some(STANDARD.encode(raw))
        } else {
            None
        };

        let captured = Instant::now();
        let solution = Solution {
            url: final_url,
            status,
            headers: self.headers.clone(),
            response: body,
            cookies,
            turnstile_token,
            user_agent: effective_ua,
            screenshot,
        };
        let timings = RenderTimings {
            load_us: (loaded - ready).as_micros(),
            snapshot_us: (captured - loaded).as_micros(),
        };
        Ok((solution, timings))
    }
}

struct RenderTimings {
    load_us: u128,
    snapshot_us: u128,
}

fn jitter(min: f64, max: f64) -> f64 {
    use std::time::{SystemTime, UNIX_EPOCH};
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.subsec_nanos())
        .unwrap_or(0);
    let mut value = nanos.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
    value ^= value >> 16;
    let unit = (value as f64) / (u32::MAX as f64);
    min + (max - min) * unit
}

fn jitter_range(min: f64, max: f64) -> f64 {
    jitter(min, max)
}

fn parse_cdp_message(bytes: &[u8]) -> Result<Value> {
    match serde_json::from_slice(bytes) {
        Ok(msg) => Ok(msg),
        Err(err) => {
            // Chrome emits lone UTF-16 surrogate escapes (e.g. \uD83D) for
            // raw bytes in cookie values; standard JSON parsers reject those.
            let text = String::from_utf8_lossy(bytes);
            let sanitized = sanitize_lone_surrogate_escapes(&text);
            serde_json::from_str(&sanitized).map_err(|_| err.into())
        }
    }
}

fn parse_hex4(bytes: &[u8]) -> Option<u32> {
    if bytes.len() < 4 {
        return None;
    }
    let mut value = 0u32;
    for &byte in &bytes[..4] {
        let digit = match byte {
            b'0'..=b'9' => (byte - b'0') as u32,
            b'a'..=b'f' => (byte - b'a' + 10) as u32,
            b'A'..=b'F' => (byte - b'A' + 10) as u32,
            _ => return None,
        };
        value = (value << 4) | digit;
    }
    Some(value)
}

fn sanitize_lone_surrogate_escapes(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0usize;
    while i < bytes.len() {
        if bytes[i] == b'\\' && i + 1 < bytes.len() {
            if bytes[i + 1] == b'u' && i + 5 < bytes.len() {
                if let Some(code) = parse_hex4(&bytes[i + 2..i + 6]) {
                    if (0xD800..=0xDBFF).contains(&code) {
                        if i + 11 < bytes.len()
                            && bytes[i + 6] == b'\\'
                            && bytes[i + 7] == b'u'
                        {
                            if let Some(low) = parse_hex4(&bytes[i + 8..i + 12]) {
                                if (0xDC00..=0xDFFF).contains(&low) {
                                    out.push_str(&input[i..i + 12]);
                                    i += 12;
                                    continue;
                                }
                            }
                        }
                        out.push_str("\\uFFFD");
                        i += 6;
                        continue;
                    }
                    if (0xDC00..=0xDFFF).contains(&code) {
                        out.push_str("\\uFFFD");
                        i += 6;
                        continue;
                    }
                }
            }
            out.push('\\');
            i += 1;
            if i < bytes.len() {
                let ch = input[i..].chars().next().unwrap_or('?');
                out.push(ch);
                i += ch.len_utf8();
            }
            continue;
        }
        let ch = input[i..].chars().next().unwrap_or('?');
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn frame_tree_has_navigated_challenge(tree: &Value) -> bool {
    fn walk(node: &Value) -> bool {
        let Some(frame) = node.get("frame") else {
            return false;
        };
        if challenge_frame_is_navigated(frame) {
            return true;
        }
        node.get("childFrames")
            .and_then(Value::as_array)
            .is_some_and(|children| children.iter().any(walk))
    }
    walk(tree.get("frameTree").unwrap_or(tree))
}

fn challenge_frame_is_navigated(frame: &Value) -> bool {
    let url = frame.get("url").and_then(Value::as_str).unwrap_or("");
    let domain = frame.get("domain").and_then(Value::as_str).unwrap_or("");
    url.contains("challenges.cloudflare.com") || domain.contains("challenges.cloudflare.com")
}

fn find_challenge_frame_id(tree: &Value) -> Option<String> {
    // Page.getFrameTree result: {"frameTree": {"frame": {...}, "childFrames": [...]}}
    // Prefer a navigated challenges.cloudflare.com frame. Fall back to the
    // cf-chl-widget-* placeholder (url/domain still empty) only when no
    // navigated frame exists; callers that click must re-check navigation
    // (see frame_tree_turnstile_box) because the placeholder box is not yet
    // the final widget.
    fn walk(node: &Value, navigated_only: bool) -> Option<String> {
        let frame = node.get("frame")?;
        let name = frame.get("name").and_then(Value::as_str).unwrap_or("");
        let hit = if navigated_only {
            challenge_frame_is_navigated(frame)
        } else {
            challenge_frame_is_navigated(frame) || name.starts_with("cf-chl-widget")
        };
        if hit {
            return frame.get("id").and_then(Value::as_str).map(str::to_owned);
        }
        if let Some(children) = node.get("childFrames").and_then(Value::as_array) {
            for child in children {
                if let Some(found) = walk(child, navigated_only) {
                    return Some(found);
                }
            }
        }
        None
    }
    let root = tree.get("frameTree").unwrap_or(tree);
    walk(root, true).or_else(|| walk(root, false))
}

fn find_turnstile_iframe_node_id(root: &Value) -> Option<i64> {
    let mut stack = vec![root];
    while let Some(node) = stack.pop() {
        if node
            .get("nodeName")
            .and_then(Value::as_str)
            .is_some_and(|name| name.eq_ignore_ascii_case("IFRAME"))
        {
            if let Some(attrs) = node.get("attributes").and_then(Value::as_array) {
                let mut index = 0;
                while index + 1 < attrs.len() {
                    let key = attrs[index].as_str().unwrap_or("");
                    let value = attrs[index + 1].as_str().unwrap_or("");
                    if key.eq_ignore_ascii_case("src")
                        && value.contains("challenges.cloudflare.com")
                    {
                        if let Some(node_id) = node.get("nodeId").and_then(Value::as_i64) {
                            return Some(node_id);
                        }
                    }
                    index += 2;
                }
            }
        }
        if let Some(children) = node.get("children").and_then(Value::as_array) {
            for child in children {
                stack.push(child);
            }
        }
        if let Some(shadows) = node.get("shadowRoots").and_then(Value::as_array) {
            for shadow in shadows {
                stack.push(shadow);
            }
        }
    }
    None
}

fn box_center_from_quad(coords: &[f64]) -> Option<(f64, f64)> {
    if coords.len() < 2 {
        return None;
    }
    let xs: Vec<f64> = coords.iter().step_by(2).copied().collect();
    let ys: Vec<f64> = coords.iter().skip(1).step_by(2).copied().collect();
    let min_x = xs.iter().copied().fold(f64::INFINITY, f64::min);
    let min_y = ys.iter().copied().fold(f64::INFINITY, f64::min);
    let max_y = ys.iter().copied().fold(f64::NEG_INFINITY, f64::max);
    if !min_x.is_finite() || !min_y.is_finite() || !max_y.is_finite() {
        return None;
    }
    Some((min_x + 30.0, (min_y + max_y) / 2.0))
}

fn unix_now_secs() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|duration| duration.as_secs_f64())
        .unwrap_or(0.0)
}

fn parse_proxy(cfg: &ProxyConfig) -> Result<ResolvedProxy> {
    let raw = cfg.url.trim();
    ensure!(!raw.is_empty() && !has_crlf_or_nul(raw), "invalid proxy URL");
    let parsed = Url::parse(raw).map_err(|_| anyhow!("invalid proxy URL"))?;
    let scheme = match parsed.scheme() {
        "http" => "http",
        "https" => "https",
        "socks4" => "socks4",
        // Chromium uses remote DNS resolution over SOCKS5 by default.
        "socks5" | "socks5h" => "socks5",
        _ => bail!("unsupported proxy scheme"),
    };
    let host = parsed.host_str().context("proxy URL missing host")?;
    ensure!(
        (parsed.path().is_empty() || parsed.path() == "/")
            && parsed.query().is_none()
            && parsed.fragment().is_none(),
        "invalid proxy URL"
    );
    let server = match parsed.port() {
        Some(port) => format!("{scheme}://{host}:{port}"),
        None => format!("{scheme}://{host}"),
    };
    let username = cfg
        .username
        .as_deref()
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .or_else(|| {
            (!parsed.username().is_empty()).then(|| decode_percent(parsed.username()))
        });
    let password = cfg
        .password
        .as_deref()
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .or_else(|| parsed.password().map(decode_percent));
    let has_auth = username.is_some() || password.is_some();
    if has_auth && matches!(scheme, "socks4" | "socks5") {
        bail!("SOCKS proxy authentication is not supported by Chrome CDP");
    }
    Ok(ResolvedProxy {
        server,
        username,
        password,
    })
}

fn decode_percent(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            if let (Some(hi), Some(lo)) = (hex_val(bytes[i + 1]), hex_val(bytes[i + 2])) {
                out.push((hi << 4) | lo);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn hex_val(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

fn has_crlf_or_nul(s: &str) -> bool {
    s.bytes().any(|b| matches!(b, b'\r' | b'\n' | 0))
}

fn prepare_headers(
    raw_headers: Option<&HashMap<String, String>>,
    is_post: bool,
) -> Result<(Map<String, Value>, String)> {
    let mut extra = Map::new();
    let mut content_type = "application/x-www-form-urlencoded".to_owned();
    let Some(headers) = raw_headers else {
        return Ok((extra, content_type));
    };
    for (k, v) in headers {
        ensure!(
            !k.is_empty()
                && !k.starts_with(':')
                && !k.bytes().any(|b| b.is_ascii_whitespace() || b == 0)
                && !has_crlf_or_nul(v),
            "invalid request header"
        );
        if is_post && k.eq_ignore_ascii_case("content-type") {
            content_type = v.clone();
            continue;
        }
        if is_post && k.eq_ignore_ascii_case("content-length") {
            continue;
        }
        extra.insert(k.clone(), Value::String(v.clone()));
    }
    Ok((extra, content_type))
}

fn build_post_headers(existing: &Value, content_type: &str) -> Vec<Value> {
    let mut headers = Vec::new();
    if let Some(map) = existing.as_object() {
        for (k, v) in map {
            if k.starts_with(':')
                || k.eq_ignore_ascii_case("content-type")
                || k.eq_ignore_ascii_case("content-length")
            {
                continue;
            }
            if let Some(s) = v.as_str() {
                headers.push(json!({"name": k, "value": s}));
            }
        }
    }
    headers.push(json!({"name": "Content-Type", "value": content_type}));
    headers
}

fn build_cdp_cookies(cookies: &[RequestCookie], target_url: &Url) -> Result<Vec<Value>> {
    let host = target_url
        .host_str()
        .context("target URL missing host")?
        .trim_matches(['[', ']'])
        .to_ascii_lowercase();
    let is_https = target_url.scheme() == "https";
    let mut out = Vec::with_capacity(cookies.len());
    for c in cookies {
        ensure!(
            !c.name.is_empty() && !has_crlf_or_nul(&c.name) && !has_crlf_or_nul(&c.value),
            "invalid cookie name or value"
        );
        let mut obj = json!({
            "name": c.name,
            "value": c.value,
        });
        if let Some(raw_domain) = c
            .domain
            .as_deref()
            .map(str::trim)
            .filter(|d| !d.is_empty())
        {
            ensure!(!has_crlf_or_nul(raw_domain), "invalid cookie domain");
            let normalized = raw_domain.trim_start_matches('.').to_ascii_lowercase();
            ensure!(
                !normalized.is_empty()
                    && (host == normalized || host.ends_with(&format!(".{normalized}"))),
                "cookie domain does not match target URL"
            );
            let path = c.path.as_deref().filter(|p| !p.is_empty()).unwrap_or("/");
            ensure!(!has_crlf_or_nul(path), "invalid cookie path");
            obj["domain"] = json!(raw_domain);
            obj["path"] = json!(path);
            obj["secure"] = json!(is_https);
        } else {
            obj["url"] = json!(target_url.as_str());
            if let Some(path) = c.path.as_deref().filter(|p| !p.is_empty()) {
                ensure!(!has_crlf_or_nul(path), "invalid cookie path");
                obj["path"] = json!(path);
            }
        }
        out.push(obj);
    }
    Ok(out)
}

fn extract_response_headers(val: &Value) -> HashMap<String, String> {
    let Some(map) = val.as_object() else {
        return HashMap::new();
    };
    let mut out = HashMap::with_capacity(map.len().min(MAX_RESPONSE_HEADERS));
    for (k, v) in map.iter().take(MAX_RESPONSE_HEADERS) {
        if let Some(s) = v.as_str() {
            if s.len() <= MAX_RESPONSE_HEADER_VALUE_BYTES {
                out.insert(k.clone(), s.to_owned());
            }
        }
    }
    out
}

fn map_cdp_cookies(val: &Value) -> Vec<ResponseCookie> {
    let Some(items) = val["cookies"].as_array() else {
        return Vec::new();
    };
    items
        .iter()
        .filter_map(|c| {
            let name = c["name"].as_str()?;
            let value = c["value"].as_str().unwrap_or("");
            let expires = c["expires"]
                .as_f64()
                .map(|n| if n < 0.0 || !n.is_finite() { -1 } else { n as i64 })
                .unwrap_or(-1);
            Some(ResponseCookie {
                name: name.to_owned(),
                value: value.to_owned(),
                domain: c["domain"].as_str().unwrap_or("").to_owned(),
                path: c["path"].as_str().unwrap_or("/").to_owned(),
                expires,
                http_only: c["httpOnly"].as_bool().unwrap_or(false),
                secure: c["secure"].as_bool().unwrap_or(false),
                same_site: c["sameSite"].as_str().unwrap_or("").to_owned(),
            })
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pierced_iframe_helpers_find_shadow_root_and_center() {
        let iframe = json!({
            "nodeId": 7,
            "nodeName": "IFRAME",
            "attributes": ["src", "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/turnstile"]
        });
        let host = json!({"nodeId": 2, "nodeName": "DIV", "shadowRoots": [iframe]});
        let root = json!({"nodeId": 1, "nodeName": "#document", "children": [host]});
        assert_eq!(find_turnstile_iframe_node_id(&root), Some(7));
        assert_eq!(
            find_turnstile_iframe_node_id(&json!({"nodeId": 1, "nodeName": "#document"})),
            None
        );
        assert_eq!(
            box_center_from_quad(&[10.0, 20.0, 110.0, 20.0, 110.0, 60.0, 10.0, 60.0]),
            Some((40.0, 40.0))
        );
        assert_eq!(box_center_from_quad(&[]), None);
    }

    #[test]
    fn frametree_helpers_prefer_navigated_frame_over_placeholder() {
        let placeholder = json!({
            "frameTree": {
                "frame": {"id": "root", "url": "https://example.com/", "domain": "example.com"},
                "childFrames": [{
                    "frame": {"id": "ph", "url": "", "domain": "", "name": "cf-chl-widget-abc", "securityOrigin": "https://example.com"}
                }]
            }
        });
        assert_eq!(find_challenge_frame_id(&placeholder).as_deref(), Some("ph"));
        assert!(!frame_tree_has_navigated_challenge(&placeholder));

        let navigated = json!({
            "frameTree": {
                "frame": {"id": "root", "url": "https://example.com/", "domain": "example.com"},
                "childFrames": [
                    {"frame": {"id": "ph", "url": "", "domain": "", "name": "cf-chl-widget-abc"}},
                    {"frame": {"id": "nav", "url": "https://challenges.cloudflare.com/x", "domain": "challenges.cloudflare.com", "name": ""}}
                ]
            }
        });
        assert_eq!(find_challenge_frame_id(&navigated).as_deref(), Some("nav"));
        assert!(frame_tree_has_navigated_challenge(&navigated));
        assert_eq!(find_challenge_frame_id(&json!({"frameTree": {"frame": {"id": "r", "url": "https://example.com/"}}})), None);
    }

    #[test]
    fn cdp_message_tolerates_lone_surrogate_cookie_escapes() {
        let msg = parse_cdp_message(
            br#"{"id":1,"result":{"cookies":[{"name":"x","value":"a\uD800b\uDFFFc"}]}}"#,
        )
        .unwrap();
        assert_eq!(
            msg["result"]["cookies"][0]["value"].as_str(),
            Some("a\u{FFFD}b\u{FFFD}c")
        );
        let pair = parse_cdp_message(br#"{"v":"\uD83D\uDE00"}"#).unwrap();
        assert_eq!(pair["v"].as_str(), Some("\u{1F600}"));
    }

    #[test]
    fn parse_proxy_strips_credentials_and_redacts_debug() {
        let cfg = ProxyConfig {
            url: "http://alice:s%3Aecret@proxy.example:8080".into(),
            username: None,
            password: None,
        };
        let resolved = parse_proxy(&cfg).unwrap();
        assert_eq!(resolved.server, "http://proxy.example:8080");
        assert_eq!(resolved.username.as_deref(), Some("alice"));
        assert_eq!(resolved.password.as_deref(), Some("s:ecret"));
        let dbg = format!("{resolved:?}");
        assert!(!dbg.contains("alice") && !dbg.contains("ecret"));
    }

    #[test]
    fn parse_proxy_normalizes_socks5h_and_rejects_socks_auth() {
        let ok = ProxyConfig {
            url: "socks5h://proxy.example:1080".into(),
            username: None,
            password: None,
        };
        assert_eq!(parse_proxy(&ok).unwrap().server, "socks5://proxy.example:1080");

        let bad = ProxyConfig {
            url: "socks5://proxy.example:1080".into(),
            username: Some("u".into()),
            password: Some("p".into()),
        };
        assert!(parse_proxy(&bad).is_err());
    }

    #[test]
    fn proxy_configs_match_compares_resolved_values() {
        let a = ProxyConfig {
            url: "http://proxy.example:8080".into(),
            username: Some("u".into()),
            password: Some("p".into()),
        };
        let b = ProxyConfig {
            url: "http://u:p@proxy.example:8080".into(),
            username: None,
            password: None,
        };
        assert!(proxy_configs_match(Some(&a), None).unwrap());
        assert!(proxy_configs_match(Some(&a), Some(&b)).unwrap());
        assert!(!proxy_configs_match(None, Some(&a)).unwrap());
    }

    #[test]
    fn build_cdp_cookies_enforces_domain_scope() {
        let target = Url::parse("https://sub.example.com/page").unwrap();
        let valid = vec![
            RequestCookie {
                name: "sid".into(),
                value: "1".into(),
                domain: Some(".example.com".into()),
                path: None,
            },
            RequestCookie {
                name: "local".into(),
                value: "2".into(),
                domain: None,
                path: Some("/app".into()),
            },
        ];
        assert_eq!(build_cdp_cookies(&valid, &target).unwrap().len(), 2);

        let cross = vec![RequestCookie {
            name: "bad".into(),
            value: "x".into(),
            domain: Some("notexample.com".into()),
            path: None,
        }];
        assert!(build_cdp_cookies(&cross, &target).is_err());
    }

    #[test]
    fn prepare_headers_extracts_post_content_type_and_rejects_crlf() {
        let mut h = HashMap::new();
        h.insert("content-type".into(), "application/json".into());
        h.insert("Content-Length".into(), "999".into());
        h.insert("X-Test".into(), "ok".into());
        let (extra, ct) = prepare_headers(Some(&h), true).unwrap();
        assert_eq!(ct, "application/json");
        assert!(!extra.contains_key("content-type"));
        assert!(!extra.contains_key("Content-Length"));
        assert_eq!(extra.get("X-Test").and_then(Value::as_str), Some("ok"));

        let mut bad = HashMap::new();
        bad.insert("X-Bad".into(), "a\r\nb".into());
        assert!(prepare_headers(Some(&bad), false).is_err());
    }

    #[test]
    fn map_cdp_cookies_handles_float_and_session_expiry() {
        let val = json!({
            "cookies": [
                {"name": "p", "value": "1", "domain": "example.com", "path": "/", "expires": 1735689600.5, "httpOnly": true, "secure": true, "sameSite": "Strict"},
                {"name": "s", "value": "2", "domain": "example.com", "expires": -1}
            ]
        });
        let mapped = map_cdp_cookies(&val);
        assert_eq!(mapped[0].expires, 1735689600);
        assert!(mapped[0].http_only && mapped[0].secure);
        assert_eq!(mapped[0].same_site, "Strict");
        assert_eq!(mapped[1].expires, -1);
        assert_eq!(mapped[1].path, "/");
    }
}
