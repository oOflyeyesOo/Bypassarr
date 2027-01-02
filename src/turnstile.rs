use crate::captcha::{CaptchaConfig, CaptchaSolver};
use serde_json::Value;
use std::{
    collections::{BTreeMap, HashMap},
    fmt,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};
use url::Url;

pub const CHALLENGE_SOLVE_MARGIN_SECS: u64 = 3;
pub const TURNSTILE_CLICK_FIRST_DELAY_MS: u64 = 2_500;
pub const TURNSTILE_INTERACTIVE_FALLBACK_DELAY_MS: u64 = 12_000;
pub const TURNSTILE_FAST_FRAME_PIERCED_FALLBACK_MS: u64 = 1_200;
pub const TURNSTILE_INTERACTIVE_RETRY_DELAY_MS: u64 = 1_200;
pub const TURNSTILE_CLICK_RETRY_DELAY_MS: u64 = 3_800;
pub const TURNSTILE_CLICK_ABSENT_DELAY_MS: u64 = 500;
pub const TURNSTILE_CLICK_MAX: u32 = 4;

pub const ACCESS_DENIED_TITLES: &[&str] = &["Access denied", "Attention Required! | Cloudflare"];
pub const ACCESS_DENIED_SELECTORS: &[&str] = &[
    "div.cf-error-title span.cf-code-label span",
    "#cf-error-details div.cf-error-overview h1",
];
pub const CHALLENGE_TITLES: &[&str] = &["Just a moment...", "DDoS-Guard"];
pub const TURNSTILE_SELECTORS: &[&str] = &[
    "iframe[src*=\"challenges.cloudflare.com\"]",
    "#turnstile-wrapper",
    ".cf-turnstile",
];
pub const CHALLENGE_SELECTORS: &[&str] = &[
    "#cf-challenge-running",
    ".ray_id",
    ".attack-box",
    "#cf-please-wait",
    "#challenge-spinner",
    "#trk_jschal_js",
    "#turnstile-wrapper",
    ".lds-ring",
    "#challenge-stage",
    "#challenge-body-text",
    "div.cf-browser-verification",
    "iframe[src*=\"challenges.cloudflare.com\"]",
    ".cf-turnstile",
    "td.info #js_info",
    "div.vc div.text-box h2",
];

const BROAD_CHALLENGE_TITLE_MARKERS: &[&str] = &[
    "just a moment",
    "please wait",
    "checking your browser",
    "attention required",
    "verify you are human",
];
const BROAD_CHALLENGE_TITLE_PREFIXES: &[&str] = &["access denied"];
const PROBE_CHALLENGE_MARKERS: &[&str] = &[
    "cf-challenge-running",
    "challenge-running",
    "cf-please-wait",
    "challenge-spinner",
    "challenge-stage",
    "challenge-body-text",
    "cf-browser-verification",
    "turnstile-wrapper",
    "cf-error-details",
    "_cf_chl_opt",
    "challenge-platform",
    "challenges.cloudflare.com",
];

pub const JS_SITEKEY: &str = "document.querySelector('.cf-turnstile')?.getAttribute('data-sitekey') || \
document.querySelector('[data-sitekey]')?.getAttribute('data-sitekey') || ''";
pub const JS_READ_TURNSTILE_TOKEN: &str =
    "document.querySelector(\"input[name='cf-turnstile-response']\")?.value || ''";
pub const JS_OWNER_FORM_STATE: &str = r#"(() => {
    const el = document.querySelector("input[name='cf-turnstile-response']");
    if (!el) return JSON.stringify({present: false, attached: false, value: ''});
    return JSON.stringify({present: true, attached: !!el.isConnected, value: el.value || ''});
})()"#;
pub const JS_OWNER_FORM_SUBMIT: &str = r#"(() => {
    const el = document.querySelector("input[name='cf-turnstile-response']");
    if (!el) return 'no-input';
    const form = el.form || (el.closest ? el.closest('form') : null);
    if (!form) return 'no-owner';
    try {
        if (typeof form.requestSubmit === 'function') {
            form.requestSubmit();
            return 'submitted';
        }
    } catch (e) {}
    try {
        const ev = new Event('submit', {bubbles: true, cancelable: true});
        const notCanceled = form.dispatchEvent(ev);
        return notCanceled ? 'submitted-event' : 'submit-canceled';
    } catch (e2) {
        return 'submit-failed';
    }
})()"#;
pub const JS_TURNSTILE_EVENT_HOOK: &str = r#"(() => {
    if (window.__bypassarrTurnstile) return;
    const state = {begin: 0, end: 0, complete: 0};
    window.__bypassarrTurnstile = state;
    window.addEventListener('message', (e) => {
        try {
            if (String(e.origin || '').indexOf('challenges.cloudflare.com') === -1) return;
            let d = e.data;
            if (typeof d === 'string') { try { d = JSON.parse(d); } catch (_) { return; } }
            if (!d || !d.event) return;
            if (d.event === 'interactiveBegin') state.begin = performance.now();
            else if (d.event === 'interactiveEnd') state.end = performance.now();
            else if (d.event === 'complete') state.complete = performance.now();
        } catch (_) {}
    }, true);
})();"#;
pub const JS_EVENT_STATE: &str = "JSON.stringify(window.__bypassarrTurnstile || null)";
pub const JS_TURNSTILE_IFRAME_RECT: &str = r#"(() => {
    const f = document.querySelector('iframe[src*="challenges.cloudflare.com"]');
    if (!f) return null;
    f.scrollIntoView({block: 'center'});
    const r = f.getBoundingClientRect();
    if (!r.width || !r.height) return null;
    return JSON.stringify({x: r.x, y: r.y, w: r.width, h: r.height});
})()"#;
pub const JS_FOCUS_RESET: &str = r#"(() => {
    let el = document.createElement('button');
    el.style.position='fixed';
    el.style.top='0';
    el.style.left='0';
    document.body.prepend(el);
    el.focus();
})()"#;
pub const JS_CHALLENGE_SCRIPTS_GONE: &str = r#"(() => {
    const bad = [...document.scripts].some(s => {
        const src = s.src || '';
        if (src.includes('jsd')) return false;
        return src.includes('challenge-platform') || src.includes('orchestrate');
    });
    return !bad;
})()"#;
pub const JS_PAGE_IS_CHALLENGE: &str = r#"(() => {
    const title = String(document.title || '');
    const scriptsGone = ![...document.scripts].some(s => {
        const src = s.src || '';
        if (src.includes('jsd')) return false;
        return src.includes('challenge-platform') || src.includes('orchestrate');
    });
    const html = document.documentElement ? String(document.documentElement.outerHTML || '') : '';
    const strip = (h) => h
        .replace(/<!--[\s\S]*?-->/g, ' ')
        .replace(/<(style|noscript|template|textarea)\b[^>]*>[\s\S]*?<\/\1>/gi, ' ')
        .replace(/<(style|noscript|textarea)\b[^>]*\/>/gi, ' ');
    const active = strip(html);
    const lower = active.toLowerCase();
    const structuralMarkers = [
        'just a moment','attention required','checking your browser',
        'verify you are human','please wait','ddos-guard','cf-browser-verification',
        'cf-error-details','cf-error-overview','cf-challenge-running',
        'challenge-running','cf-please-wait','challenge-spinner',
        'challenge-form','challenge-stage','challenge-body-text',
        'turnstile-wrapper','trk_jschal_js',
        'sorry, you have been blocked','you have been blocked','error 1020',
        'please complete the captcha','enable javascript and cookies to continue'
    ];
    const scriptMarkers = [
        '_cf_chl_opt','challenge-platform','challenges.cloudflare.com','turnstile','cf-challenge'
    ];
    const forActive = lower.replace(/[^\s"'<>]*jsd\/main\.js[^\s"'<>]*/g, ' ');
    const hasStructural = structuralMarkers.some(m => forActive.includes(m));
    const hasScriptMarker = scriptMarkers.some(m => forActive.includes(m));
    const hasPassive = lower.includes('__cf$cv$params') || lower.includes('jsd/main.js');
    const nearEmpty = active.length < 3000;
    return JSON.stringify({title, scriptsGone, hasStructural, hasScriptMarker, hasPassive, nearEmpty});
})()"#;
pub const JS_PASSIVE_CF_ARTIFACTS: &str = r#"(() => {
    try {
        if (window._cf_chl_opt) return true;
    } catch (e) {}
    const scripts = [...document.scripts];
    return scripts.some(s => String(s.src || '').includes('challenge-platform'));
})()"#;
pub const JS_WAIT_PAGE_READY: &str = r#"(() => {
    const rs = String(document.readyState || '');
    const title = String(document.title || '');
    const raw = document.documentElement ? String(document.documentElement.outerHTML || '') : '';
    const strip = (html) => html
        .replace(/<!--[\s\S]*?-->/g, ' ')
        .replace(/<(script|style|noscript|template)\b[^>]*>[\s\S]*?<\/\1>/gi, ' ')
        .replace(/<(script|style|noscript|template)\b[^>]*\/>/gi, ' ');
    const s = strip(raw).toLowerCase();
    const markers = ['just a moment','cf-challenge','challenge-platform','challenges.cloudflare.com','ddos-guard','cf-browser-verification','turnstile','attention required','checking your browser','cf-error-details','_cf_chl_opt'];
    const titleLow = title.toLowerCase();
    const hasMarker = markers.some(m => s.includes(m) || titleLow.includes(m));
    return JSON.stringify({rs, title, len: raw.length, hasMarker});
})()"#;
pub const JS_VERIFY_HUMAN_BUTTON: &str = r#"(() => {
    const candidates = [...document.querySelectorAll('button, a, div, span')];
    const target = candidates.find((el) => String(el.innerText || '').toLowerCase().includes('verify you are human') && typeof el.click === 'function');
    if (!target) return false;
    target.click();
    return true;
})()"#;

pub fn turnstile_wait_js(wait_ms: u64) -> String {
    format!(
        r#"(() => new Promise((resolve) => {{
    const read = () => {{
        const el = document.querySelector("input[name='cf-turnstile-response']");
        return el ? (el.value || '') : '';
    }};
    const initial = read();
    if (initial) return resolve(initial);
    const timer = setInterval(() => {{
        const v = read();
        if (v) {{ clearInterval(timer); resolve(v); }}
    }}, 200);
    setTimeout(() => {{ clearInterval(timer); resolve(read()); }}, {wait_ms});
}}))()"#
    )
}

fn selector_match_js(selectors: &[&str]) -> String {
    let list = serde_json::to_string(selectors).unwrap_or_else(|_| "[]".to_owned());
    format!(
        r#"(() => {{
    const selectors = {list};
    for (const sel of selectors) {{
        try {{ if (document.querySelector(sel)) return sel; }} catch (e) {{}}
    }}
    return '';
}})()"#
    )
}

pub fn turnstile_selector_match_js() -> String {
    selector_match_js(TURNSTILE_SELECTORS)
}

pub fn challenge_selector_match_js() -> String {
    selector_match_js(CHALLENGE_SELECTORS)
}

pub fn turnstile_click_state_js() -> String {
    let list = serde_json::to_string(TURNSTILE_SELECTORS).unwrap_or_else(|_| "[]".to_owned());
    format!(
        r#"(() => {{
    const selectors = {list};
    let present = false;
    for (const sel of selectors) {{
        try {{ if (document.querySelector(sel)) {{ present = true; break; }} }} catch (e) {{}}
    }}
    let verifying = false;
    try {{
        const text = String(document.body && document.body.innerText || '').toLowerCase();
        verifying = text.includes('verifying you are human');
    }} catch (e) {{}}
    return JSON.stringify({{present, verifying}});
}})()"#
    )
}

pub fn page_snapshot_js() -> String {
    let denied = serde_json::to_string(ACCESS_DENIED_SELECTORS).unwrap_or_else(|_| "[]".to_owned());
    let challenge =
        serde_json::to_string(CHALLENGE_SELECTORS).unwrap_or_else(|_| "[]".to_owned());
    format!(
        r#"(() => {{
    const title = String(document.title || '');
    const denied = {denied};
    const challenge = {challenge};
    let deniedSel = null;
    for (const sel of denied) {{ if (document.querySelector(sel)) {{ deniedSel = sel; break; }} }}
    let challengeSel = null;
    for (const sel of challenge) {{ if (document.querySelector(sel)) {{ challengeSel = sel; break; }} }}
    return JSON.stringify({{title, deniedSel, challengeSel}});
}})()"#
    )
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ChallengeType {
    Js,
    Turnstile,
    DdosGuard,
}

#[derive(Debug, Clone, PartialEq)]
pub struct ClickRect {
    pub x: f64,
    pub y: f64,
    pub w: f64,
    pub h: f64,
}

impl ClickRect {
    pub fn checkbox_point(&self) -> (f64, f64) {
        (self.x + 30.0, self.y + self.h / 2.0)
    }

    pub fn from_value(value: &Value) -> Option<Self> {
        let obj = json_object(value)?;
        Some(Self {
            x: obj.get("x")?.as_f64()?,
            y: obj.get("y")?.as_f64()?,
            w: obj.get("w")?.as_f64()?,
            h: obj.get("h")?.as_f64()?,
        })
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct ClickState {
    pub present: bool,
    pub verifying: bool,
}

impl ClickState {
    pub fn from_value(value: &Value) -> Option<Self> {
        let obj = json_object(value)?;
        Some(Self {
            present: truthy(obj.get("present")),
            verifying: truthy(obj.get("verifying")),
        })
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct TurnstileEventState {
    pub begin: bool,
    pub end: bool,
    pub complete: bool,
}

impl TurnstileEventState {
    pub fn from_value(value: &Value) -> Option<Self> {
        let obj = json_object(value)?;
        Some(Self {
            begin: truthy(obj.get("begin")),
            end: truthy(obj.get("end")),
            complete: truthy(obj.get("complete")),
        })
    }
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct PageSnapshot {
    pub title: String,
    pub denied_sel: Option<String>,
    pub challenge_sel: Option<String>,
}

impl PageSnapshot {
    pub fn from_value(value: &Value) -> Option<Self> {
        let obj = json_object(value)?;
        let title = obj
            .get("title")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        let denied_sel = obj
            .get("deniedSel")
            .and_then(Value::as_str)
            .filter(|s| ACCESS_DENIED_SELECTORS.contains(s))
            .map(str::to_owned);
        let challenge_sel = obj
            .get("challengeSel")
            .and_then(Value::as_str)
            .filter(|s| CHALLENGE_SELECTORS.contains(s))
            .map(str::to_owned);
        Some(Self {
            title,
            denied_sel,
            challenge_sel,
        })
    }
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct SubmitState {
    pub present: bool,
    pub attached: bool,
    pub value: String,
}

impl SubmitState {
    pub fn has_value(&self) -> bool {
        !self.value.is_empty()
    }

    pub fn from_value(value: &Value) -> Option<Self> {
        let obj = json_object(value)?;
        Some(Self {
            present: truthy(obj.get("present")),
            attached: truthy(obj.get("attached")),
            value: obj
                .get("value")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned(),
        })
    }
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct PageChallengeState {
    pub title: String,
    pub scripts_gone: bool,
    pub has_structural: bool,
    pub has_script_marker: bool,
    pub has_passive: bool,
    pub near_empty: bool,
}

impl PageChallengeState {
    pub fn from_value(value: &Value) -> Option<Self> {
        let obj = json_object(value)?;
        Some(Self {
            title: obj
                .get("title")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned(),
            scripts_gone: truthy(obj.get("scriptsGone")),
            has_structural: truthy(obj.get("hasStructural")),
            has_script_marker: truthy(obj.get("hasScriptMarker")),
            has_passive: truthy(obj.get("hasPassive")),
            near_empty: truthy(obj.get("nearEmpty")),
        })
    }
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct PageReadyState {
    pub ready_state: String,
    pub title: String,
    pub len: u64,
    pub has_marker: bool,
}

impl PageReadyState {
    pub fn from_value(value: &Value) -> Option<Self> {
        let obj = json_object(value)?;
        Some(Self {
            ready_state: obj
                .get("rs")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned(),
            title: obj
                .get("title")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned(),
            len: obj.get("len").and_then(Value::as_u64).unwrap_or(0),
            has_marker: truthy(obj.get("hasMarker")),
        })
    }
}

pub fn json_object(value: &Value) -> Option<Value> {
    match value {
        Value::String(s) => serde_json::from_str::<Value>(s)
            .ok()
            .filter(Value::is_object),
        Value::Object(_) => Some(value.clone()),
        _ => None,
    }
}

fn truthy(value: Option<&Value>) -> bool {
    match value {
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64().is_some_and(|f| f != 0.0),
        Some(Value::String(s)) => !s.is_empty(),
        _ => false,
    }
}

pub fn title_looks_like_challenge(title: &str) -> bool {
    let trimmed = title.trim();
    if trimmed.is_empty() {
        return false;
    }
    let lower = trimmed.to_ascii_lowercase();
    if CHALLENGE_TITLES
        .iter()
        .any(|candidate| candidate.eq_ignore_ascii_case(trimmed))
    {
        return true;
    }
    if BROAD_CHALLENGE_TITLE_MARKERS
        .iter()
        .any(|marker| lower.contains(marker))
    {
        return true;
    }
    BROAD_CHALLENGE_TITLE_PREFIXES
        .iter()
        .any(|prefix| lower.starts_with(prefix))
}

pub fn is_cloudflare_challenge_asset(url: &str) -> bool {
    Url::parse(url).is_ok_and(|parsed| {
        parsed.scheme() == "https"
            && parsed.username().is_empty()
            && parsed.password().is_none()
            && parsed.port().map_or(true, |port| port == 443)
            && parsed
                .host_str()
                .is_some_and(|host| host.eq_ignore_ascii_case("challenges.cloudflare.com"))
    })
}

pub fn response_looks_like_challenge(
    status: u16,
    body: &str,
    headers: &HashMap<String, String>,
) -> bool {
    let _ = status;
    if headers.iter().any(|(name, value)| {
        name.eq_ignore_ascii_case("cf-mitigated") && value.to_ascii_lowercase().contains("challenge")
    }) {
        return true;
    }
    if let Some(title) = extract_html_title(body) {
        if title_looks_like_challenge(&title) {
            return true;
        }
    }
    let lower = body.to_ascii_lowercase();
    let stripped_len = lower.len();
    PROBE_CHALLENGE_MARKERS.iter().any(|marker| {
        let strong = matches!(
            *marker,
            "cf-challenge-running"
                | "challenge-running"
                | "cf-please-wait"
                | "challenge-spinner"
                | "cf-browser-verification"
                | "turnstile-wrapper"
                | "cf-error-details"
                | "_cf_chl_opt"
                | "challenge-stage"
        );
        lower.contains(*marker) && (strong || stripped_len < 8_000)
    })
}

fn extract_html_title(body: &str) -> Option<String> {
    let lower = body.to_ascii_lowercase();
    let start = lower.find("<title")?;
    let open_end = lower[start..].find('>')? + start + 1;
    let close = lower[open_end..].find("</title>")? + open_end;
    Some(body[open_end..close].to_owned())
}

pub fn turnstile_cache_key(sitekey: &str, url: &str) -> Option<(String, String)> {
    if sitekey.is_empty() {
        return None;
    }
    let authority = url.split_once("://")?.1;
    let authority = authority
        .split(|c| c == '/' || c == '?' || c == '#')
        .next()
        .unwrap_or_default();
    if authority.contains('@') {
        return None;
    }
    let parsed = Url::parse(url).ok()?;
    if !matches!(parsed.scheme(), "http" | "https") {
        return None;
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return None;
    }
    let origin = parsed.origin().ascii_serialization();
    if origin == "null" {
        return None;
    }
    Some((sitekey.to_owned(), origin))
}

struct TokenEntry {
    token: String,
    expires_at: Instant,
    seq: u64,
}

struct TokenCacheState {
    entries: HashMap<(String, String), TokenEntry>,
    order: BTreeMap<u64, (String, String)>,
    next_seq: u64,
}

impl TokenCacheState {
    fn new() -> Self {
        Self {
            entries: HashMap::new(),
            order: BTreeMap::new(),
            next_seq: 0,
        }
    }

    fn alloc_seq(&mut self) -> u64 {
        let seq = self.next_seq;
        self.next_seq = self.next_seq.wrapping_add(1);
        seq
    }

    fn prune(&mut self, now: Instant) {
        let expired: Vec<(String, String)> = self
            .entries
            .iter()
            .filter(|(_, entry)| now >= entry.expires_at)
            .map(|(key, _)| key.clone())
            .collect();
        for key in expired {
            if let Some(entry) = self.entries.remove(&key) {
                self.order.remove(&entry.seq);
            }
        }
    }

    fn get_at(&mut self, key: &(String, String), now: Instant) -> Option<String> {
        self.prune(now);
        let seq = self.alloc_seq();
        let entry = self.entries.get_mut(key)?;
        let old_seq = entry.seq;
        entry.seq = seq;
        let token = entry.token.clone();
        self.order.remove(&old_seq);
        self.order.insert(seq, key.clone());
        Some(token)
    }

    fn put_at(
        &mut self,
        key: (String, String),
        token: String,
        now: Instant,
        ttl: Duration,
        max_entries: usize,
    ) {
        self.prune(now);
        if let Some(old) = self.entries.remove(&key) {
            self.order.remove(&old.seq);
        }
        let seq = self.alloc_seq();
        self.order.insert(seq, key.clone());
        self.entries.insert(
            key,
            TokenEntry {
                token,
                expires_at: now + ttl,
                seq,
            },
        );
        while self.entries.len() > max_entries {
            if let Some((_, oldest_key)) = self.order.pop_first() {
                self.entries.remove(&oldest_key);
            } else {
                break;
            }
        }
    }
}

struct TokenCacheInner {
    ttl: Duration,
    max_entries: usize,
    state: Mutex<TokenCacheState>,
}

#[derive(Clone)]
pub struct TokenCache {
    inner: Arc<TokenCacheInner>,
}

impl fmt::Debug for TokenCache {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("TokenCache")
            .field("enabled", &self.is_enabled())
            .field("ttl", &self.inner.ttl)
            .field("max_entries", &self.inner.max_entries)
            .finish()
    }
}

impl TokenCache {
    pub fn new(ttl_secs: u64, max_entries: usize) -> Self {
        Self {
            inner: Arc::new(TokenCacheInner {
                ttl: Duration::from_secs(ttl_secs),
                max_entries,
                state: Mutex::new(TokenCacheState::new()),
            }),
        }
    }

    pub fn is_enabled(&self) -> bool {
        self.inner.max_entries > 0 && !self.inner.ttl.is_zero()
    }

    pub fn get(&self, sitekey: &str, url: &str, anonymous: bool) -> Option<String> {
        if !anonymous || !self.is_enabled() {
            return None;
        }
        self.get_at(sitekey, url, Instant::now())
    }

    pub fn put(&self, sitekey: &str, url: &str, token: &str, anonymous: bool) {
        if !anonymous || !self.is_enabled() || sitekey.is_empty() || token.is_empty() {
            return;
        }
        self.put_at(sitekey, url, token, Instant::now());
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, TokenCacheState> {
        self.inner
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    fn get_at(&self, sitekey: &str, url: &str, now: Instant) -> Option<String> {
        if !self.is_enabled() {
            return None;
        }
        if sitekey.is_empty() {
            return None;
        }
        let key = turnstile_cache_key(sitekey, url)?;
        let mut state = self.lock();
        state.get_at(&key, now)
    }

    fn put_at(&self, sitekey: &str, url: &str, token: &str, now: Instant) {
        if !self.is_enabled() || sitekey.is_empty() || token.is_empty() {
            return;
        }
        let Some(key) = turnstile_cache_key(sitekey, url) else {
            return;
        };
        let mut state = self.lock();
        state.put_at(
            key,
            token.to_owned(),
            now,
            self.inner.ttl,
            self.inner.max_entries,
        );
    }
}

#[derive(Clone)]
pub struct TurnstileRuntime {
    pub solver: CaptchaSolver,
    pub tokens: TokenCache,
    pub solve_wait_secs: u64,
}

impl TurnstileRuntime {
    pub fn new(solver: CaptchaSolver, tokens: TokenCache, solve_wait_secs: u64) -> Self {
        Self {
            solver,
            tokens,
            solve_wait_secs,
        }
    }

    pub fn disabled() -> Self {
        Self::new(
            CaptchaSolver::new(CaptchaConfig::default()),
            TokenCache::new(0, 0),
            0,
        )
    }

    pub fn has_solver(&self) -> bool {
        self.solver.is_configured()
    }
}

impl Default for TurnstileRuntime {
    fn default() -> Self {
        Self::disabled()
    }
}

impl fmt::Debug for TurnstileRuntime {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("TurnstileRuntime")
            .field("has_solver", &self.has_solver())
            .field("tokens", &self.tokens)
            .field("solve_wait_secs", &self.solve_wait_secs)
            .finish()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn cache() -> TokenCache {
        TokenCache::new(10, 4)
    }

    #[test]
    fn token_cache_matches_sitekey_and_exact_origin() {
        let cache = cache();
        cache.put("sitekey-1", "https://example.com/login?x=1", "token-1", true);
        assert_eq!(
            cache.get("sitekey-1", "https://example.com/other", true).as_deref(),
            Some("token-1")
        );
        assert_eq!(
            cache.get("sitekey-1", "https://example.com:443/other", true),
            Some("token-1".to_owned())
        );
        assert!(cache.get("sitekey-1", "https://other.com/a", true).is_none());
        assert!(cache.get("sitekey-2", "https://example.com/a", true).is_none());
        assert!(cache.get("sitekey-1", "http://example.com/a", true).is_none());
        assert!(cache.get("sitekey-1", "https://user:pass@example.com/a", true).is_none());
    }

    #[test]
    fn token_cache_anonymous_gating() {
        let cache = cache();
        cache.put("sitekey-1", "https://example.com/a", "token-1", false);
        assert!(cache.get("sitekey-1", "https://example.com/a", true).is_none());
        cache.put("sitekey-1", "https://example.com/a", "token-1", true);
        assert!(cache.get("sitekey-1", "https://example.com/a", false).is_none());
        assert_eq!(
            cache.get("sitekey-1", "https://example.com/a", true).as_deref(),
            Some("token-1")
        );
    }

    #[test]
    fn token_cache_ttl_expires_at_boundary_and_evicts() {
        let cache = TokenCache::new(10, 4);
        let t0 = Instant::now();
        cache.put_at("sitekey-1", "https://example.com/a", "token-1", t0);
        assert_eq!(
            cache
                .get_at("sitekey-1", "https://example.com/a", t0 + Duration::from_millis(9999))
                .as_deref(),
            Some("token-1")
        );
        assert!(cache
            .get_at("sitekey-1", "https://example.com/a", t0 + Duration::from_secs(10))
            .is_none());
        let state = cache.lock();
        assert!(state.entries.is_empty());
    }

    #[test]
    fn token_cache_zero_ttl_and_empty_values_are_not_cached() {
        let zero = TokenCache::new(0, 4);
        let now = Instant::now();
        zero.put_at("sitekey", "https://example.com/", "tok", now);
        assert!(zero.get_at("sitekey", "https://example.com/", now).is_none());

        let cache = TokenCache::new(10, 4);
        cache.put_at("", "https://example.com/", "tok", now);
        cache.put_at("sitekey", "https://example.com/", "", now);
        assert!(cache.get_at("", "https://example.com/", now).is_none());
        assert!(cache.get_at("sitekey", "https://example.com/", now).is_none());
    }

    #[test]
    fn token_cache_lru_evicts_oldest() {
        let cache = TokenCache::new(60, 2);
        let now = Instant::now();
        cache.put_at("a", "https://example.com/", "tok-a", now);
        cache.put_at("b", "https://example.com/", "tok-b", now);
        // Touch "a" so "b" becomes least-recently used.
        assert!(cache.get_at("a", "https://example.com/", now).is_some());
        cache.put_at("c", "https://example.com/", "tok-c", now);
        assert!(cache.get_at("a", "https://example.com/", now).is_some());
        assert!(cache.get_at("b", "https://example.com/", now).is_none());
        assert!(cache.get_at("c", "https://example.com/", now).is_some());
    }

    #[test]
    fn token_cache_key_rejects_bad_urls() {
        assert!(turnstile_cache_key("", "https://example.com/").is_none());
        assert!(turnstile_cache_key("sk", "not a url").is_none());
        assert!(turnstile_cache_key("sk", "https://@example.com/").is_none());
        assert!(turnstile_cache_key("sk", "file:///etc/hosts").is_none());
        assert_eq!(
            turnstile_cache_key("sk", "https://example.com/a?b=1"),
            Some(("sk".to_owned(), "https://example.com".to_owned()))
        );
    }

    #[test]
    fn parsers_accept_json_strings_and_objects() {
        let rect = ClickRect::from_value(&json!("{\"x\":10,\"y\":20,\"w\":100,\"h\":40}"))
            .unwrap();
        assert_eq!(rect.checkbox_point(), (40.0, 40.0));
        assert_eq!(ClickRect::from_value(&json!({"x":1,"y":2,"w":3,"h":4})).unwrap().x, 1.0);

        let state = ClickState::from_value(&json!("{\"present\":true,\"verifying\":false}")).unwrap();
        assert!(state.present && !state.verifying);

        let event = TurnstileEventState::from_value(&json!({"begin": 12.5, "end": 0, "complete": false}))
            .unwrap();
        assert!(event.begin && !event.end && !event.complete);

        let snapshot = PageSnapshot::from_value(&json!({
            "title": "Just a moment...",
            "deniedSel": null,
            "challengeSel": ".cf-turnstile",
        }))
        .unwrap();
        assert_eq!(snapshot.title, "Just a moment...");
        assert!(snapshot.denied_sel.is_none());
        assert_eq!(snapshot.challenge_sel.as_deref(), Some(".cf-turnstile"));

        let submit = SubmitState::from_value(&json!({
            "present": true, "attached": true, "value": "tok"
        }))
        .unwrap();
        assert!(submit.present && submit.attached && submit.has_value());

        let page = PageChallengeState::from_value(&json!({
            "title": "Just a moment...", "scriptsGone": false,
            "hasStructural": true, "hasScriptMarker": true,
            "hasPassive": false, "nearEmpty": true,
        }))
        .unwrap();
        assert!(page.has_structural && page.near_empty && !page.scripts_gone);

        let ready = PageReadyState::from_value(&json!({
            "rs": "complete", "title": "Loaded", "len": 12, "hasMarker": false,
        }))
        .unwrap();
        assert_eq!(ready.ready_state, "complete");
        assert_eq!(ready.len, 12);
    }

    #[test]
    fn challenge_title_and_asset_helpers() {
        assert!(title_looks_like_challenge("Just a moment..."));
        assert!(title_looks_like_challenge("Checking your browser before accessing"));
        assert!(title_looks_like_challenge("Access denied | example.com"));
        assert!(!title_looks_like_challenge("Example Domain"));
        assert!(is_cloudflare_challenge_asset(
            "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/x"
        ));
        assert!(is_cloudflare_challenge_asset(
            "https://challenges.cloudflare.com:443/x"
        ));
        assert!(!is_cloudflare_challenge_asset(
            "http://challenges.cloudflare.com/x"
        ));
        assert!(!is_cloudflare_challenge_asset(
            "https://challenges.cloudflare.com.evil.example/x"
        ));
        assert!(!is_cloudflare_challenge_asset("https://example.com/x"));
    }

    #[test]
    fn probe_response_challenge_sniff() {
        let mut headers = HashMap::new();
        assert!(response_looks_like_challenge(
            403,
            "<html><head><title>Just a moment...</title></head></html>",
            &headers
        ));
        assert!(!response_looks_like_challenge(
            200,
            "<html><title>Example Domain</title><body>hello</body></html>",
            &headers
        ));
        headers.insert("cf-mitigated".to_owned(), "challenge".to_owned());
        assert!(response_looks_like_challenge(200, "<html></html>", &headers));
    }

    #[test]
    fn generated_js_includes_expected_literals() {
        assert!(turnstile_wait_js(1500).contains("1500"));
        assert!(turnstile_selector_match_js().contains(".cf-turnstile"));
        assert!(challenge_selector_match_js().contains("challenge-stage"));
        assert!(turnstile_click_state_js().contains("verifying you are human"));
        let snapshot = page_snapshot_js();
        assert!(snapshot.contains("div.cf-error-title"));
        assert!(snapshot.contains("deniedSel"));
        assert!(is_cloudflare_challenge_asset(
            "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/turnstile"
        ));
    }
}
