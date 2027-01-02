mod cache;
mod captcha;
mod chrome;
mod config;
mod dto;
mod logging;
mod observability;
mod pool;
mod probe;
mod ssrf;
mod turnstile;

use anyhow::Result;
use axum::{
    extract::{DefaultBodyLimit, Query, Request, State},
    http::{header, StatusCode},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{get, post},
    Json, Router,
};
use cache::{cache_key, AcquireResult, ResponseCache};
use captcha::CaptchaSolver;
use chrome::{BrowserLaunchConfig, ChallengeFailure, RenderOptions, RequestMethod};
use config::{origin_allowed, Config};
use dto::{now_millis, HealthResponse, ReadyResponse, RootResponse, Solution, V1Request, V1Response};
use observability::{
    prometheus_text, stats_html, stats_json, AuthGuard, Metrics, PROMETHEUS_CONTENT_TYPE,
};
use pool::{
    validate_session_name, RecyclePolicy, SessionError, SessionManager, SessionPolicy, WarmPool,
    WarmPoolConfig,
};
use probe::{HttpProbe, ProbeConfig, ProbeError, ProbeMethod, ProbeRequest, DEFAULT_MAX_REDIRECTS};
use serde::Deserialize;
use turnstile::{TokenCache, TurnstileRuntime};
use std::{
    fmt::Write as _,
    fs,
    io::Read as _,
    sync::{
        atomic::{AtomicU64, Ordering},
        Arc,
    },
    time::Duration,
};
use tokio::{
    sync::watch,
    time::{timeout, timeout_at, Instant},
};

const ENGINE: &str = "chrome-cdp-rust";
const VERSION: &str = env!("CARGO_PKG_VERSION");
const MAX_REQUEST_BODY_BYTES: usize = 1024 * 1024;
const DEFAULT_MAX_TIMEOUT_MS: u64 = 60_000;
const MAX_ALLOWED_TIMEOUT_MS: u64 = 120_000;
const PROBE_TIMEOUT_FALLBACK_FLOOR: Duration = Duration::from_millis(50);

static SESSION_SEQ: AtomicU64 = AtomicU64::new(1);

struct AppState {
    config: Config,
    pool: WarmPool,
    sessions: SessionManager,
    cache: ResponseCache,
    probe: HttpProbe,
    metrics: Metrics,
    auth: AuthGuard,
    user_agent: String,
}

#[derive(Deserialize, Default)]
struct StatsQuery {
    format: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ProbeFallback {
    FallBackToChrome,
    Fail(StatusCode, &'static str),
}

fn v1_reply(
    start: u128,
    code: StatusCode,
    message: impl Into<String>,
    solution: Option<Solution>,
    session: Option<String>,
    sessions: Option<Vec<String>>,
) -> (StatusCode, Json<V1Response>) {
    (
        code,
        Json(V1Response {
            status: if code.is_success() { "ok" } else { "error" }.into(),
            message: message.into(),
            solution,
            start_timestamp: start,
            end_timestamp: now_millis(),
            version: VERSION,
            session,
            sessions,
        }),
    )
}

fn err_reply(
    start: u128,
    metrics: &Metrics,
    code: StatusCode,
    message: impl Into<String>,
    target: &str,
) -> (StatusCode, Json<V1Response>) {
    if code == StatusCode::GATEWAY_TIMEOUT {
        metrics.record_timeout(target);
    } else {
        metrics.record_error(code.as_u16(), target);
    }
    v1_reply(start, code, message, None, None, None)
}

fn parse_timeout_ms(req: &V1Request, wait_secs: u64) -> Result<u64, &'static str> {
    let millis = req.max_timeout.unwrap_or(DEFAULT_MAX_TIMEOUT_MS);
    if !(1..=MAX_ALLOWED_TIMEOUT_MS).contains(&millis) || wait_secs.saturating_mul(1000) >= millis {
        return Err("Expected maxTimeout of 1..120000 ms and a shorter wait");
    }
    Ok(millis)
}

fn is_cache_and_probe_eligible(req: &V1Request, method: RequestMethod, wait_secs: u64) -> bool {
    if method != RequestMethod::Get {
        return false;
    }
    if req.session.is_some()
        || req.proxy.is_some()
        || req.tabs_till_verify.is_some()
        || req.return_only_cookies.unwrap_or(false)
        || req.return_screenshot.unwrap_or(false)
        || req.block_media.unwrap_or(false)
        || wait_secs > 0
        || req.cookies.as_deref().is_some_and(|c| !c.is_empty())
    {
        return false;
    }
    if let Some(headers) = req.headers.as_ref() {
        if headers.keys().any(|k| {
            matches!(
                k.to_ascii_lowercase().as_str(),
                "authorization" | "cookie" | "proxy-authorization"
            )
        }) {
            return false;
        }
    }
    true
}

fn decide_probe_error(
    err: &ProbeError,
    remaining: Duration,
    probe_max_body_bytes: usize,
    max_response_bytes: usize,
) -> ProbeFallback {
    match err {
        ProbeError::OriginNotAllowed => ProbeFallback::Fail(
            StatusCode::BAD_REQUEST,
            "URL is outside the configured origins",
        ),
        ProbeError::Ssrf(_) => {
            ProbeFallback::Fail(StatusCode::BAD_REQUEST, "URL blocked by SSRF policy")
        }
        ProbeError::InvalidHeader(_) => {
            ProbeFallback::Fail(StatusCode::BAD_REQUEST, "Invalid request header")
        }
        ProbeError::BodyTooLarge { .. } => {
            if max_response_bytes > probe_max_body_bytes && !remaining.is_zero() {
                ProbeFallback::FallBackToChrome
            } else {
                ProbeFallback::Fail(
                    StatusCode::BAD_GATEWAY,
                    "Response body exceeded maximum allowed size",
                )
            }
        }
        ProbeError::Timeout => {
            if remaining <= PROBE_TIMEOUT_FALLBACK_FLOOR {
                ProbeFallback::Fail(StatusCode::GATEWAY_TIMEOUT, "Render timed out")
            } else {
                ProbeFallback::FallBackToChrome
            }
        }
        ProbeError::Config(_)
        | ProbeError::InvalidRedirect
        | ProbeError::TooManyRedirects(_)
        | ProbeError::Http(_) => {
            if remaining.is_zero() {
                ProbeFallback::Fail(StatusCode::GATEWAY_TIMEOUT, "Render timed out")
            } else {
                ProbeFallback::FallBackToChrome
            }
        }
    }
}

fn is_turnstile_anonymous(req: &V1Request) -> bool {
    req.session.is_none()
        && req.proxy.is_none()
        && req.cookies.as_ref().map_or(true, |c| c.is_empty())
        && req.headers.as_ref().map_or(true, |h| h.is_empty())
        && req.user_agent.is_none()
}

fn map_session_error(err: SessionError) -> (StatusCode, String) {
    match err {
        SessionError::InvalidName => (StatusCode::BAD_REQUEST, "Invalid session id".to_owned()),
        SessionError::AlreadyExists => (StatusCode::CONFLICT, "Session already exists".to_owned()),
        SessionError::NotFound => (
            StatusCode::NOT_FOUND,
            "The session doesn't exist.".to_owned(),
        ),
        SessionError::CapacityReached => (
            StatusCode::TOO_MANY_REQUESTS,
            "Maximum session limit reached".to_owned(),
        ),
        SessionError::ProxyMismatch => (
            StatusCode::BAD_REQUEST,
            "Requested proxy does not match session proxy".to_owned(),
        ),
        SessionError::Browser(e) => {
            if e.downcast_ref::<ChallengeFailure>().is_some() {
                (StatusCode::BAD_GATEWAY, e.to_string())
            } else {
                logging::log_error("session_browser", &*e);
                (
                    StatusCode::BAD_GATEWAY,
                    "Chrome could not render the requested document".to_owned(),
                )
            }
        }
    }
}

fn generate_session_id() -> String {
    let mut bytes = [0u8; 16];
    if fs::File::open("/dev/urandom")
        .and_then(|mut f| f.read_exact(&mut bytes))
        .is_ok()
    {
        let mut out = String::with_capacity(32);
        for b in bytes {
            let _ = write!(out, "{b:02x}");
        }
        out
    } else {
        let seq = SESSION_SEQ.fetch_add(1, Ordering::Relaxed);
        format!("sess-{}-{}-{}", std::process::id(), now_millis(), seq)
    }
}

fn reaper_interval(idle_ttl_secs: u64) -> Duration {
    if idle_ttl_secs == 0 {
        Duration::from_secs(60)
    } else {
        Duration::from_secs(idle_ttl_secs.clamp(1, 60))
    }
}

async fn require_auth(State(auth): State<AuthGuard>, req: Request, next: Next) -> Response {
    if auth.check_headers(req.headers()) {
        return next.run(req).await;
    }
    let start = now_millis();
    v1_reply(
        start,
        StatusCode::UNAUTHORIZED,
        "Unauthorized",
        None,
        None,
        None,
    )
    .into_response()
}

async fn root(State(state): State<Arc<AppState>>) -> Json<RootResponse> {
    Json(RootResponse {
        msg: "Bypassarr-rs Chrome",
        version: VERSION,
        user_agent: state.user_agent.clone(),
        engine: ENGINE,
    })
}

async fn health(State(state): State<Arc<AppState>>) -> (StatusCode, Json<HealthResponse>) {
    let up = state.pool.health_check().await;
    state
        .metrics
        .set_warm_pool(state.pool.pool_size() as u64, state.pool.ready_count() as u64);
    (
        if up {
            StatusCode::OK
        } else {
            StatusCode::SERVICE_UNAVAILABLE
        },
        Json(HealthResponse {
            status: if up { "ok" } else { "unavailable" },
            engine: ENGINE,
            version: VERSION,
        }),
    )
}

async fn ready(State(state): State<Arc<AppState>>) -> Json<ReadyResponse> {
    let warm_pool_ready = state.pool.ready_count();
    let warm_pool_size = state.pool.pool_size();
    let active_sessions = state.sessions.active_count();
    let snap = state.metrics.snapshot();
    Json(ReadyResponse {
        status: if warm_pool_ready > 0
            || state.pool.in_flight_count() > 0
            || state.pool.preparing_count() > 0
        {
            "ok"
        } else {
            "degraded"
        },
        engine: ENGINE,
        version: VERSION,
        warm_pool_ready,
        warm_pool_size,
        active_requests: snap.active_requests as usize,
        active_sessions,
        max_concurrent_solves: state.pool.max_concurrent_solves(),
    })
}

async fn stats(State(state): State<Arc<AppState>>, Query(query): Query<StatsQuery>) -> Response {
    let snapshot = state.metrics.snapshot_with_pool(
        state.sessions.active_count() as u64,
        state.pool.pool_size() as u64,
        state.pool.ready_count() as u64,
    );
    if query
        .format
        .as_deref()
        .is_some_and(|f| f.eq_ignore_ascii_case("json"))
    {
        (StatusCode::OK, Json(stats_json(&snapshot))).into_response()
    } else {
        (
            StatusCode::OK,
            [(header::CONTENT_TYPE, "text/html; charset=utf-8")],
            stats_html(&snapshot),
        )
            .into_response()
    }
}

async fn prometheus_metrics(State(state): State<Arc<AppState>>) -> Response {
    let snapshot = state.metrics.snapshot_with_pool(
        state.sessions.active_count() as u64,
        state.pool.pool_size() as u64,
        state.pool.ready_count() as u64,
    );
    (
        StatusCode::OK,
        [(header::CONTENT_TYPE, PROMETHEUS_CONTENT_TYPE)],
        prometheus_text(&snapshot),
    )
        .into_response()
}

async fn v1(
    State(state): State<Arc<AppState>>,
    Json(req): Json<V1Request>,
) -> (StatusCode, Json<V1Response>) {
    let start = now_millis();
    let _active = state.metrics.track_request();
    match req.cmd.as_deref() {
        Some("sessions.list") => {
            let list = state.sessions.list().await;
            state.metrics.set_active_sessions(list.len() as u64);
            state.metrics.record_ok();
            v1_reply(start, StatusCode::OK, "", None, None, Some(list))
        }
        Some("sessions.create") => handle_sessions_create(&state, req, start).await,
        Some("sessions.destroy") => handle_sessions_destroy(&state, req, start).await,
        Some("request.get") => handle_render(&state, req, RequestMethod::Get, start).await,
        Some("request.post") => handle_render(&state, req, RequestMethod::Post, start).await,
        _ => err_reply(
            start,
            &state.metrics,
            StatusCode::BAD_REQUEST,
            "Supported commands are request.get, request.post, sessions.create, sessions.list, and sessions.destroy",
            "api",
        ),
    }
}

async fn handle_sessions_create(
    state: &AppState,
    req: V1Request,
    start: u128,
) -> (StatusCode, Json<V1Response>) {
    let millis = match parse_timeout_ms(&req, 0) {
        Ok(ms) => ms,
        Err(msg) => {
            return err_reply(start, &state.metrics, StatusCode::BAD_REQUEST, msg, "sessions");
        }
    };
    let id = match req.session.as_deref() {
        Some(raw) => {
            if !validate_session_name(raw) {
                return err_reply(
                    start,
                    &state.metrics,
                    StatusCode::BAD_REQUEST,
                    "Invalid session id",
                    "sessions",
                );
            }
            raw.to_owned()
        }
        None => generate_session_id(),
    };
    match timeout(
        Duration::from_millis(millis),
        state.sessions.create(
            &id,
            req.proxy.clone(),
            req.user_agent.as_deref(),
            req.session_ttl_minutes,
        ),
    )
    .await
    {
        Ok(Ok(())) => {
            state
                .metrics
                .set_active_sessions(state.sessions.active_count() as u64);
            state.metrics.record_ok();
            v1_reply(
                start,
                StatusCode::OK,
                "Session created successfully.",
                None,
                Some(id),
                None,
            )
        }
        Ok(Err(err)) => {
            let (code, msg) = map_session_error(err);
            state
                .metrics
                .set_active_sessions(state.sessions.active_count() as u64);
            err_reply(start, &state.metrics, code, msg, "sessions")
        }
        Err(_) => {
            state
                .metrics
                .set_active_sessions(state.sessions.active_count() as u64);
            err_reply(
                start,
                &state.metrics,
                StatusCode::GATEWAY_TIMEOUT,
                "Session creation timed out",
                "sessions",
            )
        }
    }
}

async fn handle_sessions_destroy(
    state: &AppState,
    req: V1Request,
    start: u128,
) -> (StatusCode, Json<V1Response>) {
    let Some(id) = req.session.as_deref() else {
        return err_reply(
            start,
            &state.metrics,
            StatusCode::BAD_REQUEST,
            "Missing session id",
            "sessions",
        );
    };
    if !validate_session_name(id) {
        return err_reply(
            start,
            &state.metrics,
            StatusCode::BAD_REQUEST,
            "Invalid session id",
            "sessions",
        );
    }
    let millis = match parse_timeout_ms(&req, 0) {
        Ok(ms) => ms,
        Err(msg) => {
            return err_reply(start, &state.metrics, StatusCode::BAD_REQUEST, msg, "sessions");
        }
    };
    match timeout(Duration::from_millis(millis), state.sessions.destroy(id)).await {
        Ok(Ok(())) => {
            state
                .metrics
                .set_active_sessions(state.sessions.active_count() as u64);
            state.metrics.record_ok();
            v1_reply(
                start,
                StatusCode::OK,
                "The session has been removed.",
                None,
                None,
                None,
            )
        }
        Ok(Err(err)) => {
            let (code, msg) = map_session_error(err);
            state
                .metrics
                .set_active_sessions(state.sessions.active_count() as u64);
            err_reply(start, &state.metrics, code, msg, "sessions")
        }
        Err(_) => {
            state
                .metrics
                .set_active_sessions(state.sessions.active_count() as u64);
            err_reply(
                start,
                &state.metrics,
                StatusCode::GATEWAY_TIMEOUT,
                "Session destroy timed out",
                "sessions",
            )
        }
    }
}

async fn handle_render(
    state: &AppState,
    req: V1Request,
    method: RequestMethod,
    start: u128,
) -> (StatusCode, Json<V1Response>) {
    if method == RequestMethod::Get && req.post_data.is_some() {
        return err_reply(
            start,
            &state.metrics,
            StatusCode::BAD_REQUEST,
            "postData is only supported for request.post",
            "api",
        );
    }
    let Some(url) = req.url.as_deref() else {
        return err_reply(
            start,
            &state.metrics,
            StatusCode::BAD_REQUEST,
            "Missing url",
            "api",
        );
    };
    if !origin_allowed(
        &state.config.render_origins,
        state.config.allow_all_origins,
        url,
    ) {
        return err_reply(
            start,
            &state.metrics,
            StatusCode::BAD_REQUEST,
            "URL is outside the configured origins",
            url,
        );
    }
    let wait_secs = req.wait_in_seconds.unwrap_or(0);
    let millis = match parse_timeout_ms(&req, wait_secs) {
        Ok(ms) => ms,
        Err(msg) => return err_reply(start, &state.metrics, StatusCode::BAD_REQUEST, msg, url),
    };
    if let Some(id) = req.session.as_deref() {
        if !validate_session_name(id) {
            return err_reply(
                start,
                &state.metrics,
                StatusCode::BAD_REQUEST,
                "Invalid session id",
                url,
            );
        }
    }

    let deadline = Instant::now() + Duration::from_millis(millis);
    let no_proxy = req.proxy.is_none() && state.config.proxy_url.is_none();
    if !state.config.allow_private_urls && no_proxy {
        match timeout_at(deadline, ssrf::validate_url_resolved(url, false)).await {
            Ok(Ok(_)) => {}
            Ok(Err(e)) => {
                return err_reply(
                    start,
                    &state.metrics,
                    StatusCode::BAD_REQUEST,
                    e.to_string(),
                    url,
                );
            }
            Err(_) => {
                return err_reply(
                    start,
                    &state.metrics,
                    StatusCode::GATEWAY_TIMEOUT,
                    "Render timed out",
                    url,
                );
            }
        }
    } else if let Err(e) = ssrf::validate_url(url, state.config.allow_private_urls) {
        return err_reply(
            start,
            &state.metrics,
            StatusCode::BAD_REQUEST,
            e.to_string(),
            url,
        );
    }

    let opts = RenderOptions {
        url: url.to_owned(),
        method,
        post_data: req.post_data.clone(),
        headers: req.headers.clone(),
        cookies: req.cookies.clone(),
        user_agent: req.user_agent.clone(),
        wait_secs,
        max_bytes: state.config.max_response_bytes,
        return_only_cookies: req.return_only_cookies.unwrap_or(false),
        return_screenshot: req.return_screenshot.unwrap_or(false),
        block_media: req.block_media.unwrap_or(state.config.disable_media),
        ignore_cert_errors: state.config.ignore_certificate_errors,
        proxy: req.proxy.clone(),
        tabs_till_verify: req.tabs_till_verify,
        deadline: Some(deadline),
        turnstile_anonymous: is_turnstile_anonymous(&req),
    };

    if is_cache_and_probe_eligible(&req, method, wait_secs) {
        let key = cache_key(url, req.user_agent.as_deref(), req.headers.as_ref());
        let leader_guard = if state.cache.is_enabled() {
            match timeout_at(deadline, state.cache.acquire_or_wait(&key)).await {
                Ok(AcquireResult::Hit(sol)) | Ok(AcquireResult::Shared(sol)) => {
                    state.metrics.record_cache_hit();
                    state.metrics.record_ok();
                    return v1_reply(
                        start,
                        StatusCode::OK,
                        "Served from cache",
                        Some(sol),
                        None,
                        None,
                    );
                }
                Ok(AcquireResult::Leader(guard)) => {
                    state.metrics.record_cache_miss();
                    Some(guard)
                }
                Err(_) => {
                    return err_reply(
                        start,
                        &state.metrics,
                        StatusCode::GATEWAY_TIMEOUT,
                        "Render timed out",
                        url,
                    );
                }
            }
        } else {
            None
        };

        if state.config.http_probe_first {
            let remaining_ms = deadline
                .saturating_duration_since(Instant::now())
                .as_millis()
                .min(u64::MAX as u128) as u64;
            if remaining_ms == 0 {
                return err_reply(
                    start,
                    &state.metrics,
                    StatusCode::GATEWAY_TIMEOUT,
                    "Render timed out",
                    url,
                );
            }
            let probe_req = ProbeRequest {
                url: url.to_owned(),
                method: ProbeMethod::Get,
                headers: req.headers.clone(),
                user_agent: req.user_agent.clone(),
                proxy: None,
                ignore_cert_errors: Some(state.config.ignore_certificate_errors),
                max_timeout_ms: Some(remaining_ms),
            };
            match state.probe.fetch(&probe_req).await {
                Ok(resp) => {
                    if turnstile::response_looks_like_challenge(
                        resp.status,
                        &resp.body,
                        &resp.headers,
                    ) {
                        tracing::info!("HTTP probe returned a challenge page; falling back to Chrome");
                    } else {
                        let sol = Solution {
                            url: resp.url,
                            status: resp.status,
                            headers: resp.headers,
                            response: resp.body,
                            cookies: Vec::new(),
                            screenshot: None,
                            turnstile_token: None,
                            user_agent: resp.user_agent,
                        };
                        if let Some(guard) = leader_guard {
                            if sol.status < 500 && sol.turnstile_token.is_none() {
                                guard.complete(sol.clone());
                            }
                        }
                        state.metrics.record_probe_hit();
                        state.metrics.record_ok();
                        return v1_reply(
                            start,
                            StatusCode::OK,
                            "Fetched with HTTP probe",
                            Some(sol),
                            None,
                            None,
                        );
                    }
                }
                Err(err) => {
                    let remaining = deadline.saturating_duration_since(Instant::now());
                    if let ProbeFallback::Fail(code, msg) = decide_probe_error(
                        &err,
                        remaining,
                        state.config.probe_max_body_bytes,
                        state.config.max_response_bytes,
                    ) {
                        return err_reply(start, &state.metrics, code, msg, url);
                    }
                    logging::log_error("probe", &err);
                }
            }
        }

        return match timeout_at(deadline, state.pool.render(&opts)).await {
            Ok(Ok(sol)) => {
                if let Some(guard) = leader_guard {
                    if sol.status < 500 && sol.turnstile_token.is_none() {
                        guard.complete(sol.clone());
                    }
                }
                state.metrics.record_browser_render();
                state
                    .metrics
                    .set_warm_pool(state.pool.pool_size() as u64, state.pool.ready_count() as u64);
                state.metrics.record_ok();
                v1_reply(
                    start,
                    StatusCode::OK,
                    "Rendered with Chrome",
                    Some(sol),
                    None,
                    None,
                )
            }
            Ok(Err(e)) => {
                let message = if e.downcast_ref::<ChallengeFailure>().is_some() {
                    e.to_string()
                } else {
                    logging::log_error("render", &*e);
                    "Chrome could not render the requested document".to_owned()
                };
                err_reply(
                    start,
                    &state.metrics,
                    StatusCode::BAD_GATEWAY,
                    message,
                    url,
                )
            }
            Err(_) => err_reply(
                start,
                &state.metrics,
                StatusCode::GATEWAY_TIMEOUT,
                "Render timed out",
                url,
            ),
        };
    }

    if let Some(session_id) = req.session.as_deref() {
        match timeout_at(deadline, state.sessions.render(session_id, &opts)).await {
            Ok(Ok(sol)) => {
                state.metrics.record_browser_render();
                state
                    .metrics
                    .set_active_sessions(state.sessions.active_count() as u64);
                state.metrics.record_ok();
                v1_reply(
                    start,
                    StatusCode::OK,
                    "Rendered with Chrome",
                    Some(sol),
                    None,
                    None,
                )
            }
            Ok(Err(err)) => {
                let (code, msg) = map_session_error(err);
                state
                    .metrics
                    .set_active_sessions(state.sessions.active_count() as u64);
                err_reply(start, &state.metrics, code, msg, url)
            }
            Err(_) => {
                state
                    .metrics
                    .set_active_sessions(state.sessions.active_count() as u64);
                err_reply(
                    start,
                    &state.metrics,
                    StatusCode::GATEWAY_TIMEOUT,
                    "Render timed out",
                    url,
                )
            }
        }
    } else {
        match timeout_at(deadline, state.pool.render(&opts)).await {
            Ok(Ok(sol)) => {
                state.metrics.record_browser_render();
                state
                    .metrics
                    .set_warm_pool(state.pool.pool_size() as u64, state.pool.ready_count() as u64);
                state.metrics.record_ok();
                v1_reply(
                    start,
                    StatusCode::OK,
                    "Rendered with Chrome",
                    Some(sol),
                    None,
                    None,
                )
            }
            Ok(Err(e)) => {
                logging::log_error("render", &*e);
                let message = if e.downcast_ref::<ChallengeFailure>().is_some() {
                    e.to_string()
                } else {
                    "Chrome could not render the requested document".to_owned()
                };
                err_reply(
                    start,
                    &state.metrics,
                    StatusCode::BAD_GATEWAY,
                    message,
                    url,
                )
            }
            Err(_) => err_reply(
                start,
                &state.metrics,
                StatusCode::GATEWAY_TIMEOUT,
                "Render timed out",
                url,
            ),
        }
    }
}

async fn shutdown() {
    #[cfg(unix)]
    {
        let mut sigterm =
            tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
                .expect("failed to install SIGTERM handler");
        tokio::select! {
            _ = tokio::signal::ctrl_c() => (),
            _ = sigterm.recv() => (),
        }
    }
    #[cfg(not(unix))]
    {
        let _ = tokio::signal::ctrl_c().await;
    }
}

#[tokio::main]
async fn main() -> Result<()> {
    let config = Config::from_env()?;
    logging::init(&config.log_level)?;
    if !config.allow_private_urls {
        for origin in &config.render_origins {
            timeout(
                Duration::from_secs(5),
                ssrf::validate_url_resolved(origin, false),
            )
            .await??;
        }
    }

    let turnstile_runtime = TurnstileRuntime::new(
        CaptchaSolver::new(config.captcha.clone()),
        TokenCache::new(
            config.turnstile_cache_ttl,
            config.turnstile_cache_max_entries,
        ),
        config.solve_wait_secs,
    );
    let launch_config = BrowserLaunchConfig {
        origins: config.render_origins.clone(),
        allow_all_origins: config.allow_all_origins,
        allow_private_urls: config.allow_private_urls,
        chrome_bin: config.chrome_bin.clone(),
        no_sandbox: config.chrome_no_sandbox,
        background_ui: config.chrome_background_ui,
        spare_renderer: config.chrome_spare_renderer,
        timings: config.chrome_timings,
        ignore_cert_errors: config.ignore_certificate_errors,
        headless: config.headless,
        default_proxy: config.default_proxy(),
        turnstile: turnstile_runtime,
    };
    let pool = WarmPool::start(WarmPoolConfig {
        pool_size: config.warm_pool_size,
        max_concurrent_solves: config.max_concurrent_solves,
        prewarm: config.chrome_prewarm,
        recycle: RecyclePolicy {
            max_uses: config.warm_pool_recycle_uses,
            max_age_secs: config.warm_pool_recycle_seconds,
            idle_timeout_secs: config.warm_pool_idle_timeout,
        },
        launch: launch_config.clone(),
    })
    .await?;
    let user_agent = pool.default_user_agent().to_owned();
    let sessions = SessionManager::new(
        SessionPolicy {
            max_sessions: config.max_sessions,
            idle_ttl_secs: config.session_idle_ttl_seconds,
        },
        launch_config,
    );
    let cache = ResponseCache::new(
        config.response_cache_ttl,
        config.max_response_cache_entries,
        config.max_response_cache_body_bytes,
        config.max_response_cache_total_bytes,
    );
    let probe = HttpProbe::new(ProbeConfig {
        origins: config.render_origins.clone(),
        allow_all_origins: config.allow_all_origins,
        allow_private_urls: config.allow_private_urls,
        timeout_secs: config.http_probe_timeout,
        max_body_bytes: config.probe_max_body_bytes,
        max_redirects: DEFAULT_MAX_REDIRECTS,
        ignore_cert_errors: config.ignore_certificate_errors,
        default_proxy: config.default_proxy(),
    })?;
    let metrics = Metrics::new();
    metrics.set_warm_pool(pool.pool_size() as u64, pool.ready_count() as u64);
    metrics.set_active_sessions(sessions.active_count() as u64);
    let auth = AuthGuard::new(config.api_token.clone());

    let state = Arc::new(AppState {
        config,
        pool,
        sessions,
        cache,
        probe,
        metrics,
        auth,
        user_agent,
    });

    let (shutdown_tx, reaper_rx) = watch::channel(false);
    let reaper_sessions = state.sessions.clone();
    let reaper_metrics = state.metrics.clone();
    let interval = reaper_interval(state.config.session_idle_ttl_seconds);
    let reaper_handle = tokio::spawn(async move {
        let mut shutdown_rx = reaper_rx;
        let mut ticker = tokio::time::interval(interval);
        ticker.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        ticker.tick().await;
        loop {
            tokio::select! {
                _ = ticker.tick() => {
                    reaper_sessions.reap_idle().await;
                    reaper_metrics.set_active_sessions(reaper_sessions.active_count() as u64);
                }
                changed = shutdown_rx.changed() => {
                    if changed.is_err() || *shutdown_rx.borrow() {
                        break;
                    }
                }
            }
        }
    });

    let prom_handle = if state.config.prometheus_enabled {
        let prom_listener = tokio::net::TcpListener::bind((
            state.config.prometheus_host.as_str(),
            state.config.prometheus_port,
        ))
        .await?;
        tracing::info!("Prometheus metrics listening");
        let prom_app = Router::new()
            .route("/metrics", get(prometheus_metrics))
            .with_state(state.clone());
        let mut prom_rx = shutdown_tx.subscribe();
        Some(tokio::spawn(async move {
            let prom_shutdown = async move {
                while prom_rx.changed().await.is_ok() {
                    if *prom_rx.borrow() {
                        break;
                    }
                }
            };
            if let Err(err) = axum::serve(prom_listener, prom_app)
                .with_graceful_shutdown(prom_shutdown)
                .await
            {
                logging::log_error("prometheus_listener", &err);
            }
        }))
    } else {
        None
    };

    let protected = Router::new()
        .route("/stats", get(stats))
        .route("/v1", post(v1))
        .route_layer(middleware::from_fn_with_state(
            state.auth.clone(),
            require_auth,
        ));
    let app = Router::new()
        .route("/", get(root))
        .route("/health", get(health))
        .route("/ready", get(ready))
        .merge(protected)
        .layer(DefaultBodyLimit::max(MAX_REQUEST_BODY_BYTES))
        .with_state(state.clone());

    let listener =
        tokio::net::TcpListener::bind((state.config.host.as_str(), state.config.port)).await?;
    tracing::info!("Chrome renderer listening");
    axum::serve(listener, app)
        .with_graceful_shutdown(shutdown())
        .await?;

    let _ = shutdown_tx.send(true);
    let _ = timeout(Duration::from_secs(5), reaper_handle).await;
    if let Some(handle) = prom_handle {
        let _ = timeout(Duration::from_secs(5), handle).await;
    }
    state.pool.shutdown().await;
    state.sessions.shutdown().await;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use dto::{ProxyConfig, RequestCookie};
    use std::collections::HashMap;

    #[test]
    fn origins_are_exact() {
        let list = [config::parse_origin("https://EXAMPLE.org:443/").unwrap()];
        assert!(origin_allowed(&list, false, "https://example.org/path?q=1"));
        for u in [
            "https://example.org.evil/",
            "http://example.org/",
            "https://example.org:444/",
            "file:///etc/hosts",
            "https://user@example.org/",
            "blob:https://example.org/id",
        ] {
            assert!(!origin_allowed(&list, false, u));
        }
    }

    #[test]
    fn reject_rules_that_are_not_origins() {
        for s in [
            "*",
            "http://*.org",
            "https://example.org/path",
            "http://a;example.org",
            "file:///",
        ] {
            assert!(config::parse_origin(s).is_err());
        }
    }

    #[test]
    fn eligibility_matches_anonymous_get_rules() {
        let base = V1Request::default();
        assert!(is_cache_and_probe_eligible(&base, RequestMethod::Get, 0));
        assert!(!is_cache_and_probe_eligible(&base, RequestMethod::Post, 0));
        assert!(!is_cache_and_probe_eligible(&base, RequestMethod::Get, 1));

        let with_empty_cookies = V1Request {
            cookies: Some(Vec::new()),
            ..Default::default()
        };
        assert!(is_cache_and_probe_eligible(
            &with_empty_cookies,
            RequestMethod::Get,
            0
        ));

        let mut benign_headers = HashMap::new();
        benign_headers.insert("Accept".to_owned(), "text/html".to_owned());
        assert!(is_cache_and_probe_eligible(
            &V1Request {
                headers: Some(benign_headers),
                ..Default::default()
            },
            RequestMethod::Get,
            0
        ));

        let ineligible_cases = [
            V1Request {
                session: Some("s1".to_owned()),
                ..Default::default()
            },
            V1Request {
                proxy: Some(ProxyConfig {
                    url: "http://127.0.0.1:8080".to_owned(),
                    username: None,
                    password: None,
                }),
                ..Default::default()
            },
            V1Request {
                cookies: Some(vec![RequestCookie {
                    name: "sid".to_owned(),
                    value: "1".to_owned(),
                    domain: None,
                    path: None,
                }]),
                ..Default::default()
            },
            V1Request {
                return_only_cookies: Some(true),
                ..Default::default()
            },
            V1Request {
                return_screenshot: Some(true),
                ..Default::default()
            },
            V1Request {
                block_media: Some(true),
                ..Default::default()
            },
            V1Request {
                tabs_till_verify: Some(1),
                ..Default::default()
            },
            V1Request {
                headers: Some(HashMap::from([(
                    "Authorization".to_owned(),
                    "Bearer x".to_owned(),
                )])),
                ..Default::default()
            },
            V1Request {
                headers: Some(HashMap::from([("cookie".to_owned(), "a=b".to_owned())])),
                ..Default::default()
            },
            V1Request {
                headers: Some(HashMap::from([(
                    "Proxy-Authorization".to_owned(),
                    "Basic x".to_owned(),
                )])),
                ..Default::default()
            },
        ];
        for req in ineligible_cases {
            assert!(!is_cache_and_probe_eligible(&req, RequestMethod::Get, 0));
        }
    }

    #[test]
    fn probe_error_mapping_and_fallback_rules() {
        let one_sec = Duration::from_secs(1);
        assert_eq!(
            decide_probe_error(&ProbeError::OriginNotAllowed, one_sec, 100, 100),
            ProbeFallback::Fail(
                StatusCode::BAD_REQUEST,
                "URL is outside the configured origins"
            )
        );
        assert_eq!(
            decide_probe_error(
                &ProbeError::InvalidHeader("bad".to_owned()),
                one_sec,
                100,
                100
            ),
            ProbeFallback::Fail(StatusCode::BAD_REQUEST, "Invalid request header")
        );
        assert_eq!(
            decide_probe_error(
                &ProbeError::Ssrf(ssrf::SsrfError::BlockedAddress),
                one_sec,
                100,
                100
            ),
            ProbeFallback::Fail(StatusCode::BAD_REQUEST, "URL blocked by SSRF policy")
        );
        assert_eq!(
            decide_probe_error(
                &ProbeError::BodyTooLarge {
                    limit: 100,
                    actual: Some(200)
                },
                one_sec,
                100,
                100
            ),
            ProbeFallback::Fail(
                StatusCode::BAD_GATEWAY,
                "Response body exceeded maximum allowed size"
            )
        );
        assert_eq!(
            decide_probe_error(
                &ProbeError::BodyTooLarge {
                    limit: 100,
                    actual: Some(200)
                },
                one_sec,
                100,
                200
            ),
            ProbeFallback::FallBackToChrome
        );
        assert_eq!(
            decide_probe_error(
                &ProbeError::BodyTooLarge {
                    limit: 100,
                    actual: Some(200)
                },
                Duration::ZERO,
                100,
                200
            ),
            ProbeFallback::Fail(
                StatusCode::BAD_GATEWAY,
                "Response body exceeded maximum allowed size"
            )
        );
        assert_eq!(
            decide_probe_error(&ProbeError::Timeout, Duration::from_millis(10), 100, 100),
            ProbeFallback::Fail(StatusCode::GATEWAY_TIMEOUT, "Render timed out")
        );
        assert_eq!(
            decide_probe_error(&ProbeError::Timeout, one_sec, 100, 100),
            ProbeFallback::FallBackToChrome
        );
        assert_eq!(
            decide_probe_error(
                &ProbeError::Http("conn reset".to_owned()),
                one_sec,
                100,
                100
            ),
            ProbeFallback::FallBackToChrome
        );
        assert_eq!(
            decide_probe_error(
                &ProbeError::Http("conn reset".to_owned()),
                Duration::ZERO,
                100,
                100
            ),
            ProbeFallback::Fail(StatusCode::GATEWAY_TIMEOUT, "Render timed out")
        );
    }

    #[test]
    fn session_error_mapping_returns_expected_statuses() {
        assert_eq!(
            map_session_error(SessionError::InvalidName).0,
            StatusCode::BAD_REQUEST
        );
        assert_eq!(
            map_session_error(SessionError::AlreadyExists).0,
            StatusCode::CONFLICT
        );
        assert_eq!(
            map_session_error(SessionError::NotFound).0,
            StatusCode::NOT_FOUND
        );
        assert_eq!(
            map_session_error(SessionError::CapacityReached).0,
            StatusCode::TOO_MANY_REQUESTS
        );
        assert_eq!(
            map_session_error(SessionError::ProxyMismatch).0,
            StatusCode::BAD_REQUEST
        );
        assert_eq!(
            map_session_error(SessionError::Browser(anyhow::anyhow!("boom"))).0,
            StatusCode::BAD_GATEWAY
        );
    }

    #[test]
    fn timeout_validation_enforces_bounds() {
        assert_eq!(parse_timeout_ms(&V1Request::default(), 0).unwrap(), 60_000);
        assert!(parse_timeout_ms(
            &V1Request {
                max_timeout: Some(0),
                ..Default::default()
            },
            0
        )
        .is_err());
        assert!(parse_timeout_ms(
            &V1Request {
                max_timeout: Some(120_001),
                ..Default::default()
            },
            0
        )
        .is_err());
        assert!(parse_timeout_ms(
            &V1Request {
                max_timeout: Some(5_000),
                ..Default::default()
            },
            5
        )
        .is_err());
        assert_eq!(
            parse_timeout_ms(
                &V1Request {
                    max_timeout: Some(5_000),
                    ..Default::default()
                },
                4
            )
            .unwrap(),
            5_000
        );
    }

    #[test]
    fn generated_session_id_is_valid_and_unique() {
        let a = generate_session_id();
        let b = generate_session_id();
        assert!(validate_session_name(&a));
        assert!(validate_session_name(&b));
        assert_ne!(a, b);
    }

    #[tokio::test]
    async fn auth_middleware_allows_open_and_protects_routes() {
        let protected = Router::new()
            .route("/secret", get(|| async { "ok" }))
            .route_layer(middleware::from_fn_with_state(
                AuthGuard::new(Some("tok-123".to_owned())),
                require_auth,
            ));
        let app = Router::new()
            .route("/open", get(|| async { "open" }))
            .merge(protected);
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let (tx, rx) = watch::channel(false);
        let server = tokio::spawn(async move {
            let mut rx = rx;
            let _ = axum::serve(listener, app)
                .with_graceful_shutdown(async move {
                    while rx.changed().await.is_ok() {
                        if *rx.borrow() {
                            break;
                        }
                    }
                })
                .await;
        });

        let client = reqwest::Client::builder().no_proxy().build().unwrap();
        let open_resp = client
            .get(format!("http://{addr}/open"))
            .send()
            .await
            .unwrap();
        assert_eq!(open_resp.status().as_u16(), 200);

        let unauth_resp = client
            .get(format!("http://{addr}/secret"))
            .send()
            .await
            .unwrap();
        assert_eq!(unauth_resp.status().as_u16(), 401);

        let bearer_resp = client
            .get(format!("http://{addr}/secret"))
            .header("Authorization", "Bearer tok-123")
            .send()
            .await
            .unwrap();
        assert_eq!(bearer_resp.status().as_u16(), 200);

        let apikey_resp = client
            .get(format!("http://{addr}/secret"))
            .header("X-API-Key", "tok-123")
            .send()
            .await
            .unwrap();
        assert_eq!(apikey_resp.status().as_u16(), 200);

        let wrong_resp = client
            .get(format!("http://{addr}/secret"))
            .header("Authorization", "Bearer wrong")
            .send()
            .await
            .unwrap();
        assert_eq!(wrong_resp.status().as_u16(), 401);

        let _ = tx.send(true);
        let _ = server.await;
    }
}
