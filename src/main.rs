mod chrome;
mod dto;
mod ssrf;

use anyhow::{bail, ensure, Result};
use axum::{
    extract::{DefaultBodyLimit, State},
    http::StatusCode,
    routing::{get, post},
    Json, Router,
};
use chrome::Browser;
use dto::{now_millis, HealthResponse, RootResponse, V1Request, V1Response};
use std::{env, sync::Arc, time::Duration};
use tokio::{sync::Mutex, time::timeout};
use url::Url;

const ENGINE: &str = "chrome-cdp-rust";
const VERSION: &str = env!("CARGO_PKG_VERSION");

struct Service {
    origins: Vec<String>,
    browser: Arc<Mutex<Option<Browser>>>,
    prewarm: bool,
    user_agent: String,
    max_bytes: usize,
}

fn parse_origin(s: &str) -> Result<String> {
    let u = ssrf::validate_url(s, true)?;
    ensure!(
        u.username().is_empty()
            && u.password().is_none()
            && u.path() == "/"
            && u.query().is_none()
            && u.fragment().is_none(),
        "expected an origin without credentials, path, query or fragment"
    );
    let origin = u.origin().ascii_serialization();
    ensure!(
        origin
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b":/.-_[]".contains(&b)),
        "invalid origin"
    );
    Ok(origin)
}

fn allowed(origins: &[String], raw: &str) -> bool {
    Url::parse(raw).is_ok_and(|u| {
        matches!(u.scheme(), "http" | "https")
            && u.username().is_empty()
            && u.password().is_none()
            && origins.contains(&u.origin().ascii_serialization())
    })
}

async fn run(state: &Service, url: &str, wait: u64) -> Result<dto::Solution> {
    let mut guard = state.browser.clone().lock_owned().await;
    // Leave the slot empty while in flight. Cancellation or a protocol failure
    // drops the process, so no unfinished context can reach the next caller.
    let mut browser = match guard.take() {
        Some(mut b) => {
            if b.alive() {
                b
            } else {
                Browser::launch(&state.origins).await?
            }
        }
        _ => Browser::launch(&state.origins).await?,
    };
    let page = browser.render(url, wait, state.max_bytes).await?;
    if state.prewarm {
        // Transfer the same slot only after disposal. Queued requests still
        // include any unfinished preparation in their own timeout budget.
        tokio::spawn(async move {
            match timeout(Duration::from_secs(5), browser.prepare()).await {
                Ok(Ok(())) => *guard = Some(browser),
                _ => eprintln!("Discarding browser after tab preparation failed"),
            }
        });
    } else {
        *guard = Some(browser);
    }
    Ok(page)
}

async fn v1(
    State(state): State<Arc<Service>>,
    Json(req): Json<V1Request>,
) -> (StatusCode, Json<V1Response>) {
    let start = now_millis();
    let reply = |code: StatusCode, msg: &str, solution, sessions| {
        (
            code,
            Json(V1Response {
                status: if code.is_success() { "ok" } else { "error" }.into(),
                message: msg.into(),
                solution,
                sessions,
                version: VERSION,
                start_timestamp: start,
                end_timestamp: now_millis(),
            }),
        )
    };
    let bad = |s| reply(StatusCode::BAD_REQUEST, s, None, None);
    match req.cmd.as_deref() {
        Some("sessions.list") => return reply(StatusCode::OK, "", None, Some(vec![])),
        Some("request.get") => (),
        _ => return bad("Supported commands are request.get and sessions.list"),
    }
    let Some(url) = req.url.as_deref() else {
        return bad("Missing url");
    };
    if !allowed(&state.origins, url) {
        return bad("URL is outside the configured origins");
    }
    let wait = req.wait_in_seconds.unwrap_or(0);
    let millis = req.max_timeout.unwrap_or(60_000);
    if !(1..=120_000).contains(&millis) || wait.saturating_mul(1000) >= millis {
        return bad("Expected maxTimeout of 1..120000 ms and a shorter wait");
    }
    if req.session.is_some()
        || req.proxy.is_some()
        || req.user_agent.is_some()
        || req.headers.is_some()
        || req.cookies.is_some()
        || req.return_only_cookies.unwrap_or(false)
        || req.return_screenshot.unwrap_or(false)
        || req.post_data.is_some()
        || req.tabs_till_verify.is_some()
    {
        return bad("Only anonymous HTML rendering is supported");
    }
    match timeout(Duration::from_millis(millis), run(&state, url, wait)).await {
        Ok(Ok(page)) => reply(StatusCode::OK, "Rendered with Chrome", Some(page), None),
        Ok(Err(e)) => {
            eprintln!("Render failed: {e}");
            reply(
                StatusCode::BAD_GATEWAY,
                "Chrome could not render the requested document",
                None,
                None,
            )
        }
        Err(_) => reply(StatusCode::GATEWAY_TIMEOUT, "Render timed out", None, None),
    }
}

async fn health(State(state): State<Arc<Service>>) -> (StatusCode, Json<HealthResponse>) {
    let up = match state.browser.try_lock() {
        Ok(mut slot) => {
            if !slot.as_mut().is_some_and(Browser::alive) {
                *slot = timeout(Duration::from_secs(3), Browser::launch(&state.origins))
                    .await
                    .ok()
                    .and_then(Result::ok);
            }
            slot.is_some()
        }
        Err(_) => true, // in use
    };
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

async fn shutdown() {
    let mut sigterm =
        tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()).unwrap();
    tokio::select! { _=tokio::signal::ctrl_c()=>(), _=sigterm.recv()=>() }
}

#[tokio::main]
async fn main() -> Result<()> {
    let origins = env::var("RENDER_ORIGINS")
        .unwrap_or_default()
        .split(',')
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(parse_origin)
        .collect::<Result<Vec<_>>>()?;
    if origins.is_empty() {
        bail!("Set RENDER_ORIGINS to trusted, comma-separated HTTP(S) origins");
    }
    let allow_private = env::var("ALLOW_PRIVATE_URLS").as_deref() == Ok("true");
    for origin in &origins {
        timeout(
            Duration::from_secs(5),
            ssrf::validate_url_resolved(origin, allow_private),
        )
        .await??;
    }
    let max_bytes = env::var("MAX_RESPONSE_BYTES")
        .unwrap_or_else(|_| "3145728".into())
        .parse()?;
    ensure!(
        (1..=8_388_608).contains(&max_bytes),
        "MAX_RESPONSE_BYTES must be 1..8388608"
    );
    let prewarm = env::var("CHROME_PREWARM").as_deref() == Ok("true");
    let mut browser = timeout(Duration::from_secs(20), Browser::launch(&origins)).await??;
    if prewarm {
        timeout(Duration::from_secs(5), browser.prepare()).await??;
    }
    let state = Arc::new(Service {
        user_agent: browser.ua.clone(),
        browser: Arc::new(Mutex::new(Some(browser))),
        prewarm,
        origins,
        max_bytes,
    });
    let app = Router::new()
        .route(
            "/",
            get(|State(s): State<Arc<Service>>| async move {
                Json(RootResponse {
                    engine: ENGINE,
                    version: VERSION,
                    msg: "Bypassarr-rs Chrome",
                    user_agent: s.user_agent.clone(),
                })
            }),
        )
        .route("/health", get(health))
        .route("/v1", post(v1))
        .layer(DefaultBodyLimit::max(64 * 1024))
        .with_state(state.clone());
    let addr = (
        env::var("HOST").unwrap_or_else(|_| "0.0.0.0".into()),
        env::var("PORT")
            .unwrap_or_else(|_| "8191".into())
            .parse::<u16>()?,
    );
    let listener = tokio::net::TcpListener::bind(addr).await?;
    eprintln!("Chrome renderer listening on {}", listener.local_addr()?);
    axum::serve(listener, app)
        .with_graceful_shutdown(shutdown())
        .await?;
    state.browser.lock().await.take();
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn origins_are_exact() {
        let list = [parse_origin("https://EXAMPLE.org:443/").unwrap()];
        assert!(allowed(&list, "https://example.org/path?q=1"));
        for u in [
            "https://example.org.evil/",
            "http://example.org/",
            "https://example.org:444/",
            "file:///etc/hosts",
            "https://user@example.org/",
            "blob:https://example.org/id",
        ] {
            assert!(!allowed(&list, u));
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
            assert!(parse_origin(s).is_err());
        }
    }
}
