use crate::{
    chrome::{proxy_configs_match, Browser, BrowserLaunchConfig, RenderOptions, SessionContext},
    dto::{ProxyConfig, Solution},
};
use anyhow::{anyhow, ensure, Context, Result};
use std::{
    collections::{HashMap, VecDeque},
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc,
    },
    time::Duration,
};
use thiserror::Error;
use tokio::{
    sync::{Mutex, OwnedSemaphorePermit, RwLock, Semaphore},
    time::{timeout, Instant},
};

const MAX_SESSION_ID_LEN: usize = 128;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct RecyclePolicy {
    pub max_uses: u64,
    pub max_age_secs: u64,
    pub idle_timeout_secs: u64,
}

impl RecyclePolicy {
    pub fn should_recycle(
        self,
        uses: u64,
        created_at: Instant,
        last_used_at: Instant,
        now: Instant,
    ) -> bool {
        if self.max_uses > 0 && uses >= self.max_uses {
            return true;
        }
        if self.max_age_secs > 0
            && now.saturating_duration_since(created_at) >= Duration::from_secs(self.max_age_secs)
        {
            return true;
        }
        if self.idle_timeout_secs > 0
            && now.saturating_duration_since(last_used_at)
                >= Duration::from_secs(self.idle_timeout_secs)
        {
            return true;
        }
        false
    }
}

#[derive(Debug, Clone)]
pub struct WarmPoolConfig {
    pub pool_size: usize,
    pub max_concurrent_solves: usize,
    pub prewarm: bool,
    pub recycle: RecyclePolicy,
    pub launch: BrowserLaunchConfig,
}

struct PooledBrowser {
    browser: Browser,
    uses: u64,
    created_at: Instant,
    last_used_at: Instant,
}

struct CounterGuard(Arc<AtomicUsize>);

impl CounterGuard {
    fn new(counter: Arc<AtomicUsize>) -> Self {
        counter.fetch_add(1, Ordering::Relaxed);
        Self(counter)
    }

    fn from_pre_incremented(counter: Arc<AtomicUsize>) -> Self {
        Self(counter)
    }
}

impl Drop for CounterGuard {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::Relaxed);
    }
}

#[derive(Clone)]
pub struct WarmPool {
    config: WarmPoolConfig,
    permits: Arc<Semaphore>,
    idle: Arc<Mutex<VecDeque<PooledBrowser>>>,
    idle_count: Arc<AtomicUsize>,
    preparing_count: Arc<AtomicUsize>,
    in_flight_count: Arc<AtomicUsize>,
    user_agent: Arc<str>,
}

impl WarmPool {
    pub async fn start(config: WarmPoolConfig) -> Result<Self> {
        ensure!(config.pool_size >= 1, "WARM_POOL_SIZE must be >= 1");
        ensure!(
            config.max_concurrent_solves >= 1,
            "MAX_CONCURRENT_SOLVES must be >= 1"
        );
        let mut first = timeout(Duration::from_secs(20), Browser::launch(&config.launch)).await??;
        if config.prewarm {
            timeout(Duration::from_secs(5), first.prepare()).await??;
        }
        let user_agent: Arc<str> = Arc::from(first.ua.as_str());
        let now = Instant::now();
        let mut queue = VecDeque::with_capacity(config.pool_size);
        queue.push_back(PooledBrowser {
            browser: first,
            uses: 0,
            created_at: now,
            last_used_at: now,
        });
        if config.prewarm && config.pool_size > 1 {
            for _ in 1..config.pool_size {
                match timeout(Duration::from_secs(20), Browser::launch(&config.launch)).await {
                    Ok(Ok(mut b)) => match timeout(Duration::from_secs(5), b.prepare()).await {
                        Ok(Ok(())) => {
                            let ts = Instant::now();
                            queue.push_back(PooledBrowser {
                                browser: b,
                                uses: 0,
                                created_at: ts,
                                last_used_at: ts,
                            });
                        }
                        _ => tracing::warn!("Skipping extra warm browser after tab preparation failed"),
                    },
                    _ => {
                        tracing::warn!("Skipping extra warm browser after launch failed");
                        break;
                    }
                }
            }
        }
        let initial_idle = queue.len();
        Ok(Self {
            permits: Arc::new(Semaphore::new(config.max_concurrent_solves)),
            idle: Arc::new(Mutex::new(queue)),
            idle_count: Arc::new(AtomicUsize::new(initial_idle)),
            preparing_count: Arc::new(AtomicUsize::new(0)),
            in_flight_count: Arc::new(AtomicUsize::new(0)),
            user_agent,
            config,
        })
    }

    pub fn pool_size(&self) -> usize {
        self.config.pool_size
    }

    pub fn max_concurrent_solves(&self) -> usize {
        self.config.max_concurrent_solves
    }

    pub fn idle_count(&self) -> usize {
        self.idle_count.load(Ordering::Relaxed)
    }

    pub fn in_flight_count(&self) -> usize {
        self.in_flight_count.load(Ordering::Relaxed)
    }

    pub fn preparing_count(&self) -> usize {
        self.preparing_count.load(Ordering::Relaxed)
    }

    pub fn ready_count(&self) -> usize {
        self.idle_count()
    }

    pub fn default_user_agent(&self) -> &str {
        &self.user_agent
    }

    pub async fn render(&self, opts: &RenderOptions) -> Result<Solution> {
        let permit = self
            .permits
            .clone()
            .acquire_owned()
            .await
            .context("warm pool closed")?;
        let _in_flight = CounterGuard::new(self.in_flight_count.clone());

        let matches_default = proxy_configs_match(
            self.config.launch.default_proxy.as_ref(),
            opts.proxy.as_ref(),
        )?;
        if !matches_default {
            // Never place a caller-specific proxy browser back in the shared pool.
            let dedicated_cfg = self.config.launch.with_proxy(opts.proxy.clone());
            let mut browser = Browser::launch(&dedicated_cfg).await?;
            return browser.render(opts).await;
        }

        let mut entry = self.take_or_launch().await?;
        // If this future is cancelled or render fails, `entry` is dropped
        // (killing Chrome via kill_on_drop) so no unfinished tab returns to idle.
        let page = entry.browser.render(opts).await?;
        entry.uses += 1;
        entry.last_used_at = Instant::now();
        self.return_browser(entry, permit).await;
        Ok(page)
    }

    async fn take_or_launch(&self) -> Result<PooledBrowser> {
        let now = Instant::now();
        let candidate = {
            let mut idle = self.idle.lock().await;
            let mut found = None;
            while let Some(mut entry) = idle.pop_back() {
                if entry.browser.alive()
                    && !self.config.recycle.should_recycle(
                        entry.uses,
                        entry.created_at,
                        entry.last_used_at,
                        now,
                    )
                {
                    found = Some(entry);
                    break;
                }
            }
            self.idle_count.store(idle.len(), Ordering::Relaxed);
            found
        };
        if let Some(entry) = candidate {
            return Ok(entry);
        }
        let browser = Browser::launch(&self.config.launch).await?;
        let ts = Instant::now();
        Ok(PooledBrowser {
            browser,
            uses: 0,
            created_at: ts,
            last_used_at: ts,
        })
    }

    async fn return_browser(&self, mut entry: PooledBrowser, permit: OwnedSemaphorePermit) {
        let now = Instant::now();
        if !entry.browser.alive()
            || self
                .config
                .recycle
                .should_recycle(entry.uses, entry.created_at, entry.last_used_at, now)
        {
            return;
        }
        if self.config.prewarm {
            let reserve = {
                let idle = self.idle.lock().await;
                if idle.len() + self.preparing_count.load(Ordering::Relaxed) < self.config.pool_size
                {
                    self.preparing_count.fetch_add(1, Ordering::Relaxed);
                    true
                } else {
                    false
                }
            };
            if !reserve {
                return;
            }
            let idle = self.idle.clone();
            let idle_count = self.idle_count.clone();
            let preparing_count = self.preparing_count.clone();
            let pool_size = self.config.pool_size;
            let recycle = self.config.recycle;
            // Hold the semaphore permit until prewarm finishes so a burst does
            // not spawn an extra Chrome process while this tab is preparing.
            tokio::spawn(async move {
                let _permit = permit;
                let _preparing = CounterGuard::from_pre_incremented(preparing_count);
                match timeout(Duration::from_secs(5), entry.browser.prepare()).await {
                    Ok(Ok(())) => {
                        let ts = Instant::now();
                        if entry.browser.alive()
                            && !recycle.should_recycle(
                                entry.uses,
                                entry.created_at,
                                entry.last_used_at,
                                ts,
                            )
                        {
                            let mut guard = idle.lock().await;
                            if guard.len() < pool_size {
                                guard.push_back(entry);
                                idle_count.store(guard.len(), Ordering::Relaxed);
                            }
                        }
                    }
                    _ => tracing::warn!("Discarding browser after tab preparation failed"),
                }
            });
        } else {
            let mut idle = self.idle.lock().await;
            if idle.len() < self.config.pool_size {
                idle.push_back(entry);
                self.idle_count.store(idle.len(), Ordering::Relaxed);
            }
        }
    }

    pub async fn health_check(&self) -> bool {
        if self.in_flight_count.load(Ordering::Relaxed) > 0
            || self.preparing_count.load(Ordering::Relaxed) > 0
        {
            return true;
        }
        match self.idle.try_lock() {
            Ok(mut idle) => {
                idle.retain_mut(|entry| entry.browser.alive());
                self.idle_count.store(idle.len(), Ordering::Relaxed);
                if !idle.is_empty() {
                    return true;
                }
            }
            Err(_) => return true,
        }
        if let Ok(Ok(browser)) = timeout(Duration::from_secs(3), Browser::launch(&self.config.launch)).await {
            let now = Instant::now();
            let mut idle = self.idle.lock().await;
            if idle.len() < self.config.pool_size {
                idle.push_back(PooledBrowser {
                    browser,
                    uses: 0,
                    created_at: now,
                    last_used_at: now,
                });
                self.idle_count.store(idle.len(), Ordering::Relaxed);
            }
            true
        } else {
            false
        }
    }

    pub async fn shutdown(&self) {
        let mut idle = self.idle.lock().await;
        idle.clear();
        self.idle_count.store(0, Ordering::Relaxed);
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SessionPolicy {
    pub max_sessions: usize,
    pub idle_ttl_secs: u64,
}

impl SessionPolicy {
    pub fn can_create(self, active_count: usize) -> bool {
        self.max_sessions == 0 || active_count < self.max_sessions
    }

    pub fn effective_ttl(self, ttl_minutes_override: Option<u64>) -> Option<Duration> {
        match ttl_minutes_override {
            Some(0) => None,
            Some(mins) => Some(Duration::from_secs(mins.saturating_mul(60))),
            None if self.idle_ttl_secs > 0 => Some(Duration::from_secs(self.idle_ttl_secs)),
            None => None,
        }
    }

    pub fn is_expired(
        self,
        last_used_at: Instant,
        ttl_minutes_override: Option<u64>,
        now: Instant,
    ) -> bool {
        self.effective_ttl(ttl_minutes_override)
            .is_some_and(|ttl| now.saturating_duration_since(last_used_at) >= ttl)
    }
}

pub fn validate_session_name(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= MAX_SESSION_ID_LEN
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b':'))
}

#[derive(Debug, Error)]
pub enum SessionError {
    #[error("invalid session id")]
    InvalidName,
    #[error("session already exists")]
    AlreadyExists,
    #[error("session not found")]
    NotFound,
    #[error("maximum session limit reached")]
    CapacityReached,
    #[error("requested proxy does not match session proxy")]
    ProxyMismatch,
    #[error("session browser operation failed: {0}")]
    Browser(#[from] anyhow::Error),
}

struct SessionEntry {
    browser: Browser,
    ctx: SessionContext,
    last_used_at: Instant,
    ttl_minutes_override: Option<u64>,
}

type SessionSlot = Arc<Mutex<Option<SessionEntry>>>;
type SessionMap = Arc<RwLock<HashMap<String, SessionSlot>>>;

struct SlotRemoveGuard {
    sessions: SessionMap,
    active_count: Arc<AtomicUsize>,
    id: String,
    slot: SessionSlot,
    armed: bool,
}

impl SlotRemoveGuard {
    fn disarm(&mut self) {
        self.armed = false;
    }
}

impl Drop for SlotRemoveGuard {
    fn drop(&mut self) {
        if !self.armed {
            return;
        }
        if let Ok(mut map) = self.sessions.try_write() {
            if map.get(&self.id).is_some_and(|cur| Arc::ptr_eq(cur, &self.slot)) {
                map.remove(&self.id);
                self.active_count.fetch_sub(1, Ordering::Relaxed);
            }
            return;
        }
        if let Ok(handle) = tokio::runtime::Handle::try_current() {
            let sessions = self.sessions.clone();
            let active_count = self.active_count.clone();
            let id = self.id.clone();
            let slot = self.slot.clone();
            handle.spawn(async move {
                let mut map = sessions.write().await;
                if map.get(&id).is_some_and(|cur| Arc::ptr_eq(cur, &slot)) {
                    map.remove(&id);
                    active_count.fetch_sub(1, Ordering::Relaxed);
                }
            });
        }
    }
}

#[derive(Clone)]
pub struct SessionManager {
    policy: SessionPolicy,
    base_launch: BrowserLaunchConfig,
    sessions: SessionMap,
    active_count: Arc<AtomicUsize>,
}

impl SessionManager {
    pub fn new(policy: SessionPolicy, base_launch: BrowserLaunchConfig) -> Self {
        Self {
            policy,
            base_launch,
            sessions: Arc::new(RwLock::new(HashMap::new())),
            active_count: Arc::new(AtomicUsize::new(0)),
        }
    }

    pub fn active_count(&self) -> usize {
        self.active_count.load(Ordering::Relaxed)
    }

    pub fn max_sessions(&self) -> usize {
        self.policy.max_sessions
    }

    pub async fn create(
        &self,
        id: &str,
        proxy: Option<ProxyConfig>,
        user_agent: Option<&str>,
        ttl_minutes: Option<u64>,
    ) -> Result<(), SessionError> {
        if !validate_session_name(id) {
            return Err(SessionError::InvalidName);
        }
        self.reap_idle().await;

        let (slot, mut guard) = {
            let mut map = self.sessions.write().await;
            if map.contains_key(id) {
                return Err(SessionError::AlreadyExists);
            }
            if !self.policy.can_create(map.len()) {
                return Err(SessionError::CapacityReached);
            }
            let slot = Arc::new(Mutex::new(None));
            let guard = slot
                .clone()
                .try_lock_owned()
                .map_err(|_| SessionError::Browser(anyhow!("failed to reserve session slot")))?;
            map.insert(id.to_owned(), slot.clone());
            self.active_count.fetch_add(1, Ordering::Relaxed);
            (slot, guard)
        };

        let mut remove_guard = SlotRemoveGuard {
            sessions: self.sessions.clone(),
            active_count: self.active_count.clone(),
            id: id.to_owned(),
            slot: slot.clone(),
            armed: true,
        };

        let launch_cfg = match proxy {
            Some(p) => self.base_launch.with_proxy(Some(p)),
            None => self.base_launch.clone(),
        };
        let init_res: Result<SessionEntry> = async {
            let mut browser = Browser::launch(&launch_cfg).await?;
            let ctx = browser.create_session_context(id, user_agent).await?;
            Ok(SessionEntry {
                browser,
                ctx,
                last_used_at: Instant::now(),
                ttl_minutes_override: ttl_minutes,
            })
        }
        .await;

        match init_res {
            Ok(entry) => {
                *guard = Some(entry);
                remove_guard.disarm();
                Ok(())
            }
            Err(err) => {
                remove_guard.disarm();
                self.remove_if_matching(id, &slot).await;
                Err(SessionError::Browser(err))
            }
        }
    }

    pub async fn list(&self) -> Vec<String> {
        let map = self.sessions.read().await;
        let mut ids: Vec<String> = map.keys().cloned().collect();
        ids.sort();
        ids
    }

    pub async fn destroy(&self, id: &str) -> Result<(), SessionError> {
        let slot = {
            let mut map = self.sessions.write().await;
            let removed = map.remove(id);
            if removed.is_some() {
                self.active_count.fetch_sub(1, Ordering::Relaxed);
            }
            removed.ok_or(SessionError::NotFound)?
        };
        let taken = slot.lock().await.take();
        if let Some(mut entry) = taken {
            let _ = timeout(
                Duration::from_secs(2),
                entry.browser.destroy_session_context(entry.ctx),
            )
            .await;
        }
        Ok(())
    }

    pub async fn render(&self, id: &str, opts: &RenderOptions) -> Result<Solution, SessionError> {
        if !validate_session_name(id) {
            return Err(SessionError::InvalidName);
        }
        let slot = self
            .sessions
            .read()
            .await
            .get(id)
            .cloned()
            .ok_or(SessionError::NotFound)?;

        let mut guard = slot.clone().lock_owned().await;
        let now = Instant::now();
        let (expired, dead, proxy_ok) = match guard.as_mut() {
            Some(entry) => (
                self.policy
                    .is_expired(entry.last_used_at, entry.ttl_minutes_override, now),
                !entry.browser.alive(),
                entry.browser.matches_proxy(opts.proxy.as_ref())?,
            ),
            None => return Err(SessionError::NotFound),
        };
        if expired || dead {
            let taken = guard.take();
            drop(guard);
            self.remove_if_matching(id, &slot).await;
            if let Some(mut entry) = taken {
                let _ = timeout(
                    Duration::from_secs(2),
                    entry.browser.destroy_session_context(entry.ctx),
                )
                .await;
            }
            return if expired {
                Err(SessionError::NotFound)
            } else {
                Err(SessionError::Browser(anyhow!("session browser exited")))
            };
        }
        if !proxy_ok {
            return Err(SessionError::ProxyMismatch);
        }

        // Remove entry for the duration of the CDP call so task cancellation
        // drops the browser and cleans up the session key immediately.
        let mut entry = guard.take().ok_or(SessionError::NotFound)?;
        let mut remove_guard = SlotRemoveGuard {
            sessions: self.sessions.clone(),
            active_count: self.active_count.clone(),
            id: id.to_owned(),
            slot: slot.clone(),
            armed: true,
        };
        entry.last_used_at = Instant::now();
        let result = entry.browser.render_in_session(&mut entry.ctx, opts).await;
        entry.last_used_at = Instant::now();

        match result {
            Ok(page) => {
                *guard = Some(entry);
                remove_guard.disarm();
                Ok(page)
            }
            Err(err) => {
                if entry.browser.alive() {
                    *guard = Some(entry);
                    remove_guard.disarm();
                } else {
                    remove_guard.disarm();
                    drop(guard);
                    self.remove_if_matching(id, &slot).await;
                }
                Err(SessionError::Browser(err))
            }
        }
    }

    pub async fn reap_idle(&self) -> usize {
        let now = Instant::now();
        let candidates: Vec<(String, SessionSlot)> = self
            .sessions
            .read()
            .await
            .iter()
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect();
        let mut reaped = 0;
        for (id, slot) in candidates {
            let Ok(mut guard) = slot.try_lock() else {
                continue;
            };
            let should_reap = match guard.as_mut() {
                Some(entry) => {
                    self.policy
                        .is_expired(entry.last_used_at, entry.ttl_minutes_override, now)
                        || !entry.browser.alive()
                }
                None => false,
            };
            if !should_reap {
                continue;
            }
            let removed = {
                let mut map = self.sessions.write().await;
                if map.get(&id).is_some_and(|cur| Arc::ptr_eq(cur, &slot)) {
                    map.remove(&id);
                    self.active_count.fetch_sub(1, Ordering::Relaxed);
                    true
                } else {
                    false
                }
            };
            if removed {
                let taken = guard.take();
                drop(guard);
                reaped += 1;
                if let Some(mut entry) = taken {
                    let _ = timeout(
                        Duration::from_secs(2),
                        entry.browser.destroy_session_context(entry.ctx),
                    )
                    .await;
                }
            }
        }
        reaped
    }

    pub async fn shutdown(&self) {
        let slots: Vec<SessionSlot> = {
            let mut map = self.sessions.write().await;
            let vals = map.drain().map(|(_, v)| v).collect();
            self.active_count.store(0, Ordering::Relaxed);
            vals
        };
        for slot in slots {
            let taken = slot.lock().await.take();
            if let Some(mut entry) = taken {
                let _ = timeout(
                    Duration::from_secs(2),
                    entry.browser.destroy_session_context(entry.ctx),
                )
                .await;
            }
        }
    }

    async fn remove_if_matching(&self, id: &str, slot: &SessionSlot) {
        let mut map = self.sessions.write().await;
        if map.get(id).is_some_and(|cur| Arc::ptr_eq(cur, slot)) {
            map.remove(id);
            self.active_count.fetch_sub(1, Ordering::Relaxed);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn recycle_policy_zero_disables_all_thresholds() {
        let policy = RecyclePolicy::default();
        let created = Instant::now();
        let now = created + Duration::from_secs(86_400);
        assert!(!policy.should_recycle(1_000_000, created, created, now));
    }

    #[test]
    fn recycle_policy_triggers_on_uses_age_or_idle() {
        let start = Instant::now();
        let uses_policy = RecyclePolicy {
            max_uses: 3,
            max_age_secs: 0,
            idle_timeout_secs: 0,
        };
        assert!(!uses_policy.should_recycle(2, start, start, start));
        assert!(uses_policy.should_recycle(3, start, start, start));

        let age_policy = RecyclePolicy {
            max_uses: 0,
            max_age_secs: 60,
            idle_timeout_secs: 0,
        };
        assert!(!age_policy.should_recycle(0, start, start + Duration::from_secs(59), start + Duration::from_secs(59)));
        assert!(age_policy.should_recycle(0, start, start + Duration::from_secs(60), start + Duration::from_secs(60)));

        let idle_policy = RecyclePolicy {
            max_uses: 0,
            max_age_secs: 0,
            idle_timeout_secs: 30,
        };
        assert!(!idle_policy.should_recycle(0, start, start, start + Duration::from_secs(29)));
        assert!(idle_policy.should_recycle(0, start, start, start + Duration::from_secs(30)));
    }

    #[test]
    fn session_policy_enforces_capacity_and_zero_disables() {
        let unlimited = SessionPolicy {
            max_sessions: 0,
            idle_ttl_secs: 1800,
        };
        assert!(unlimited.can_create(0));
        assert!(unlimited.can_create(10_000));

        let bounded = SessionPolicy {
            max_sessions: 2,
            idle_ttl_secs: 1800,
        };
        assert!(bounded.can_create(0));
        assert!(bounded.can_create(1));
        assert!(!bounded.can_create(2));
        assert!(!bounded.can_create(5));
    }

    #[test]
    fn session_policy_idle_ttl_and_per_session_override() {
        let base = Instant::now();
        let policy = SessionPolicy {
            max_sessions: 8,
            idle_ttl_secs: 1800,
        };
        assert!(!policy.is_expired(base, None, base + Duration::from_secs(1799)));
        assert!(policy.is_expired(base, None, base + Duration::from_secs(1800)));
        assert!(!policy.is_expired(base, Some(2), base + Duration::from_secs(119)));
        assert!(policy.is_expired(base, Some(2), base + Duration::from_secs(120)));
        assert!(!policy.is_expired(base, Some(0), base + Duration::from_secs(86_400)));

        let disabled = SessionPolicy {
            max_sessions: 8,
            idle_ttl_secs: 0,
        };
        assert!(!disabled.is_expired(base, None, base + Duration::from_secs(86_400)));
        assert!(disabled.is_expired(base, Some(1), base + Duration::from_secs(60)));
        assert_eq!(
            disabled.effective_ttl(Some(u64::MAX)),
            Some(Duration::from_secs(u64::MAX))
        );
    }

    #[test]
    fn validate_session_name_rejects_unsafe_ids() {
        assert!(validate_session_name("session-1_alpha.v2:ok"));
        assert!(!validate_session_name(""));
        assert!(!validate_session_name("bad id"));
        assert!(!validate_session_name("a/b"));
        assert!(!validate_session_name("a\nb"));
        assert!(!validate_session_name(&"a".repeat(MAX_SESSION_ID_LEN + 1)));
    }
}
