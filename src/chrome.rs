use crate::{allowed, dto::Solution};
use anyhow::{bail, ensure, Context, Result};
use serde_json::{json, Value};
use std::{env, process::Stdio, time::Duration};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    process::{Child, ChildStdin, ChildStdout, Command},
    time::Instant,
};

const MAX_MESSAGE: u64 = 64 * 1024 * 1024;

struct Prepared {
    context_id: String,
    context_us: u128,
    target_us: u128,
    setup_us: u128,
}

pub struct Browser {
    prepared: Option<Prepared>,
    child: Child,
    _profile: tempfile::TempDir,
    input: ChildStdin,
    output: BufReader<ChildStdout>,
    partial: Vec<u8>,
    id: u64,
    session: Option<String>,
    origins: Vec<String>,
    frame: String,
    status: Option<u16>,
    loaded: bool,
    pub ua: String,
}

impl Browser {
    pub async fn launch(origins: &[String]) -> Result<Self> {
        let profile = tempfile::tempdir()?;
        // Chrome expects fd 3 for CDP input and fd 4 for output. The script is
        // constant: all dynamic arguments are passed separately, never parsed.
        let mut cmd = Command::new("/bin/sh");
        cmd.args([
            "-c",
            r#"exec "$@" 3<&0 4>&1 </dev/null >/dev/null"#,
            "chrome",
        ])
        .arg(env::var("CHROME_BIN").unwrap_or_else(|_| "google-chrome".into()))
        .args([
            "--headless",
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
            "--proxy-server=http://127.0.0.1:1",
        ])
        .arg(format!(
            "--proxy-bypass-list=<-loopback>;{}",
            origins.join(";")
        ))
        .arg(format!("--user-data-dir={}", profile.path().display()))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .kill_on_drop(true);
        if env::var("CHROME_NO_SANDBOX").as_deref() == Ok("true") {
            cmd.arg("--no-sandbox");
        }
        // A fresh window would otherwise start bundled background pages
        // and an address-bar popup renderer even for a blank headless tab.
        let mut disabled = Vec::new();
        if env::var("CHROME_BACKGROUND_UI").as_deref() != Ok("true") {
            cmd.arg("--disable-component-extensions-with-background-pages");
            disabled.extend([
                "WebUIOmniboxFullPopup",
                "WebUIOmniboxPopup",
                "WebUIOmniboxAimPopup",
            ]);
        }
        if env::var("CHROME_SPARE_RENDERER").as_deref() != Ok("true") {
            disabled.push("SpareRendererForSitePerProcess");
        }
        if !disabled.is_empty() {
            cmd.arg(format!("--disable-features={}", disabled.join(",")));
        }
        let mut child = cmd.spawn()?;
        let mut b = Self {
            prepared: None,
            input: child.stdin.take().context("missing browser input")?,
            output: BufReader::new(child.stdout.take().context("missing browser output")?),
            partial: Vec::new(),
            child,
            _profile: profile,
            id: 0,
            session: None,
            origins: origins.to_vec(),
            frame: String::new(),
            status: None,
            loaded: false,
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
        matches!(self.child.try_wait(), Ok(None))
    }

    async fn send(&mut self, method: &str, params: Value) -> Result<u64> {
        self.id += 1;
        let mut message = json!({"id":self.id,"method":method,"params":params});
        if let Some(session) = &self.session {
            message["sessionId"] = json!(session);
        }
        let mut bytes = serde_json::to_vec(&message)?;
        bytes.push(0);
        self.input.write_all(&bytes).await?;
        Ok(self.id)
    }

    async fn read_message(&mut self) -> Result<Value> {
        // read_until is cancellation safe when the partial bytes survive the timer.
        let remaining = MAX_MESSAGE - self.partial.len() as u64;
        (&mut self.output)
            .take(remaining)
            .read_until(0, &mut self.partial)
            .await?;
        ensure!(
            self.partial.pop() == Some(0),
            "Chrome pipe closed or message too large"
        );
        let msg = serde_json::from_slice(&self.partial)?;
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
                "Fetch.requestPaused" => {
                    let url = p["request"]["url"].as_str().unwrap_or("");
                    if allowed(&self.origins, url)
                        && matches!(p["request"]["method"].as_str(), Some("GET" | "HEAD"))
                    {
                        self.send("Fetch.continueRequest", json!({"requestId":p["requestId"]}))
                            .await?;
                    } else {
                        self.send(
                            "Fetch.failRequest",
                            json!({"requestId":p["requestId"],"errorReason":"BlockedByClient"}),
                        )
                        .await?;
                    }
                }
                "Network.requestWillBeSent"
                    if p["type"] == "Document" && p["frameId"] == self.frame =>
                {
                    self.status = None;
                    self.loaded = false;
                }
                "Network.responseReceived"
                    if p["type"] == "Document" && p["frameId"] == self.frame =>
                {
                    self.status = p["response"]["status"].as_f64().map(|n| n as u16);
                }
                "Page.loadEventFired" if self.status.is_some() => self.loaded = true,
                "Inspector.targetCrashed" => bail!("Chrome page crashed"),
                _ => (),
            }
        }
        Ok(msg)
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
        let mut pending = Vec::new();
        for method in [
            "Page.enable",
            "Network.enable",
            "Fetch.enable",
            "Page.getFrameTree",
        ] {
            pending.push((self.send(method, json!({})).await?, method));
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

    pub async fn prepare(&mut self) -> Result<()> {
        ensure!(
            self.prepared.is_none() && self.session.is_none(),
            "tab already allocated"
        );
        self.status = None;
        self.loaded = false;
        let start = Instant::now();
        let context = self
            .call(
                "Target.createBrowserContext",
                json!({"disposeOnDetach":true}),
            )
            .await?;
        let id = &context["browserContextId"];
        ensure!(id.is_string(), "missing context id");
        let created = Instant::now();
        let options = json!({"url":"about:blank","browserContextId":id,"newWindow":true});
        let target = self.call("Target.createTarget", options).await?;
        let opened = Instant::now();
        let attached = self
            .call(
                "Target.attachToTarget",
                json!({"targetId":target["targetId"],"flatten":true}),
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
        self.prepared = Some(Prepared {
            context_id: id.as_str().context("invalid context id")?.to_owned(),
            context_us: (created - start).as_micros(),
            target_us: (opened - created).as_micros(),
            setup_us: opened.elapsed().as_micros(),
        });
        Ok(())
    }

    pub async fn render(&mut self, url: &str, wait: u64, max_bytes: usize) -> Result<Solution> {
        let prebuilt = self.prepared.is_some();
        if !prebuilt {
            self.prepare().await?;
        }
        let tab = self.prepared.take().context("missing fresh tab")?;
        let ready = Instant::now();
        let nav = self.call("Page.navigate", json!({"url":url})).await?;
        ensure!(nav.get("errorText").is_none(), "navigation failed");
        while !self.loaded {
            self.next().await?;
        }
        let until = Instant::now() + Duration::from_secs(wait);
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
        let loaded = Instant::now();
        let mut snapshot=self.call("Runtime.evaluate",json!({"expression":"[location.href, document.documentElement.outerHTML]","returnByValue":true})).await?;
        let values = snapshot["result"]["value"]
            .as_array_mut()
            .context("missing document snapshot")?;
        ensure!(values.len() == 2, "invalid document snapshot");
        let Value::String(final_url) = values[0].take() else {
            bail!("missing document URL")
        };
        ensure!(allowed(&self.origins, &final_url), "disallowed final URL");
        let Value::String(body) = values[1].take() else {
            bail!("missing document")
        };
        ensure!(body.len() <= max_bytes, "rendered document too large");
        let status = self.status.context("missing HTTP status")?;
        ensure!((100..=599).contains(&status), "invalid document status");
        let captured = Instant::now();
        self.session = None;
        self.call(
            "Target.disposeBrowserContext",
            json!({"browserContextId":tab.context_id}),
        )
        .await?;
        if env::var("CHROME_TIMINGS").as_deref() == Ok("true") {
            eprintln!(
                "render_us context={} target={} setup={} load={} snapshot={} dispose={} prebuilt={}",
                tab.context_us,
                tab.target_us,
                tab.setup_us,
                (loaded - ready).as_micros(),
                (captured - loaded).as_micros(),
                captured.elapsed().as_micros(), u8::from(prebuilt)
            );
        }
        Ok(Solution {
            url: final_url,
            status,
            headers: Default::default(),
            response: body,
            cookies: vec![],
            turnstile_token: None,
            user_agent: self.ua.clone(),
        })
    }
}
