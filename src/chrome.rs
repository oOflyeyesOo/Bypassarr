use crate::{
    config::origin_allowed,
    dto::{ProxyConfig, RequestCookie, ResponseCookie, Solution},
    ssrf,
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
        // Chrome expects fd 3 for CDP input and fd 4 for output. The script is
        // constant: all dynamic arguments are passed separately, never parsed.
        let mut cmd = Command::new("/bin/sh");
        cmd.args([
            "-c",
            r#"exec "$@" 3<&0 4>&1 </dev/null >/dev/null"#,
            "chrome",
        ])
        .arg(
            config
                .chrome_bin
                .as_deref()
                .filter(|s| !s.is_empty())
                .unwrap_or("google-chrome"),
        );
        if config.headless {
            cmd.arg("--headless");
        }
        cmd.args([
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-extensions",
            "--disable-component-update",
            "--disable-sync",
            "--disable-quic",
            "--remote-debugging-pipe",
            "--no-startup-window",
            "--window-size=1280,720",
        ]);
        if let Some(ref resolved) = proxy {
            // Never place proxy credentials on the command line; auth is
            // supplied through CDP Fetch.authRequired.
            cmd.arg(format!("--proxy-server={}", resolved.server));
            cmd.arg("--proxy-bypass-list=<-loopback>");
        } else if !config.allow_all_origins {
            cmd.arg("--proxy-server=http://127.0.0.1:1");
            cmd.arg(format!(
                "--proxy-bypass-list=<-loopback>;{}",
                config.origins.join(";")
            ));
        }
        cmd.arg(format!("--user-data-dir={}", profile.path().display()))
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .kill_on_drop(true);
        if config.no_sandbox {
            cmd.arg("--no-sandbox");
        }
        // A fresh window would otherwise start bundled background pages
        // and an address-bar popup renderer even for a blank headless tab.
        let mut disabled = Vec::new();
        if !config.background_ui {
            cmd.arg("--disable-component-extensions-with-background-pages");
            disabled.extend([
                "WebUIOmniboxFullPopup",
                "WebUIOmniboxPopup",
                "WebUIOmniboxAimPopup",
            ]);
        }
        if !config.spare_renderer {
            disabled.push("SpareRendererForSitePerProcess");
        }
        if !disabled.is_empty() {
            cmd.arg(format!("--disable-features={}", disabled.join(",")));
        }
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
            pending_post: None,
            auth_attempted: HashSet::new(),
            ua: String::new(),
        };
        let version = b.call("Browser.getVersion", json!({})).await?;
        b.ua = version["userAgent"]
            .as_str()
            .context("missing browser version")?
            .to_owned();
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
        let msg = match serde_json::from_slice(&self.partial) {
            Ok(msg) => msg,
            Err(err) => {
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
                "Page.loadEventFired" if self.status.is_some() => self.loaded = true,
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

        let mut allowed_req =
            origin_allowed(&self.config.origins, self.config.allow_all_origins, url)
                && ssrf::validate_url(url, self.config.allow_private_urls).is_ok();
        if allowed_req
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

        if self.block_media && matches!(resource_type, "Image" | "Stylesheet" | "Font" | "Media") {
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

        if matches!(method, "GET" | "HEAD" | "POST") {
            self.send("Fetch.continueRequest", json!({"requestId": request_id}))
                .await?;
        } else {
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
                self.healthy = false;
                return Err(err);
            }
        };
        let dispose_start = Instant::now();
        self.call(
            "Target.disposeBrowserContext",
            json!({"browserContextId": tab.context_id}),
        )
        .await?;
        if self.config.timings {
            eprintln!(
                "render_us context={} target={} setup={} load={} snapshot={} dispose={} prebuilt={}",
                tab.context_us,
                tab.target_us,
                tab.setup_us,
                timings.load_us,
                timings.snapshot_us,
                dispose_start.elapsed().as_micros(),
                u8::from(prebuilt)
            );
        }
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
                self.call("Emulation.setUserAgentOverride", json!({"userAgent": ua}))
                    .await?;
            }
            Ok(SessionContext {
                id: name.to_owned(),
                browser_context_id: context_id,
                session_id,
                frame_id,
                applied_user_agent: default_user_agent.clone(),
                default_user_agent,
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

        let ready = Instant::now();
        let nav = match self
            .call("Page.navigate", json!({"url": target_url.as_str()}))
            .await
        {
            Ok(nav) => nav,
            Err(err) => {
                self.healthy = false;
                return Err(err);
            }
        };
        if nav.get("errorText").is_some() {
            self.healthy = false;
            bail!("navigation failed");
        }
        while !self.loaded {
            self.next().await?;
        }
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
        while !self.loaded {
            self.next().await?;
        }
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
            turnstile_token: None,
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
