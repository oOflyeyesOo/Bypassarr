mod browser;
mod cache;
mod config;
mod dto;
mod probe;
mod ssrf;

use crate::browser::{CamoufoxEngine, DEFAULT_UA};
use crate::cache::AppCaches;
use crate::config::Config;
use crate::dto::{now_millis, HealthResponse, RootResponse, V1Request, V1Response};
use axum::extract::State;
use axum::http::StatusCode;
use axum::response::IntoResponse;
use axum::routing::{get, post};
use axum::{Json, Router};
use std::sync::Arc;
use std::time::Duration;
use tracing_subscriber::EnvFilter;

const VERSION: &str = env!("CARGO_PKG_VERSION");

struct AppState {
    config: Config,
    caches: AppCaches,
    client: reqwest::Client,
    engine: CamoufoxEngine,
}

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    let filter = EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info"));
    tracing_subscriber::fmt().with_env_filter(filter).init();

    if std::env::args().any(|arg| arg == "--fetch") {
        let dir = camoufox_pkgman::install().await?;
        tracing::info!(dir = %dir.display(), "Camoufox browser installed");
        return Ok(());
    }

    let config = Config::from_env();
    let client = reqwest::Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .build()?;

    let addr = format!("{}:{}", config.host, config.port);
    let state = Arc::new(AppState {
        caches: AppCaches::new(config.cookie_cache_ttl, config.response_cache_ttl),
        engine: CamoufoxEngine::new(&config),
        config,
        client,
    });

    // Start Camoufox during server bind/startup so the first public request does
    // not pay the full Firefox process + Juggler handshake cost.
    let warm_state = Arc::clone(&state);
    tokio::spawn(async move {
        warm_state.engine.warmup().await;
    });

    let app = Router::new()
        .route("/", get(root_handler))
        .route("/health", get(health_handler))
        .route("/v1", post(v1_handler))
        .with_state(state.clone());

    tracing::info!(%addr, "Bypassarr-rs listening");
    let listener = tokio::net::TcpListener::bind(&addr).await?;
    axum::serve(listener, app)
        .with_graceful_shutdown(shutdown_signal())
        .await?;

    state.engine.shutdown().await;
    Ok(())
}

async fn root_handler() -> Json<RootResponse> {
    Json(RootResponse {
        msg: "Bypassarr-rs is ready!",
        version: VERSION,
        user_agent: DEFAULT_UA.to_string(),
        engine: "camoufox-juggler-rust",
    })
}

async fn health_handler() -> Json<HealthResponse> {
    Json(HealthResponse {
        status: "ok",
        engine: "camoufox-juggler-rust",
        version: VERSION,
    })
}

async fn v1_handler(
    State(state): State<Arc<AppState>>,
    Json(req): Json<V1Request>,
) -> impl IntoResponse {
    let start = now_millis();
    let cmd = req.cmd.as_deref().unwrap_or("").trim();

    match cmd {
        "sessions.list" => (
            StatusCode::OK,
            Json(V1Response {
                status: "ok".to_string(),
                message: String::new(),
                solution: None,
                start_timestamp: start,
                end_timestamp: now_millis(),
                version: VERSION,
                sessions: Some(Vec::new()),
            }),
        ),
        "request.get" => handle_request_get(state, req, start).await,
        other => (
            StatusCode::BAD_REQUEST,
            Json(V1Response {
                status: "error".to_string(),
                message: format!("Error: Unsupported command '{other}'"),
                solution: None,
                start_timestamp: start,
                end_timestamp: now_millis(),
                version: VERSION,
                sessions: None,
            }),
        ),
    }
}

async fn handle_request_get(
    state: Arc<AppState>,
    req: V1Request,
    start: u128,
) -> (StatusCode, Json<V1Response>) {
    let Some(target_url) = req.url.as_deref().filter(|s| !s.trim().is_empty()) else {
        return error_response(StatusCode::BAD_REQUEST, "Error: Request parameter 'url' is mandatory.", start);
    };

    if let Err(err) = ssrf::validate_url_resolved(target_url, state.config.allow_private_urls).await {
        return error_response(StatusCode::BAD_REQUEST, &format!("Error: {err}"), start);
    }

    let max_timeout = Duration::from_millis(
        req.max_timeout.unwrap_or(state.config.default_max_timeout_ms),
    );

    if req.is_anonymous_probe_allowed() {
        if state.config.http_probe_first {
            if let Some(cached) = state.caches.get_response(target_url) {
                return ok_response(cached, "Challenge not detected! (response cache)", start);
            }
        }

        if state.config.http_probe_first
            || (state.config.clearance_replay && state.caches.get_clearance(target_url).is_some())
        {
            if let Some(outcome) = probe::probe_without_browser(
                &state.client,
                &state.config,
                &state.caches,
                target_url,
                DEFAULT_UA,
                max_timeout,
            )
            .await
            {
                let msg = if outcome.used_clearance {
                    "Challenge not detected! (cached clearance)"
                } else {
                    "Challenge not detected! (no browser needed)"
                };
                if !outcome.used_clearance && state.config.http_probe_first {
                    state.caches.set_response(target_url.to_string(), outcome.solution.clone());
                }
                return ok_response(outcome.solution, msg, start);
            }
        }
    }

    let wait_in_seconds = req.wait_in_seconds.unwrap_or(0);
    let expect_turnstile = req.tabs_till_verify.is_some();
    match state
        .engine
        .fetch_page(target_url, max_timeout, wait_in_seconds, expect_turnstile)
        .await
    {
        Ok((solution, message)) => {
            if let Some(cf) = solution.cookies.iter().find(|c| c.name == "cf_clearance") {
                state
                    .caches
                    .set_clearance(target_url, cf.value.clone(), solution.user_agent.clone());
            }
            ok_response(solution, &message, start)
        }
        Err(err) => error_response(StatusCode::INTERNAL_SERVER_ERROR, &format!("Error: {err:#}"), start),
    }
}

fn ok_response(solution: dto::Solution, message: &str, start: u128) -> (StatusCode, Json<V1Response>) {
    (
        StatusCode::OK,
        Json(V1Response {
            status: "ok".to_string(),
            message: message.to_string(),
            solution: Some(solution),
            start_timestamp: start,
            end_timestamp: now_millis(),
            version: VERSION,
            sessions: None,
        }),
    )
}

fn error_response(status: StatusCode, message: &str, start: u128) -> (StatusCode, Json<V1Response>) {
    (
        status,
        Json(V1Response {
            status: "error".to_string(),
            message: message.to_string(),
            solution: None,
            start_timestamp: start,
            end_timestamp: now_millis(),
            version: VERSION,
            sessions: None,
        }),
    )
}

async fn shutdown_signal() {
    let ctrl_c = async {
        let _ = tokio::signal::ctrl_c().await;
    };
    #[cfg(unix)]
    let terminate = async {
        if let Ok(mut sig) = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()) {
            sig.recv().await;
        }
    };
    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();

    tokio::select! {
        _ = ctrl_c => {},
        _ = terminate => {},
    }
}
