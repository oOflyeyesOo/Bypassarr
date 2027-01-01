use crate::config::Config;
use crate::dto::{ResponseCookie, Solution};
use anyhow::{Context, Result};
use camoufox::builder::{HeadlessMode, LaunchOptions};
use camoufox_core::os::SupportedOs;
use camoufox_juggler::{JugglerBrowser, JugglerPage, Modifiers, MouseButton};
use serde_json::Value;
use std::collections::HashMap;
use std::time::{Duration, Instant};
use tokio::sync::Mutex;

pub const DEFAULT_UA: &str =
    "Mozilla/5.0 (X11; Linux x86_64; rv:135.0) Gecko/20100101 Firefox/135.0";

const PROBE_JS: &str = r#"(() => {
    const title = (document.title || '').toLowerCase();
    const q = (s) => document.querySelector(s) !== null;
    const isInterstitial = (
        title.includes('just a moment') ||
        title.includes('attention required') ||
        title.includes('verify you are human') ||
        q('#challenge-running') ||
        q('#challenge-form') ||
        q('#cf-challenge-running')
    );

    const findToken = (root) => {
        if (!root || !root.querySelectorAll) return '';
        const inputs = root.querySelectorAll('input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"]');
        for (const el of inputs) {
            if (el.value && el.value.length > 0) return el.value;
        }
        for (const el of root.querySelectorAll('*')) {
            if (el.shadowRoot) {
                const nested = findToken(el.shadowRoot);
                if (nested) return nested;
            }
        }
        return '';
    };

    const hasTurnstile = (
        q('input[name="cf-turnstile-response"]') ||
        q('.cf-turnstile') ||
        q('[data-sitekey]') ||
        q('iframe[src*="challenges.cloudflare.com"]')
    );

    const findIframes = (root, out) => {
        if (!root || !root.querySelectorAll) return;
        for (const f of root.querySelectorAll('iframe')) {
            const src = (f.getAttribute('src') || f.src || '').toLowerCase();
            if (src.includes('challenges.cloudflare.com') || src.includes('turnstile')) {
                const r = f.getBoundingClientRect();
                if (r.width >= 150 && r.height >= 40) {
                    out.push({ x: r.left, y: r.top, w: r.width, h: r.height, kind: 'iframe' });
                }
            }
        }
        for (const el of root.querySelectorAll('*')) {
            if (el.shadowRoot) findIframes(el.shadowRoot, out);
        }
    };

    const findBox = () => {
        const candidates = [];
        findIframes(document, candidates);
        if (candidates.length === 0) {
            for (const el of document.querySelectorAll('.cf-turnstile, [data-sitekey], #turnstile-wrapper, [id^="cf-chl-widget"]')) {
                const r = el.getBoundingClientRect();
                if (r.width >= 150 && r.height >= 40 && r.height <= 260) {
                    candidates.push({ x: r.left, y: r.top, w: r.width, h: r.height, kind: 'widget' });
                }
            }
        }
        if (candidates.length === 0) {
            for (const inp of document.querySelectorAll('input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"]')) {
                let p = inp.parentElement;
                for (let i = 0; i < 6 && p; i++) {
                    const r = p.getBoundingClientRect();
                    if (r.width >= 180 && r.height >= 40 && r.height <= 220) {
                        candidates.push({ x: r.left, y: r.top, w: r.width, h: r.height, kind: 'parent' });
                        break;
                    }
                    p = p.parentElement;
                }
            }
        }
        if (candidates.length === 0) {
            const form = document.querySelector('#challenge-form, #cf-challenge-running');
            if (form) {
                const r = form.getBoundingClientRect();
                if (r.width >= 180 && r.height >= 40) {
                    candidates.push({ x: r.left, y: r.top, w: r.width, h: Math.min(r.height, 80), kind: 'form' });
                }
            }
        }
        if (candidates.length === 0) return null;
        candidates.sort((a, b) => (b.w * b.h) - (a.w * a.h));
        const b = candidates[0];
        return { x: b.x + 30.0, y: b.y + b.h / 2.0, kind: b.kind };
    };

    const diag = () => {
        const iframes = Array.from(document.querySelectorAll('iframe')).map(f => {
            const r = f.getBoundingClientRect();
            return `${f.src.slice(0,45)}@${Math.round(r.left)},${Math.round(r.top)},${Math.round(r.width)}x${Math.round(r.height)}`;
        });
        const inputs = Array.from(document.querySelectorAll('input[name="cf-turnstile-response"]')).map(el => {
            const pr = el.parentElement ? el.parentElement.getBoundingClientRect() : null;
            return pr ? `${el.parentElement.tagName}#${el.parentElement.id}.${el.parentElement.className}@${Math.round(pr.width)}x${Math.round(pr.height)}` : 'noparent';
        });
        return `if=${iframes.length}[${iframes.slice(0,2).join('|')}] inp=${inputs.length}[${inputs.slice(0,2).join('|')}]`;
    };

    const token = findToken(document);
    const box = findBox();
    return {
        isInterstitial,
        hasTurnstile,
        token: token || null,
        box,
        diag: (!box && (isInterstitial || hasTurnstile)) ? diag() : null,
    };
})()"#;

#[derive(Default)]
struct DomProbe {
    is_interstitial: bool,
    has_turnstile: bool,
    token: Option<String>,
    click_point: Option<(f64, f64, String)>,
    diag: Option<String>,
}

fn parse_probe(val: &Value) -> DomProbe {
    let is_interstitial = val
        .get("isInterstitial")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let has_turnstile = val
        .get("hasTurnstile")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let token = val
        .get("token")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(str::to_string);
    let click_point = val.get("box").and_then(|b| {
        let x = b.get("x")?.as_f64()?;
        let y = b.get("y")?.as_f64()?;
        let kind = b
            .get("kind")
            .and_then(Value::as_str)
            .unwrap_or("box")
            .to_string();
        Some((x, y, kind))
    });
    let diag = val
        .get("diag")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(str::to_string);
    DomProbe {
        is_interstitial,
        has_turnstile,
        token,
        click_point,
        diag,
    }
}

/// Single warmed Camoufox browser managed over Firefox's native Juggler pipe.
/// Avoids Python and Playwright's Node.js driver entirely.
pub struct CamoufoxEngine {
    headless: bool,
    browser: Mutex<Option<JugglerBrowser>>,
}

impl CamoufoxEngine {
    pub fn new(config: &Config) -> Self {
        Self {
            headless: config.headless,
            browser: Mutex::new(None),
        }
    }

    pub async fn fetch_page(
        &self,
        url: &str,
        max_timeout: Duration,
        wait_in_seconds: u64,
        expect_turnstile: bool,
    ) -> Result<(Solution, String)> {
        let deadline = Instant::now() + max_timeout;
        let mut guard = self.browser.lock().await;

        if guard.is_none() {
            let mode = if self.headless {
                HeadlessMode::On
            } else {
                HeadlessMode::Off
            };
            let mut options = LaunchOptions::builder()
                .headless(mode)
                .os(SupportedOs::Linux)
                .locale("en-US")
                .humanize()
                .build()
                .context("failed to build Camoufox LaunchOptions")?;
            options.exclude_addons = vec![camoufox_pkgman::DefaultAddon::Ubo];
            options
                .env
                .insert("TZ".to_string(), "America/Chicago".to_string());
            options.disable_coop = true;
            options.i_know_what_im_doing = true;
            let browser = camoufox_juggler::launch_with_juggler(&options)
                .await
                .context("failed to launch Camoufox via Juggler")?;
            *guard = Some(browser);
        }

        let browser = guard
            .as_ref()
            .context("Camoufox browser unavailable after launch")?;
        let page = browser
            .new_page()
            .await
            .context("failed to open Camoufox page")?;

        let result = self
            .navigate_and_solve(&page, url, deadline, wait_in_seconds, expect_turnstile)
            .await;
        let _ = page.close().await;
        result
    }

    async fn navigate_and_solve(
        &self,
        page: &JugglerPage,
        url: &str,
        deadline: Instant,
        wait_in_seconds: u64,
        expect_turnstile: bool,
    ) -> Result<(Solution, String)> {
        let remaining = deadline.saturating_duration_since(Instant::now());
        page.goto_with_timeout(url, remaining)
            .await
            .context("page.goto_with_timeout failed")?;

        // Give async Turnstile widgets a moment to mount (e.g., 2captcha demo).
        let detect_deadline = Instant::now()
            + Duration::from_millis(if expect_turnstile { 6_000 } else { 800 });
        let mut probe = self.probe(page).await;
        while !probe.is_interstitial
            && !probe.has_turnstile
            && probe.token.is_none()
            && Instant::now() < detect_deadline
            && Instant::now() < deadline
        {
            tokio::time::sleep(Duration::from_millis(250)).await;
            probe = self.probe(page).await;
        }

        let mut saw_challenge = probe.is_interstitial || probe.has_turnstile;
        let mut turnstile_token = probe.token.clone();
        let mut clicks: u32 = 0;
        let mut next_click_at = Instant::now() + Duration::from_millis(200);
        let mut timed_out = false;
        let mut clearance_seen_at: Option<Instant> = None;
        let mut logged_cf_wait = false;

        if saw_challenge {
            let is_turnstile_only = probe.has_turnstile && !probe.is_interstitial;
            tracing::info!(
                url,
                interstitial = probe.is_interstitial,
                turnstile = probe.has_turnstile,
                has_box = probe.click_point.is_some(),
                "Challenge detected"
            );

            loop {
                if let Some(tok) = probe.token.as_ref() {
                    turnstile_token = Some(tok.clone());
                    if is_turnstile_only || !probe.is_interstitial {
                        tracing::info!(url, tok_len = tok.len(), clicks, "Turnstile token acquired");
                        break;
                    }
                }
                if !is_turnstile_only && !probe.is_interstitial && !probe.has_turnstile {
                    // Guard against an empty DomProbe returned during a mid-navigation timeout:
                    // only treat the interstitial as cleared once the document actually has text.
                    let ready = tokio::time::timeout(
                        Duration::from_millis(2_000),
                        page.evaluate("document.readyState === 'complete' || document.readyState === 'interactive'"),
                    )
                    .await
                    .ok()
                    .and_then(|r| r.ok())
                    .and_then(|v| v.as_bool())
                    .unwrap_or(false);
                    if ready {
                        tracing::info!(url, clicks, "Interstitial cleared");
                        break;
                    }
                }
                if !is_turnstile_only && !logged_cf_wait {
                    let target_host = url::Url::parse(url)
                        .ok()
                        .and_then(|u| u.host_str().map(|h| h.to_ascii_lowercase()))
                        .unwrap_or_default();
                    let has_cf = tokio::time::timeout(Duration::from_millis(1_500), page.cookies())
                        .await
                        .ok()
                        .and_then(|r| r.ok())
                        .unwrap_or_default()
                        .iter()
                        .any(|c| {
                            if c.get("name").and_then(Value::as_str) != Some("cf_clearance") {
                                return false;
                            }
                            let dom = c
                                .get("domain")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .trim_start_matches('.')
                                .to_ascii_lowercase();
                            !dom.is_empty()
                                && (target_host == dom || target_host.ends_with(&format!(".{dom}")))
                        });
                    if has_cf {
                        let first_seen = *clearance_seen_at.get_or_insert_with(Instant::now);
                        if !probe.is_interstitial && !probe.has_turnstile {
                            tracing::info!(url, clicks, "Interstitial cleared with cf_clearance");
                            break;
                        }
                        if first_seen.elapsed() < Duration::from_millis(600) {
                            tracing::info!(url, clicks, "cf_clearance acquired; waiting for redirect");
                        } else {
                            logged_cf_wait = true;
                        }
                    }
                }
                if Instant::now() >= deadline {
                    timed_out = true;
                    tracing::warn!(url, clicks, diag = ?probe.diag, "Challenge timed out");
                    break;
                }

                if clicks < 4 && Instant::now() >= next_click_at && clearance_seen_at.is_none() {
                    if let Some((x, y, kind)) = probe.click_point.as_ref() {
                        clicks += 1;
                        tracing::info!(url, clicks, x, y, kind = %kind, "Clicking Turnstile checkbox");
                        let _ = self.smooth_click(page, *x, *y).await;
                        let cooldown_ms = match clicks {
                            1 => 3_500,
                            2 => 5_500,
                            _ => 7_500,
                        };
                        next_click_at = Instant::now() + Duration::from_millis(cooldown_ms);
                    }
                }

                tokio::time::sleep(Duration::from_millis(150)).await;
                probe = self.probe(page).await;
                saw_challenge = saw_challenge || probe.is_interstitial || probe.has_turnstile;
            }
        }

        if wait_in_seconds > 0 {
            let wait = Duration::from_secs(wait_in_seconds)
                .min(deadline.saturating_duration_since(Instant::now()));
            tokio::time::sleep(wait).await;
        }

        let html = tokio::time::timeout(Duration::from_secs(5), page.content())
            .await
            .ok()
            .and_then(|r| r.ok())
            .unwrap_or_default();
        let final_url = tokio::time::timeout(Duration::from_secs(2), page.evaluate("location.href"))
            .await
            .ok()
            .and_then(|r| r.ok())
            .and_then(|v| v.as_str().map(str::to_string))
            .unwrap_or_else(|| url.to_string());
        let user_agent = tokio::time::timeout(Duration::from_secs(2), page.evaluate("navigator.userAgent"))
            .await
            .ok()
            .and_then(|r| r.ok())
            .and_then(|v| v.as_str().map(str::to_string))
            .unwrap_or_else(|| DEFAULT_UA.to_string());
        if let Ok(fp_json) = page
            .evaluate("JSON.stringify({ua:navigator.userAgent,plat:navigator.platform,oscpu:navigator.oscpu,cores:navigator.hardwareConcurrency,sw:screen.width,sh:screen.height,iw:innerWidth,ih:innerHeight,ow:outerWidth,oh:outerHeight,sx:screenX,sy:screenY,wd:navigator.webdriver,tz:Intl.DateTimeFormat().resolvedOptions().timeZone,langs:navigator.languages})")
            .await
        {
            tracing::info!(fp = %fp_json, "Page JS fingerprint");
        }

        let raw_cookies = tokio::time::timeout(Duration::from_secs(2), page.cookies())
            .await
            .ok()
            .and_then(|r| r.ok())
            .unwrap_or_default();
        let cookies = raw_cookies
            .into_iter()
            .filter_map(|v| {
                let name = v.get("name")?.as_str()?.to_string();
                let value = v.get("value")?.as_str()?.to_string();
                Some(ResponseCookie {
                    name,
                    value,
                    domain: v
                        .get("domain")
                        .and_then(|x| x.as_str())
                        .unwrap_or("")
                        .to_string(),
                    path: v
                        .get("path")
                        .and_then(|x| x.as_str())
                        .unwrap_or("/")
                        .to_string(),
                    expires: v
                        .get("expires")
                        .and_then(|x| x.as_f64())
                        .map(|e| e as i64)
                        .unwrap_or(-1),
                    http_only: v.get("httpOnly").and_then(|x| x.as_bool()).unwrap_or(false),
                    secure: v.get("secure").and_then(|x| x.as_bool()).unwrap_or(false),
                    same_site: v
                        .get("sameSite")
                        .and_then(|x| x.as_str())
                        .unwrap_or("None")
                        .to_string(),
                })
            })
            .collect();

        let message = if timed_out {
            "Challenge timed out!"
        } else if saw_challenge || turnstile_token.is_some() {
            "Challenge solved!"
        } else {
            "Challenge not detected!"
        }
        .to_string();

        Ok((
            Solution {
                url: final_url,
                status: 200,
                headers: HashMap::new(),
                response: html,
                cookies,
                turnstile_token,
                user_agent,
            },
            message,
        ))
    }

    async fn probe(&self, page: &JugglerPage) -> DomProbe {
        // Bound Runtime.evaluate to 2.5s so a mid-navigation execution context
        // destruction never stalls on Juggler's 30s DEFAULT_COMMAND_TIMEOUT.
        match tokio::time::timeout(Duration::from_millis(2_500), page.evaluate(PROBE_JS)).await {
            Ok(Ok(val)) => parse_probe(&val),
            _ => DomProbe::default(),
        }
    }

    async fn smooth_click(&self, page: &JugglerPage, tx: f64, ty: f64) -> Result<()> {
        let sx = (tx - 95.0).max(5.0);
        let sy = (ty - 45.0).max(5.0);
        for step in 1..=5 {
            let t = step as f64 / 5.0;
            let x = sx + (tx - sx) * t;
            let y = sy + (ty - sy) * t;
            page.mouse_move(x, y).await?;
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        tokio::time::sleep(Duration::from_millis(30)).await;
        page.mouse_down(tx, ty, MouseButton::Left, Modifiers::NONE, 1)
            .await?;
        tokio::time::sleep(Duration::from_millis(40)).await;
        page.mouse_up(tx, ty, MouseButton::Left, Modifiers::NONE, 1)
            .await?;
        Ok(())
    }

    pub async fn shutdown(&self) {
        let mut guard = self.browser.lock().await;
        if let Some(mut browser) = guard.take() {
            let _ = browser.close().await;
        }
    }
}
