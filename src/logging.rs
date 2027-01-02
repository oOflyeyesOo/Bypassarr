use tracing_subscriber::filter::LevelFilter;

pub(crate) fn level_filter(raw: &str) -> Option<LevelFilter> {
    match raw.trim().to_ascii_lowercase().as_str() {
        "error" => Some(LevelFilter::ERROR),
        "warn" => Some(LevelFilter::WARN),
        "info" => Some(LevelFilter::INFO),
        "debug" => Some(LevelFilter::DEBUG),
        "trace" => Some(LevelFilter::TRACE),
        _ => None,
    }
}

pub(crate) fn init(level: &str) -> anyhow::Result<()> {
    let filter = tracing_subscriber::EnvFilter::try_new(level.to_ascii_lowercase())?;
    tracing_subscriber::fmt()
        .with_env_filter(filter)
        .try_init()
        .map_err(|e| anyhow::anyhow!(e))?;
    Ok(())
}

pub(crate) fn log_error(category: &'static str, error: &dyn std::error::Error) {
    let _ = error;
    tracing::error!(category, "operation failed");
}

pub(crate) fn log_render_timing(
    enabled: bool,
    render_us: u128,
    context_us: u128,
    target_us: u128,
    setup_us: u128,
    load_us: u128,
    snapshot_us: u128,
    dispose_us: u128,
    prebuilt: bool,
) {
    if !enabled {
        return;
    }
    tracing::info!(
        render_us = render_us,
        context = context_us,
        target = target_us,
        setup = setup_us,
        load = load_us,
        snapshot = snapshot_us,
        dispose = dispose_us,
        prebuilt = u8::from(prebuilt),
        "chrome render timing"
    );
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn level_filter_accepts_supported_levels() {
        assert_eq!(level_filter("error"), Some(LevelFilter::ERROR));
        assert_eq!(level_filter("warn"), Some(LevelFilter::WARN));
        assert_eq!(level_filter("info"), Some(LevelFilter::INFO));
        assert_eq!(level_filter("debug"), Some(LevelFilter::DEBUG));
        assert_eq!(level_filter("trace"), Some(LevelFilter::TRACE));
        assert_eq!(level_filter("Info"), Some(LevelFilter::INFO));
        assert!(level_filter("not-a-level").is_none());
    }

}