"""Per-request timings shared with the browser loop through run_coroutine_threadsafe."""
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic


_current = ContextVar('browser_lifecycle', default=None)


class Timings:
    def __init__(self):
        self.started = self.since = monotonic()
        self.stage = 'validation'
        self.elapsed = {}
        self.budget_ms = None
        self.cleanup_failed = False

    def switch(self, name):
        now = monotonic()
        self.elapsed[self.stage] = self.elapsed.get(self.stage, 0) + now - self.since
        self.stage = name
        self.since = now

    def report(self, reason):
        last = self.stage
        self.switch('done')
        logging.log(
            logging.DEBUG if reason == 'ok' and not self.cleanup_failed else logging.WARNING,
            'Browser lifecycle result=%s last_stage=%s budget_ms=%s total_ms=%d '
            'cleanup_failed=%s stages_ms=%s',
            reason, last, self.budget_ms, round((self.since - self.started) * 1000),
            self.cleanup_failed, {k: round(v * 1000) for k, v in self.elapsed.items()})


@contextmanager
def track():
    timings = Timings()
    token = _current.set(timings)
    try:
        yield timings
    finally:
        _current.reset(token)


def set_budget(milliseconds):
    timings = _current.get()
    if timings is not None:
        timings.budget_ms = int(milliseconds)


def mark(stage):
    timings = _current.get()
    if timings is not None:
        timings.switch(stage)


def record_preparation(tab):
    """Attach overlapping creation durations to the checkout that received this tab."""
    timings = _current.get()
    durations = getattr(tab, 'preparation_times', None)
    if timings is not None and isinstance(durations, tuple):
        timings.elapsed['background_context'], timings.elapsed['background_page'] = durations


def cleanup_failed():
    timings = _current.get()
    if timings is not None:
        timings.cleanup_failed = True


@contextmanager
def cleanup():
    timings = _current.get()
    if timings is None:
        yield
        return
    previous = timings.stage
    timings.switch('cleanup')
    try:
        yield
    except BaseException:
        timings.cleanup_failed = True
        raise
    finally:
        timings.switch(previous)
