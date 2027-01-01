use crate::dto::Solution;
use std::collections::{BTreeMap, HashMap};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::sync::watch;

struct CacheEntry {
    solution: Solution,
    expires_at: Instant,
    seq: u64,
}

struct InflightEntry {
    generation: u64,
    rx: watch::Receiver<Option<Arc<Solution>>>,
}

struct CacheState {
    entries: HashMap<String, CacheEntry>,
    order: BTreeMap<u64, String>,
    inflight: HashMap<String, InflightEntry>,
    next_seq: u64,
    next_gen: u64,
}

impl CacheState {
    fn new() -> Self {
        Self {
            entries: HashMap::new(),
            order: BTreeMap::new(),
            inflight: HashMap::new(),
            next_seq: 0,
            next_gen: 0,
        }
    }

    fn alloc_seq(&mut self) -> u64 {
        let seq = self.next_seq;
        self.next_seq = self.next_seq.wrapping_add(1);
        seq
    }

    fn alloc_gen(&mut self) -> u64 {
        let gen = self.next_gen;
        self.next_gen = self.next_gen.wrapping_add(1);
        gen
    }

    fn prune_expired(&mut self, now: Instant) {
        let expired: Vec<(String, u64)> = self
            .entries
            .iter()
            .filter(|(_, entry)| now >= entry.expires_at)
            .map(|(key, entry)| (key.clone(), entry.seq))
            .collect();
        for (key, seq) in expired {
            self.entries.remove(&key);
            self.order.remove(&seq);
        }
    }

    fn get_at(&mut self, key: &str, now: Instant) -> Option<Solution> {
        self.prune_expired(now);
        let new_seq = self.alloc_seq();
        let entry = self.entries.get_mut(key)?;
        let old_seq = entry.seq;
        entry.seq = new_seq;
        self.order.remove(&old_seq);
        self.order.insert(new_seq, key.to_owned());
        Some(entry.solution.clone())
    }

    fn insert_at(
        &mut self,
        key: &str,
        solution: Solution,
        now: Instant,
        ttl: Duration,
        max_entries: usize,
        max_body_bytes: usize,
    ) -> bool {
        if max_entries == 0 || ttl.is_zero() || solution.response.len() > max_body_bytes {
            return false;
        }
        self.prune_expired(now);
        if let Some(old_entry) = self.entries.remove(key) {
            self.order.remove(&old_entry.seq);
        }
        while self.entries.len() >= max_entries {
            if let Some((_, oldest_key)) = self.order.pop_first() {
                self.entries.remove(&oldest_key);
            } else {
                break;
            }
        }
        let seq = self.alloc_seq();
        let expires_at = now + ttl;
        self.order.insert(seq, key.to_owned());
        self.entries.insert(
            key.to_owned(),
            CacheEntry {
                solution,
                expires_at,
                seq,
            },
        );
        true
    }
}

struct Inner {
    ttl: Duration,
    max_entries: usize,
    max_body_bytes: usize,
    state: Mutex<CacheState>,
}

impl Inner {
    fn is_enabled(&self) -> bool {
        self.max_entries > 0 && !self.ttl.is_zero() && self.max_body_bytes > 0
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, CacheState> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }
}

/// Bounded TTL + LRU cache with singleflight in-flight deduplication for
/// anonymous GET responses.
#[derive(Clone)]
pub struct ResponseCache {
    inner: Arc<Inner>,
}

/// Result of calling [`ResponseCache::acquire_or_wait`].
pub enum AcquireResult {
    /// Served directly from the response cache.
    Hit(Solution),
    /// Shared from an in-flight leader fetch that completed while waiting.
    Shared(Solution),
    /// Caller owns the upstream fetch and must call [`LeaderGuard::complete`]
    /// on success (dropping the guard releases waiters on error/cancellation).
    Leader(LeaderGuard),
}

/// RAII singleflight leader guard. Dropping without calling `complete` wakes
/// waiting callers so they can re-check the cache or elect a new leader.
pub struct LeaderGuard {
    inner: Option<Arc<Inner>>,
    key: String,
    generation: u64,
    tx: Option<watch::Sender<Option<Arc<Solution>>>>,
}

impl LeaderGuard {
    fn disabled() -> Self {
        Self {
            inner: None,
            key: String::new(),
            generation: 0,
            tx: None,
        }
    }

    /// Inserts `solution` into the cache (if within limits and enabled) and
    /// delivers it to all concurrent waiters. Returns `true` if cached.
    pub fn complete(mut self, solution: Solution) -> bool {
        let Some(inner) = self.inner.take() else {
            return false;
        };
        let tx = self.tx.take();
        let cached = {
            let mut state = inner.lock();
            let inserted = state.insert_at(
                &self.key,
                solution.clone(),
                Instant::now(),
                inner.ttl,
                inner.max_entries,
                inner.max_body_bytes,
            );
            remove_inflight_if_gen(&mut state, &self.key, self.generation);
            inserted
        };
        if let Some(sender) = tx {
            sender.send_replace(Some(Arc::new(solution)));
        }
        cached
    }
}

impl Drop for LeaderGuard {
    fn drop(&mut self) {
        if let Some(inner) = self.inner.take() {
            let mut state = inner.lock();
            remove_inflight_if_gen(&mut state, &self.key, self.generation);
        }
        // Dropping `self.tx` wakes all waiting receivers with RecvError.
    }
}

fn remove_inflight_if_gen(state: &mut CacheState, key: &str, generation: u64) {
    if state
        .inflight
        .get(key)
        .is_some_and(|entry| entry.generation == generation)
    {
        state.inflight.remove(key);
    }
}

impl ResponseCache {
    /// Creates a new cache. Passing `0` for `ttl_secs` or `max_entries` (or
    /// `max_body_bytes`) disables caching.
    pub fn new(ttl_secs: u64, max_entries: usize, max_body_bytes: usize) -> Self {
        Self {
            inner: Arc::new(Inner {
                ttl: Duration::from_secs(ttl_secs),
                max_entries,
                max_body_bytes,
                state: Mutex::new(CacheState::new()),
            }),
        }
    }

    pub fn is_enabled(&self) -> bool {
        self.inner.is_enabled()
    }

    pub fn get(&self, key: &str) -> Option<Solution> {
        if !self.is_enabled() {
            return None;
        }
        self.inner.lock().get_at(key, Instant::now())
    }

    pub fn insert(&self, key: &str, solution: Solution) -> bool {
        if !self.is_enabled() {
            return false;
        }
        self.inner.lock().insert_at(
            key,
            solution,
            Instant::now(),
            self.inner.ttl,
            self.inner.max_entries,
            self.inner.max_body_bytes,
        )
    }

    /// Looks up `key`, coalescing concurrent misses behind a single leader.
    pub async fn acquire_or_wait(&self, key: &str) -> AcquireResult {
        if !self.is_enabled() {
            return AcquireResult::Leader(LeaderGuard::disabled());
        }

        loop {
            let mut rx = {
                let mut state = self.inner.lock();
                if let Some(hit) = state.get_at(key, Instant::now()) {
                    return AcquireResult::Hit(hit);
                }
                if let Some(inflight) = state.inflight.get(key) {
                    inflight.rx.clone()
                } else {
                    let generation = state.alloc_gen();
                    let (tx, rx) = watch::channel(None);
                    state.inflight.insert(key.to_owned(), InflightEntry { generation, rx });
                    return AcquireResult::Leader(LeaderGuard {
                        inner: Some(Arc::clone(&self.inner)),
                        key: key.to_owned(),
                        generation,
                        tx: Some(tx),
                    });
                }
            };

            let _ = rx.changed().await;
            let shared = rx.borrow_and_update().clone();
            if let Some(shared) = shared {
                return AcquireResult::Shared((*shared).clone());
            }
            // Leader dropped without completing; re-loop to check cache or become leader.
        }
    }

    pub fn len(&self) -> usize {
        if !self.is_enabled() {
            return 0;
        }
        let mut state = self.inner.lock();
        state.prune_expired(Instant::now());
        state.entries.len()
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    pub fn clear(&self) {
        let mut state = self.inner.lock();
        state.entries.clear();
        state.order.clear();
    }
}

/// Builds a deterministic, collision-free cache key for an anonymous GET.
pub fn cache_key(
    url: &str,
    user_agent: Option<&str>,
    headers: Option<&HashMap<String, String>>,
) -> String {
    let mut key = String::new();
    push_part(&mut key, url);
    match user_agent {
        Some(ua) => {
            key.push('1');
            push_part(&mut key, ua);
        }
        None => key.push('0'),
    }
    if let Some(hdrs) = headers {
        let mut pairs: Vec<(String, &str)> = hdrs
            .iter()
            .map(|(k, v)| (k.to_ascii_lowercase(), v.as_str()))
            .collect();
        pairs.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(b.1)));
        push_part(&mut key, &pairs.len().to_string());
        for (k, v) in pairs {
            push_part(&mut key, &k);
            push_part(&mut key, v);
        }
    } else {
        key.push('0');
    }
    key
}

fn push_part(out: &mut String, part: &str) {
    use std::fmt::Write;
    let _ = write!(out, "{}:{}\0", part.len(), part);
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering};

    fn sample_solution(url: &str, body: &str) -> Solution {
        Solution {
            url: url.to_owned(),
            status: 200,
            headers: HashMap::new(),
            response: body.to_owned(),
            cookies: Vec::new(),
            turnstile_token: None,
            user_agent: "test-agent".to_owned(),
            screenshot: None,
        }
    }

    #[test]
    fn disabled_when_ttl_or_entries_zero() {
        let c1 = ResponseCache::new(0, 10, 1024);
        assert!(!c1.is_enabled());
        assert!(!c1.insert("k", sample_solution("https://example.com/", "ok")));
        assert!(c1.get("k").is_none());

        let c2 = ResponseCache::new(60, 0, 1024);
        assert!(!c2.is_enabled());
        assert!(!c2.insert("k", sample_solution("https://example.com/", "ok")));
        assert!(c2.get("k").is_none());
    }

    #[test]
    fn ttl_expiry_prunes_entry() {
        let cache = ResponseCache::new(10, 4, 1024);
        let t0 = Instant::now();
        {
            let mut state = cache.inner.lock();
            assert!(state.insert_at(
                "k",
                sample_solution("https://example.com/", "fresh"),
                t0,
                Duration::from_secs(10),
                4,
                1024,
            ));
            assert_eq!(
                state.get_at("k", t0 + Duration::from_secs(9)).unwrap().response,
                "fresh"
            );
            assert!(state.get_at("k", t0 + Duration::from_secs(10)).is_none());
            assert!(state.entries.is_empty());
            assert!(state.order.is_empty());
        }
    }

    #[test]
    fn capacity_evicts_least_recently_used() {
        let cache = ResponseCache::new(60, 2, 1024);
        let t0 = Instant::now();
        let mut state = cache.inner.lock();
        assert!(state.insert_at("a", sample_solution("https://example.com/a", "a"), t0, Duration::from_secs(60), 2, 1024));
        assert!(state.insert_at("b", sample_solution("https://example.com/b", "b"), t0, Duration::from_secs(60), 2, 1024));
        // Touch "a" so "b" becomes LRU.
        assert!(state.get_at("a", t0).is_some());
        assert!(state.insert_at("c", sample_solution("https://example.com/c", "c"), t0, Duration::from_secs(60), 2, 1024));
        assert!(state.get_at("a", t0).is_some());
        assert!(state.get_at("b", t0).is_none());
        assert!(state.get_at("c", t0).is_some());
    }

    #[test]
    fn rejects_body_over_limit_without_evicting_existing() {
        let cache = ResponseCache::new(60, 1, 8);
        assert!(cache.insert("small", sample_solution("https://example.com/s", "12345678")));
        assert!(!cache.insert("large", sample_solution("https://example.com/l", "123456789")));
        assert_eq!(cache.len(), 1);
        assert_eq!(cache.get("small").unwrap().response, "12345678");
        assert!(cache.get("large").is_none());
    }

    #[test]
    fn cache_key_avoids_collisions_and_normalizes_header_case() {
        let mut h1 = HashMap::new();
        h1.insert("Accept".to_owned(), "text/html".to_owned());
        h1.insert("X-Foo".to_owned(), "bar".to_owned());

        let mut h2 = HashMap::new();
        h2.insert("x-foo".to_owned(), "bar".to_owned());
        h2.insert("accept".to_owned(), "text/html".to_owned());

        assert_eq!(
            cache_key("https://example.com/", Some("ua"), Some(&h1)),
            cache_key("https://example.com/", Some("ua"), Some(&h2))
        );
        assert_ne!(
            cache_key("https://example.com/", Some(""), None),
            cache_key("https://example.com/", None, None)
        );
    }

    #[tokio::test]
    async fn singleflight_coalesces_concurrent_misses() {
        let cache = ResponseCache::new(60, 16, 1024);
        let fetches = Arc::new(AtomicUsize::new(0));
        let mut tasks = Vec::new();
        let started = Arc::new(tokio::sync::Notify::new());

        for i in 0..5 {
            let cache = cache.clone();
            let fetches = Arc::clone(&fetches);
            let started = Arc::clone(&started);
            tasks.push(tokio::spawn(async move {
                match cache.acquire_or_wait("same-key").await {
                    AcquireResult::Leader(guard) => {
                        started.notify_waiters();
                        fetches.fetch_add(1, Ordering::SeqCst);
                        tokio::time::sleep(Duration::from_millis(40)).await;
                        assert!(guard.complete(sample_solution("https://example.com/", "coalesced")));
                        ("leader", i, "coalesced".to_owned())
                    }
                    AcquireResult::Shared(sol) => ("shared", i, sol.response),
                    AcquireResult::Hit(sol) => ("hit", i, sol.response),
                }
            }));
        }

        let mut leaders = 0;
        let mut shared_or_hit = 0;
        for task in tasks {
            let (kind, _, body) = task.await.unwrap();
            assert_eq!(body, "coalesced");
            if kind == "leader" {
                leaders += 1;
            } else {
                shared_or_hit += 1;
            }
        }
        assert_eq!(leaders, 1);
        assert_eq!(shared_or_hit, 4);
        assert_eq!(fetches.load(Ordering::SeqCst), 1);
    }

    #[tokio::test]
    async fn dropped_leader_releases_waiter_to_take_over() {
        let cache = ResponseCache::new(60, 16, 1024);
        let leader = match cache.acquire_or_wait("k").await {
            AcquireResult::Leader(g) => g,
            _ => panic!("expected leader"),
        };

        let cache2 = cache.clone();
        let waiter = tokio::spawn(async move {
            match cache2.acquire_or_wait("k").await {
                AcquireResult::Leader(g) => {
                    assert!(g.complete(sample_solution("https://example.com/", "recovered")));
                }
                _ => panic!("expected waiter to become leader after abort"),
            }
        });

        tokio::time::sleep(Duration::from_millis(20)).await;
        drop(leader);
        waiter.await.unwrap();
        assert_eq!(cache.get("k").unwrap().response, "recovered");
    }
}
