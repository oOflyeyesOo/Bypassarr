import contextlib
import logging
import os
import threading
import time
import weakref
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional, Tuple
from uuid import uuid4

import utils
import lifecycle
import warm_browser

# Recreate a session whose Chrome process tree exceeds this RSS (MB).
# 0 disables the ceiling.  Only applied on Linux (/proc).
def _session_max_memory_mb() -> int:
    raw = os.environ.get('SESSION_MAX_MEMORY_MB', '2048')
    try:
        return max(0, int(raw or 0))
    except ValueError:
        logging.warning('Invalid SESSION_MAX_MEMORY_MB=%r; using 2048', raw)
        return 2048


SESSION_MAX_MEMORY_MB = _session_max_memory_mb()


def _session_idle_ttl_seconds() -> int:
    raw = os.environ.get('SESSION_IDLE_TTL_SECONDS', '1800')
    try:
        return max(0, int(raw or 0))
    except ValueError:
        logging.warning('Invalid SESSION_IDLE_TTL_SECONDS=%r; using 1800', raw)
        return 1800


SESSION_IDLE_TTL_SECONDS = _session_idle_ttl_seconds()
MAX_SESSIONS = int(os.environ.get('MAX_SESSIONS', '8'))
if MAX_SESSIONS < 0:
    raise ValueError('MAX_SESSIONS must be non-negative')


@dataclass
class Session:
    session_id: str
    browser: object  # EngineBrowser
    tab: object      # EngineTab
    created_at: datetime
    # Proxy the browser was launched with, kept so recreation after a crash,
    # TTL expiry or memory-ceiling recycle relaunches behind the same proxy.
    proxy: Optional[dict] = None
    # Serializes access to this session's browser/tab: solves that reuse
    # the session, destroy() and TTL force_new recreation all hold it.
    lock: threading.RLock = field(default_factory=threading.RLock)
    last_used_at: float = field(default_factory=time.monotonic)

    def lifetime(self) -> timedelta:
        return datetime.now() - self.created_at

    @contextlib.contextmanager
    def locked(self):
        """Hold this session's lock across the whole solve.

        Lock order: the origin solve lock (taken by
        _cmd_request_get/_cmd_request_post around _resolve_challenge) is
        always acquired before the session lock; destroy() takes only
        the session lock. No path takes the session lock and then the
        origin lock, so the order is always origin -> session.
        """
        self.lock.acquire()
        try:
            yield
        finally:
            self.last_used_at = time.monotonic()
            self.lock.release()


class SessionsStorage:
    """SessionsStorage creates, stores and process all the sessions"""

    def __init__(self):
        self.sessions = {}
        self._capacity_lock = threading.Lock()
        self._starting = 0
        # Sessions, holders and waiters keep the lock alive across replacement.
        # Removing it explicitly on destroy could split waiters across two locks.
        self._id_locks = weakref.WeakValueDictionary()
        self._id_locks_guard = threading.Lock()

    def _id_lock(self, session_id: str) -> threading.RLock:
        with self._id_locks_guard:
            lock = self._id_locks.get(session_id)
            if lock is None:
                lock = threading.RLock()
                self._id_locks[session_id] = lock
            return lock

    def create(self, session_id: Optional[str] = None, proxy: Optional[dict] = None,
               force_new: Optional[bool] = False,
               liveness_timeout: float = 5, *, deadline: Optional[float] = None) -> Tuple[Session, bool]:
        """create creates new instance of browser if necessary,
        assign defined (or newly generated) session_id to the instance
        and returns the session object. If a new session has been created
        second argument is set to True.

        Note: The function is idempotent, so in case if session_id
        already exists in the storage a new instance won't be created
        and existing session will be returned. Second argument defines if
        new session has been created (True) or an existing one was used (False).
        """
        session_id = session_id or str(uuid4())
        lifecycle.mark('session_lookup')
        with self._locked_id(session_id, deadline):
            return self._create_locked(session_id, proxy=proxy, force_new=force_new,
                                       liveness_timeout=liveness_timeout, deadline=deadline)

    @contextlib.contextmanager
    def _locked_id(self, session_id, deadline):
        lock = self._id_lock(session_id)
        timeout = -1 if deadline is None else max(0.0, deadline - time.monotonic())
        if not lock.acquire(timeout=timeout):
            raise TimeoutError('Session lock timed out')
        try:
            yield
        finally:
            lock.release()

    def _create_locked(self, session_id: str, proxy: Optional[dict] = None,
                       force_new: Optional[bool] = False,
                       liveness_timeout: float = 5,
                       deadline: Optional[float] = None) -> Tuple[Session, bool]:

        # Remember the proxy an existing session was launched with so any
        # recreation below (force_new, dead browser, RSS ceiling) keeps it.
        # Never logged: it may carry credentials.
        previous_proxy = (self.sessions[session_id].proxy
                          if self.exists(session_id) else None)

        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Session lookup timed out')
            liveness_timeout = min(liveness_timeout, remaining)

        if force_new:
            self.destroy(session_id)

        if self.exists(session_id):
            session = self.sessions[session_id]
            reusable = self._is_alive(session, timeout=liveness_timeout) and not self._over_memory_limit(session)
            # An exhausted probe budget is not evidence of a dead browser.
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError('Session probe timed out')
            if reusable:
                session.last_used_at = time.monotonic()
                return session, False
            # A crashed (or bloated) session browser would poison every
            # later request on this session_id; drop and recreate it.
            logging.warning('Session browser is dead or over its memory ceiling; '
                            'recreating')
            self.destroy(session_id)

        effective_proxy = proxy if proxy is not None else previous_proxy
        timeout = None if deadline is None else deadline - time.monotonic()
        if timeout is not None and timeout <= 0:
            raise TimeoutError('Session startup timed out')
        # Reserve before launching. Different IDs have different locks and
        # can start concurrently. Never hold the capacity lock during I/O.
        with self._capacity_lock:
            if MAX_SESSIONS and len(self.sessions) + self._starting >= MAX_SESSIONS:
                raise RuntimeError('Persistent session limit reached. Close an unused session.')
            self._starting += 1
        session = None
        try:
            borrowed = None
            if (hasattr(warm_browser, 'has_ready_for_session')
                    and warm_browser.has_ready_for_session(effective_proxy)):
                try:
                    borrowed = utils.run_async(
                        warm_browser.acquire_for_session(effective_proxy),
                        timeout=timeout,
                    )
                except Exception:
                    borrowed = None
            if borrowed is not None:
                browser, tab = borrowed
            else:
                lifecycle.mark('browser_start')
                browser, tab = utils.run_async(utils.get_browser(effective_proxy), timeout=timeout)
            session = Session(session_id, browser, tab, datetime.now(), effective_proxy,
                              lock=self._id_lock(session_id))
        finally:
            with self._capacity_lock:
                self._starting -= 1
                if session is not None:
                    self.sessions[session_id] = session
        return session, True

    def exists(self, session_id: str) -> bool:
        return session_id in self.sessions

    @contextlib.contextmanager
    def idle_reaper(self):
        """Run cleanup outside request deadlines for the lifetime of the server."""
        if SESSION_IDLE_TTL_SECONDS <= 0:
            yield
            return
        stop = threading.Event()

        def sweep():
            while not stop.wait(min(60, SESSION_IDLE_TTL_SECONDS)):
                try:
                    self.reap_idle()
                except Exception:
                    logging.warning('Idle session sweep failed')

        worker = threading.Thread(target=sweep, name='session-reaper', daemon=True)
        worker.start()
        try:
            yield
        finally:
            stop.set()
            worker.join(timeout=5)

    def reap_idle(self, max_idle_seconds: Optional[float] = None) -> int:
        """Destroy sessions idle longer than max_idle_seconds; skips busy ones."""
        limit = SESSION_IDLE_TTL_SECONDS if max_idle_seconds is None else max_idle_seconds
        if not limit or limit <= 0:
            return 0
        now = time.monotonic()
        removed = 0
        for sid, candidate in self.sessions.copy().items():
            if now - candidate.last_used_at < limit:
                continue
            lock = self._id_lock(sid)
            if not lock.acquire(blocking=False):
                continue
            try:
                # A caller may have refreshed or replaced it since the snapshot.
                if (self.sessions.get(sid) is candidate
                        and now - candidate.last_used_at >= limit
                        and self.destroy(sid)):
                    removed += 1
                    logging.info('Closed idle session past %ss TTL', int(limit))
            finally:
                lock.release()
        return removed

    @staticmethod
    def _is_alive(session, timeout: float = 5) -> bool:
        """Cheap reuse probe: stopped flag plus a trivial JS round-trip.

        For real Playwright pages used within the last 5s, trust the live
        WebSocket connection/page state instead of paying a redundant IPC
        round-trip right before navigation.
        """
        if getattr(session.browser, 'stopped', False):
            return False
        page = getattr(session.tab, '_page', None)
        is_closed = getattr(page, 'is_closed', None)
        if callable(is_closed):
            try:
                if is_closed():
                    return False
                if time.monotonic() - getattr(session, 'last_used_at', 0.0) < 5.0:
                    return True
            except Exception:
                return False
        try:
            utils.run_async(session.tab.evaluate('1'), timeout=timeout)
            return True
        except Exception:
            return False

    @staticmethod
    def _over_memory_limit(session) -> bool:
        """True when the session's Chrome process subtree exceeds the RSS ceiling."""
        if not SESSION_MAX_MEMORY_MB or os.name != 'posix' or not os.path.isdir('/proc'):
            return False
        pid = getattr(session.browser, '_process_pid', None)
        if not pid:
            return False
        try:
            children = {}
            for name in os.listdir('/proc'):
                if not name.isdigit():
                    continue
                try:
                    with open(f'/proc/{name}/stat') as fh:
                        # comm may contain spaces/parens; fields after last ')'
                        tail = fh.read().rsplit(')', 1)[-1].split()
                    children.setdefault(int(tail[1]), []).append(int(name))
                except Exception:
                    continue
            total_kb = 0
            stack = [pid]
            seen = set()
            while stack:
                current = stack.pop()
                if current in seen:
                    continue
                seen.add(current)
                stack.extend(children.get(current, ()))
                try:
                    with open(f'/proc/{current}/status') as fh:
                        for line in fh:
                            if line.startswith('VmRSS:'):
                                total_kb += int(line.split()[1])
                                break
                except (OSError, ValueError, IndexError):
                    continue  # Process exited between the two reads.
                if total_kb > SESSION_MAX_MEMORY_MB * 1024:
                    return True
            return False
        except Exception:
            return False

    def destroy(self, session_id: str, *, deadline: Optional[float] = None) -> bool:
        """destroy closes the browser instance and removes session from the storage.
        The function is noop if session_id doesn't exist.
        The function returns True if session was found and destroyed,
        and False if session_id wasn't found.

        The per-session (id) lock is taken before closing, so a solve that is
        using this session's browser finishes first. An expired request must
        leave the session intact. Once removed, cleanup runs to completion.
        """
        with self._locked_id(session_id, deadline):
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError('Session destroy deadline expired')
            session = self.sessions.pop(session_id, None)
            if session is None:
                return False
            try:
                with lifecycle.cleanup():
                    utils.run_async(utils.close_browser(session.browser))
            except Exception:
                logging.warning('Error closing browser during session destroy')
            return True

    def get(self, session_id: str, ttl: Optional[timedelta] = None,
            liveness_timeout: float = 5, *, deadline: Optional[float] = None) -> Tuple[Session, bool]:
        """Charge lock contention and the reuse probe to the caller's monotonic deadline."""
        with self._locked_id(session_id, deadline):
            session, fresh = self._create_locked(session_id, liveness_timeout=liveness_timeout,
                                                 deadline=deadline)

            if ttl is not None and not fresh and session.lifetime() > ttl:
                logging.debug('Session lifetime expired; recreating')
                session, fresh = self._create_locked(session_id, proxy=session.proxy, force_new=True,
                                                     liveness_timeout=liveness_timeout, deadline=deadline)

            return session, fresh

    def session_ids(self) -> list[str]:
        return list(self.sessions.keys())
