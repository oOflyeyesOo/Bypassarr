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
    /// Sum of the UTF-8 byte lengths of every retained `Solution.response`.
    total_bytes: usize,
    next_seq: u64,
    next_gen: u64,
}

impl CacheState {
    fn new() -> Self {
        Self {
            entries: HashMap::new(),
            order: BTreeMap::new(),
            inflight: HashMap::new(),
            total_bytes: 0,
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
            if let Some(entry) = self.entries.remove(&key) {
                self.order.remove(&seq);
                self.total_bytes = self
                    .total_bytes
                    .saturating_sub(entry.solution.response.len());
            }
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
        max_total_bytes: usize,
    ) -> bool {
        let body_len = solution.response.len();
        // Hard admission gates. A candidate that is disabled, oversized for
        // the per-response cap, or larger than the entire aggregate cap is
        // rejected before any pruning, replacement or eviction, so existing
        // entries and their byte accounting stay untouched.
        if max_entries == 0
            || max_total_bytes == 0
            || ttl.is_zero()
            || body_len > max_body_bytes
            || body_len > max_total_bytes
        {
            return false;
        }
        self.prune_expired(now);
        // Replacing an existing key releases its old bytes first so the
        // admission checks describe the post-replacement state.
        if let Some(old_entry) = self.entries.remove(key) {
            self.order.remove(&old_entry.seq);
            self.total_bytes = self
                .total_bytes
                .saturating_sub(old_entry.solution.response.len());
        }
        // Evict least-recently-used entries until both the entry-count and
        // aggregate-byte bounds can admit the candidate.
        while self.entries.len() >= max_entries
            || self
                .total_bytes
                .checked_add(body_len)
                .map(|total| total > max_total_bytes)
                .unwrap_or(true)
        {
            let Some((_, oldest_key)) = self.order.pop_first() else {
                break;
            };
            if let Some(old_entry) = self.entries.remove(&oldest_key) {
                self.total_bytes = self
                    .total_bytes
                    .saturating_sub(old_entry.solution.response.len());
            }
        }
        // Defensive re-check: with a positive entry cap and a candidate no
        // larger than the aggregate cap, evicting every other entry always
        // admits it. Bail without inserting if the bounds still do not fit.
        if self.entries.len() >= max_entries
            || self
                .total_bytes
                .checked_add(body_len)
                .map(|total| total > max_total_bytes)
                .unwrap_or(true)
        {
            return false;
        }
        let seq = self.alloc_seq();
        let expires_at = now + ttl;
        self.order.insert(seq, key.to_owned());
        self.total_bytes = self.total_bytes.saturating_add(body_len);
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
    max_total_bytes: usize,
    state: Mutex<CacheState>,
}

impl Inner {
    fn is_enabled(&self) -> bool {
        self.max_entries > 0
            && !self.ttl.is_zero()
            && self.max_body_bytes > 0
            && self.max_total_bytes > 0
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
                inner.max_total_bytes,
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
    /// Creates a new cache. Passing `0` for `ttl_secs`, `max_entries`,
    /// `max_body_bytes`, or `max_total_bytes` disables caching.
    ///
    /// `max_body_bytes` bounds a single retained response; `max_total_bytes`
    /// bounds the sum of UTF-8 response-body bytes across all retained
    /// entries.
    pub fn new(
        ttl_secs: u64,
        max_entries: usize,
        max_body_bytes: usize,
        max_total_bytes: usize,
    ) -> Self {
        Self {
            inner: Arc::new(Inner {
                ttl: Duration::from_secs(ttl_secs),
                max_entries,
                max_body_bytes,
                max_total_bytes,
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
            self.inner.max_total_bytes,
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
        state.total_bytes = 0;
    }

    /// Sum of UTF-8 body bytes currently retained, after pruning expired
    /// entries. Exposed for tests and operational introspection.
    #[cfg(test)]
    fn total_bytes(&self) -> usize {
        let mut state = self.inner.lock();
        state.prune_expired(Instant::now());
        state.total_bytes
    }
}

/// Builds a deterministic, collision-free cache key for an anonymous GET.
pub fn cache_key(
    url: &str,
    user_agent: Option<&str>,
    headers: Option<&HashMap<String, String>>,
) -> String {
    let mut key = String::new();
    push_part(&mut key, &normalize_cache_url(url));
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

/// Conservative cache-key URL normalization.
///
/// Only scheme casing, hostname casing and an explicit default port for
/// HTTP/HTTPS are normalized. The raw suffix beginning at the authority
/// boundary — userinfo, path bytes (including percent-encoding), query bytes
/// and parameter order, and the fragment — is copied byte-for-byte. Input that
/// is not an absolute URL is returned unchanged.
pub fn normalize_cache_url(raw: &str) -> String {
    // The `url` crate is used only as the absolute-URL validity gate.
    // Reconstruction below works on the original bytes, so parsing and
    // serialization can never rewrite percent-encoding or query/fragment
    // bytes.
    if url::Url::parse(raw).is_err() {
        return raw.to_owned();
    }

    let bytes = raw.as_bytes();

    // RFC 3986 scheme = ALPHA *( ALPHA / DIGIT / "+" / "-" / "." ) ":"
    if bytes.is_empty() || !bytes[0].is_ascii_alphabetic() {
        return raw.to_owned();
    }
    let mut scheme_colon = 0;
    while scheme_colon < bytes.len() {
        let c = bytes[scheme_colon];
        if c == b':' {
            break;
        }
        if !(c.is_ascii_alphanumeric() || matches!(c, b'+' | b'-' | b'.')) {
            return raw.to_owned();
        }
        scheme_colon += 1;
    }
    if scheme_colon >= bytes.len() || bytes[scheme_colon] != b':' {
        return raw.to_owned();
    }

    let scheme = &raw[..scheme_colon];
    let scheme_lower = scheme.to_ascii_lowercase();
    let after_colon = scheme_colon + 1;

    // Absolute URI without an authority component (e.g. `mailto:` or `urn:`):
    // normalize only the scheme casing and preserve the whole suffix.
    if !raw[after_colon..].starts_with("//") {
        let mut out = String::with_capacity(raw.len());
        out.push_str(&scheme_lower);
        out.push_str(&raw[scheme_colon..]);
        return out;
    }

    let auth_start = after_colon + 2;
    // The authority ends at the first '/', '?' or '#' (RFC 3986).
    let mut auth_end = raw.len();
    for (idx, &b) in bytes.iter().enumerate().skip(auth_start) {
        if matches!(b, b'/' | b'?' | b'#') {
            auth_end = idx;
            break;
        }
    }

    let authority = &raw[auth_start..auth_end];
    // userinfo is everything up to and including the final '@'.
    let host_start = match authority.rfind('@') {
        Some(rel) => auth_start + rel + 1,
        None => auth_start,
    };
    let userinfo = &raw[auth_start..host_start];
    let hostport = &raw[host_start..auth_end];
    if hostport.is_empty() {
        return raw.to_owned();
    }

    // Locate the host/port split. `port_colon` is the absolute index of the
    // ':' introducing the port, when present.
    let (host_end, port_colon): (usize, Option<usize>) = if hostport.starts_with('[') {
        // IP-literal: '[' ... ']'
        let Some(close_rel) = hostport.find(']') else {
            return raw.to_owned();
        };
        let bracket_end = host_start + close_rel + 1; // exclusive, includes ']'
        if bracket_end < auth_end {
            if bytes[bracket_end] != b':' {
                return raw.to_owned();
            }
            (bracket_end, Some(bracket_end))
        } else {
            (bracket_end, None)
        }
    } else if let Some(colon_rel) = hostport.rfind(':') {
        // A bare ':' introduces the port. More than one colon means an
        // unbracketed IPv6 literal, which is not a valid authority here.
        if hostport[..colon_rel].contains(':') {
            return raw.to_owned();
        }
        let colon_abs = host_start + colon_rel;
        (colon_abs, Some(colon_abs))
    } else {
        (auth_end, None)
    };

    let host = &raw[host_start..host_end];
    if host.is_empty() {
        return raw.to_owned();
    }

    let port_text = match port_colon {
        Some(colon) => &raw[colon + 1..auth_end],
        None => "",
    };
    let port_value: Option<u16> = if port_text.is_empty() {
        None
    } else {
        if !port_text.bytes().all(|b| b.is_ascii_digit()) {
            return raw.to_owned();
        }
        match port_text.parse::<u16>() {
            Ok(port) => Some(port),
            Err(_) => return raw.to_owned(),
        }
    };

    let default_port = match scheme_lower.as_str() {
        "http" => Some(80u16),
        "https" => Some(443u16),
        _ => None,
    };
    let omit_port = matches!((port_value, default_port), (Some(p), Some(d)) if p == d);

    let mut out = String::with_capacity(raw.len());
    out.push_str(&scheme_lower);
    out.push_str("://");
    out.push_str(userinfo);
    out.push_str(&host.to_ascii_lowercase());
    if let Some(colon) = port_colon {
        if !omit_port {
            out.push(':');
            out.push_str(&raw[colon + 1..auth_end]);
        }
    }
    // Raw tail: path (with percent-encoding), query and fragment.
    out.push_str(&raw[auth_end..]);
    out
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
        let c1 = ResponseCache::new(0, 10, 1024, 1 << 20);
        assert!(!c1.is_enabled());
        assert!(!c1.insert("k", sample_solution("https://example.com/", "ok")));
        assert!(c1.get("k").is_none());

        let c2 = ResponseCache::new(60, 0, 1024, 1 << 20);
        assert!(!c2.is_enabled());
        assert!(!c2.insert("k", sample_solution("https://example.com/", "ok")));
        assert!(c2.get("k").is_none());
    }

    #[tokio::test]
    async fn zero_total_bytes_disables_cache() {
        let cache = ResponseCache::new(60, 16, 1024, 0);
        assert!(!cache.is_enabled());
        assert!(!cache.insert("k", sample_solution("https://example.com/", "ok")));
        assert!(cache.get("k").is_none());
        assert_eq!(cache.len(), 0);
        // A disabled cache hands out a disabled leader guard and never stores.
        match cache.acquire_or_wait("k").await {
            AcquireResult::Leader(_) => {}
            AcquireResult::Hit(_) | AcquireResult::Shared(_) => {
                panic!("disabled cache must not serve cached responses")
            }
        }
    }

    #[test]
    fn ttl_expiry_prunes_entry() {
        let cache = ResponseCache::new(10, 4, 1024, 1 << 20);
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
                1 << 20,
            ));
            assert_eq!(
                state.get_at("k", t0 + Duration::from_secs(9)).unwrap().response,
                "fresh"
            );
            assert!(state.get_at("k", t0 + Duration::from_secs(10)).is_none());
            assert!(state.entries.is_empty());
            assert!(state.order.is_empty());
            assert_eq!(state.total_bytes, 0);
        }
    }

    #[test]
    fn capacity_evicts_least_recently_used() {
        let cache = ResponseCache::new(60, 2, 1024, 1 << 20);
        let t0 = Instant::now();
        let mut state = cache.inner.lock();
        assert!(state.insert_at("a", sample_solution("https://example.com/a", "a"), t0, Duration::from_secs(60), 2, 1024, 1 << 20));
        assert!(state.insert_at("b", sample_solution("https://example.com/b", "b"), t0, Duration::from_secs(60), 2, 1024, 1 << 20));
        // Touch "a" so "b" becomes LRU.
        assert!(state.get_at("a", t0).is_some());
        assert!(state.insert_at("c", sample_solution("https://example.com/c", "c"), t0, Duration::from_secs(60), 2, 1024, 1 << 20));
        assert!(state.get_at("a", t0).is_some());
        assert!(state.get_at("b", t0).is_none());
        assert!(state.get_at("c", t0).is_some());
    }

    #[test]
    fn rejects_body_over_limit_without_evicting_existing() {
        let cache = ResponseCache::new(60, 1, 8, 64);
        assert!(cache.insert("small", sample_solution("https://example.com/s", "12345678")));
        assert!(!cache.insert("large", sample_solution("https://example.com/l", "123456789")));
        assert_eq!(cache.len(), 1);
        assert_eq!(cache.get("small").unwrap().response, "12345678");
        assert!(cache.get("large").is_none());
        assert_eq!(cache.total_bytes(), 8);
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

    #[test]
    fn cache_key_normalizes_scheme_host_and_default_port_only() {
        let upper = "HTTP://Example.COM:80/a%2Fb?b=2&a=1#Frag";
        let lower = "http://example.com/a%2Fb?b=2&a=1#Frag";
        assert_eq!(normalize_cache_url(upper), lower);
        assert_eq!(
            cache_key(upper, None, None),
            cache_key(lower, None, None),
            "scheme/host case and explicit HTTP default port must share a key"
        );

        let upper_tls = "HTTPS://Example.COM:443/a%2Fb?b=2&a=1#Frag";
        let lower_tls = "https://example.com/a%2Fb?b=2&a=1#Frag";
        assert_eq!(normalize_cache_url(upper_tls), lower_tls);
        assert_eq!(
            cache_key(upper_tls, Some("ua"), None),
            cache_key(lower_tls, Some("ua"), None)
        );

        // Non-default ports are preserved.
        assert_eq!(
            normalize_cache_url("http://Example.COM:8080/path"),
            "http://example.com:8080/path"
        );
        assert_eq!(
            normalize_cache_url("https://example.com:8443/"),
            "https://example.com:8443/"
        );
        // A default port for the other scheme is not removed.
        assert_eq!(
            normalize_cache_url("https://example.com:443/"),
            "https://example.com/"
        );
        assert_eq!(
            normalize_cache_url("http://example.com:443/"),
            "http://example.com:443/"
        );

        // Userinfo casing and bytes are preserved exactly.
        assert_eq!(
            normalize_cache_url("http://User:Pass@Example.COM:80/x"),
            "http://User:Pass@example.com/x"
        );

        // Path percent-encoding differences remain distinct keys.
        assert_ne!(
            cache_key("http://example.com/a%2Fb", None, None),
            cache_key("http://example.com/a/b", None, None)
        );
        // Query order and raw query bytes are preserved (no sorting).
        assert_ne!(
            cache_key("http://example.com/?b=2&a=1", None, None),
            cache_key("http://example.com/?a=1&b=2", None, None)
        );
        assert_ne!(
            cache_key("http://example.com/?a=%2F", None, None),
            cache_key("http://example.com/?a=/", None, None)
        );
        // Fragment differences remain distinct keys.
        assert_ne!(
            cache_key("http://example.com/#Frag1", None, None),
            cache_key("http://example.com/#Frag2", None, None)
        );
        // Userinfo differences remain distinct keys.
        assert_ne!(
            cache_key("http://a@example.com/", None, None),
            cache_key("http://b@example.com/", None, None)
        );

        // Malformed or non-absolute input is returned byte-for-byte unchanged.
        for raw in [
            "",
            "not a url",
            "Not A URL",
            "/path?x=1",
            "relative/path",
            "?query-only",
            "#fragment-only",
            "http://",
            "://nohost",
            "http://[::1",
        ] {
            assert_eq!(normalize_cache_url(raw), raw, "expected unchanged: {raw:?}");
        }
        // Distinct malformed strings (including case-only differences) stay
        // byte-for-byte distinct in the key.
        assert_ne!(
            cache_key("not a url", None, None),
            cache_key("Not A URL", None, None)
        );
        assert_ne!(
            cache_key("not a url", None, None),
            cache_key("not a url ", None, None)
        );
    }

    #[tokio::test]
    async fn singleflight_coalesces_concurrent_misses() {
        let cache = ResponseCache::new(60, 16, 1024, 1 << 20);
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
        let cache = ResponseCache::new(60, 16, 1024, 1 << 20);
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

    #[test]
    fn total_byte_cap_evicts_lru_until_admitted() {
        // Four-byte bodies; a 10-byte aggregate cap retains at most two.
        let cache = ResponseCache::new(60, 16, 1024, 10);
        assert!(cache.insert("a", sample_solution("https://example.com/a", "aaaa")));
        assert!(cache.insert("b", sample_solution("https://example.com/b", "bbbb")));
        assert_eq!(cache.total_bytes(), 8);

        // "a" is the LRU entry; inserting "c" (4 bytes) evicts "a".
        assert!(cache.insert("c", sample_solution("https://example.com/c", "cccc")));
        assert!(cache.get("a").is_none());
        assert_eq!(cache.get("b").unwrap().response, "bbbb");
        assert_eq!(cache.get("c").unwrap().response, "cccc");
        assert_eq!(cache.len(), 2);
        assert_eq!(cache.total_bytes(), 8);
    }

    #[test]
    fn replacement_updates_byte_accounting() {
        let cache = ResponseCache::new(60, 8, 1024, 1024);
        assert!(cache.insert("k", sample_solution("https://example.com/k", "aaaa")));
        assert_eq!(cache.total_bytes(), 4);

        // Larger replacement: old bytes are released before adding new ones.
        assert!(cache.insert("k", sample_solution("https://example.com/k", "bbbbbb")));
        assert_eq!(cache.len(), 1);
        assert_eq!(cache.total_bytes(), 6);
        assert_eq!(cache.get("k").unwrap().response, "bbbbbb");

        // Smaller replacement cannot drift the counter downward.
        assert!(cache.insert("k", sample_solution("https://example.com/k", "x")));
        assert_eq!(cache.len(), 1);
        assert_eq!(cache.total_bytes(), 1);
    }

    #[test]
    fn ttl_pruning_updates_byte_accounting() {
        let cache = ResponseCache::new(10, 8, 1024, 1024);
        let t0 = Instant::now();
        let mut state = cache.inner.lock();
        assert!(state.insert_at(
            "a",
            sample_solution("https://example.com/a", "aaaa"),
            t0,
            Duration::from_secs(10),
            8,
            1024,
            1024,
        ));
        assert!(state.insert_at(
            "b",
            sample_solution("https://example.com/b", "bbbbbb"),
            t0,
            Duration::from_secs(10),
            8,
            1024,
            1024,
        ));
        assert_eq!(state.total_bytes, 10);

        state.prune_expired(t0 + Duration::from_secs(10));
        assert!(state.entries.is_empty());
        assert!(state.order.is_empty());
        assert_eq!(state.total_bytes, 0);
    }

    #[test]
    fn clear_resets_byte_accounting() {
        let cache = ResponseCache::new(60, 8, 1024, 1024);
        assert!(cache.insert("a", sample_solution("https://example.com/a", "aaaa")));
        assert!(cache.insert("b", sample_solution("https://example.com/b", "bb")));
        assert_eq!(cache.total_bytes(), 6);

        cache.clear();
        assert_eq!(cache.len(), 0);
        assert_eq!(cache.total_bytes(), 0);
        let state = cache.inner.lock();
        assert!(state.entries.is_empty());
        assert!(state.order.is_empty());
        assert_eq!(state.total_bytes, 0);
    }

    #[test]
    fn rejects_body_over_total_cap_without_evicting_existing() {
        // Per-response cap is loose; the aggregate cap is the binding limit.
        let cache = ResponseCache::new(60, 8, 1024, 10);
        assert!(cache.insert("keep", sample_solution("https://example.com/k", "keep")));
        // 11 bytes exceeds the whole 10-byte aggregate cap.
        assert!(!cache.insert("big", sample_solution("https://example.com/b", "12345678901")));

        assert_eq!(cache.len(), 1);
        assert_eq!(cache.total_bytes(), 4);
        assert_eq!(cache.get("keep").unwrap().response, "keep");
        assert!(cache.get("big").is_none());
    }

    #[test]
    fn counts_utf8_bytes_not_characters() {
        // "é" is 2 bytes and "😀" is 4 bytes: 2 characters, 6 UTF-8 bytes.
        let multibyte = "é😀";
        assert_eq!(multibyte.chars().count(), 2);
        assert_eq!(multibyte.len(), 6);

        let fits = ResponseCache::new(60, 8, 1024, 6);
        assert!(fits.insert("u", sample_solution("https://example.com/u", multibyte)));
        assert_eq!(fits.total_bytes(), 6);

        // One extra ASCII byte makes the same character count exceed the cap.
        let too_big = ResponseCache::new(60, 8, 1024, 6);
        assert!(!too_big.insert(
            "u",
            sample_solution("https://example.com/u", "é😀x")
        ));
        assert_eq!(too_big.len(), 0);
        assert_eq!(too_big.total_bytes(), 0);
    }

    #[tokio::test]
    async fn oversized_completion_is_shared_with_waiter_but_not_cached() {
        // Aggregate cap 8; the leader response is 9 bytes and cannot be stored.
        let cache = ResponseCache::new(60, 16, 1024, 8);
        assert!(cache.insert("keep", sample_solution("https://example.com/keep", "keep")));

        let leader = match cache.acquire_or_wait("big-key").await {
            AcquireResult::Leader(guard) => guard,
            _ => panic!("expected this call to become leader"),
        };

        let waiter_cache = cache.clone();
        let waiter = tokio::spawn(async move {
            match waiter_cache.acquire_or_wait("big-key").await {
                AcquireResult::Shared(sol) => sol.response,
                AcquireResult::Hit(sol) => panic!("oversized response must not be cached: {sol:?}"),
                AcquireResult::Leader(_) => panic!("existing waiter must coalesce behind leader"),
            }
        });

        // Let the waiter register its watch receiver before completion.
        tokio::time::sleep(Duration::from_millis(20)).await;

        let body = "123456789"; // 9 bytes > 8-byte aggregate cap
        let cached = leader.complete(sample_solution("https://example.com/big", body));
        assert!(!cached, "oversized response must not be retained");

        let shared_body = waiter.await.unwrap();
        assert_eq!(shared_body, body, "in-flight waiter still receives response");

        // Existing entry survived; nothing oversized was retained; inflight
        // bookkeeping was removed.
        assert_eq!(cache.get("keep").unwrap().response, "keep");
        assert!(cache.get("big-key").is_none());
        assert_eq!(cache.len(), 1);
        assert_eq!(cache.total_bytes(), 4);
        let state = cache.inner.lock();
        assert!(!state.inflight.contains_key("big-key"));
    }
}
