import contextlib
import logging
import os
import threading
import weakref
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional, Tuple
from uuid import uuid1

import utils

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


@dataclass
class Session:
    session_id: str
    browser: object  # nodriver Browser
    tab: object      # nodriver Tab
    created_at: datetime
    # Proxy the browser was launched with, kept so recreation after a crash,
    # TTL expiry or memory-ceiling recycle relaunches behind the same proxy.
    proxy: Optional[dict] = None
    # Serializes access to this session's browser/tab: solves that reuse
    # the session, destroy() and TTL force_new recreation all hold it.
    lock: threading.RLock = field(default_factory=threading.RLock)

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
            self.lock.release()


class SessionsStorage:
    """SessionsStorage creates, stores and process all the sessions"""

    def __init__(self):
        self.sessions = {}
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
               liveness_timeout: float = 5) -> Tuple[Session, bool]:
        """create creates new instance of browser if necessary,
        assign defined (or newly generated) session_id to the instance
        and returns the session object. If a new session has been created
        second argument is set to True.

        Note: The function is idempotent, so in case if session_id
        already exists in the storage a new instance won't be created
        and existing session will be returned. Second argument defines if
        new session has been created (True) or an existing one was used (False).
        """
        session_id = session_id or str(uuid1())
        with self._id_lock(session_id):
            return self._create_locked(session_id, proxy=proxy, force_new=force_new,
                                       liveness_timeout=liveness_timeout)

    def _create_locked(self, session_id: str, proxy: Optional[dict] = None,
                       force_new: Optional[bool] = False,
                       liveness_timeout: float = 5) -> Tuple[Session, bool]:

        # Remember the proxy an existing session was launched with so any
        # recreation below (force_new, dead browser, RSS ceiling) keeps it.
        # Never logged: it may carry credentials.
        previous_proxy = (self.sessions[session_id].proxy
                          if self.exists(session_id) else None)

        if force_new:
            self.destroy(session_id)

        if self.exists(session_id):
            session = self.sessions[session_id]
            if self._is_alive(session, timeout=liveness_timeout) and not self._over_memory_limit(session):
                return session, False
            # A crashed (or bloated) session browser would poison every
            # later request on this session_id; drop and recreate it.
            logging.warning('Session browser is dead or over its memory ceiling; '
                            'recreating')
            self.destroy(session_id)

        effective_proxy = proxy if proxy is not None else previous_proxy
        browser, tab = utils.run_async(utils.get_browser(effective_proxy))
        created_at = datetime.now()
        session = Session(session_id, browser, tab, created_at, effective_proxy,
                          lock=self._id_lock(session_id))

        self.sessions[session_id] = session

        return session, True

    def exists(self, session_id: str) -> bool:
        return session_id in self.sessions

    @staticmethod
    def _is_alive(session, timeout: float = 5) -> bool:
        """Cheap reuse probe: stopped flag plus a trivial JS round-trip.

        ``timeout`` bounds the probe so a caller with a short remaining
        request budget is not charged a fixed 5 s.
        """
        if getattr(session.browser, 'stopped', False):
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
            parents = {}
            rss_kb = {}
            for name in os.listdir('/proc'):
                if not name.isdigit():
                    continue
                try:
                    with open(f'/proc/{name}/stat') as fh:
                        # comm may contain spaces/parens; fields after last ')'
                        tail = fh.read().rsplit(')', 1)[-1].split()
                    parents[int(name)] = int(tail[1])  # ppid is field 4 overall
                    with open(f'/proc/{name}/status') as fh:
                        for line in fh:
                            if line.startswith('VmRSS:'):
                                rss_kb[int(name)] = int(line.split()[1])
                                break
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
                total_kb += rss_kb.get(current, 0)
                stack.extend(p for p, ppid in parents.items() if ppid == current)
            return total_kb > SESSION_MAX_MEMORY_MB * 1024
        except Exception:
            return False

    def destroy(self, session_id: str) -> bool:
        """destroy closes the browser instance and removes session from the storage.
        The function is noop if session_id doesn't exist.
        The function returns True if session was found and destroyed,
        and False if session_id wasn't found.

        The per-session (id) lock is taken before closing, so a solve that is
        using this session's browser finishes first.
        """
        lock = self._id_lock(session_id)
        with lock:
            session = self.sessions.pop(session_id, None)
            if session is None:
                return False
            try:
                utils.run_async(utils.close_browser(session.browser))
            except Exception:
                logging.warning('Error closing browser during session destroy')
            return True

    def get(self, session_id: str, ttl: Optional[timedelta] = None,
            liveness_timeout: float = 5) -> Tuple[Session, bool]:
        with self._id_lock(session_id):
            session, fresh = self._create_locked(session_id, liveness_timeout=liveness_timeout)

            if ttl is not None and not fresh and session.lifetime() > ttl:
                logging.debug('Session lifetime expired; recreating')
                session, fresh = self._create_locked(session_id, proxy=session.proxy, force_new=True,
                                                     liveness_timeout=liveness_timeout)

            return session, fresh

    def session_ids(self) -> list[str]:
        return list(self.sessions.keys())
