"""In-process wall clock for Dreamer. Never creates host cron jobs or sessions."""
import logging
import random
import sqlite3
import threading
import time
from bisect import bisect_right
from concurrent.futures import wait

from . import schedule_state as state
from .cron_expr import LocalCronExpr
from .schedule_state import DEFAULT_SCHEDULES, HEARTBEAT


__all__ = ['DreamScheduler', 'LocalCronExpr', 'DEFAULT_SCHEDULES']
log = logging.getLogger(__name__)
STARTUP_DELAY = 60
INTERVAL = 900
MAX_PROJECTS = 8


class DreamScheduler:
    """One clock per Store. The owner, not this scheduler, shuts down the pools."""

    def __init__(self, store, dreamer, config, clock=time.time):
        self.store = store
        self.dreamer = dreamer
        self.clock = clock
        self._thread = None
        self._stop = threading.Event()
        self._lifecycle = threading.Lock()
        self._busy = threading.Lock()
        self._after = ''
        self._index_after = ''
        self._index_future = None
        self._pending = None
        self.update_config(config)

    def update_config(self, config):
        self._policy = state.Policy(config)

    def status(self, project):
        return state.status(self.store, project, self._policy, self.clock())

    def register(self, project):
        policy = self._policy
        if policy.enabled and isinstance(project, str) and project.strip():
            now = self.clock()
            state.seed(self.store, project, policy, policy.schedule(now), now)

    def start(self):
        with self._lifecycle:
            if self._thread and self._thread.is_alive():
                return
            self._stop = threading.Event()
            self._thread = threading.Thread(name='pimc-cron', target=self._loop, daemon=True)
            self._thread.start()

    def stop(self):
        with self._lifecycle:
            self._stop.set()
            thread = self._thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout=2)

    def _loop(self):
        delay = STARTUP_DELAY + random.uniform(0, 15)
        try:
            policy = self._policy
            if policy.enabled:
                now = self.clock()
                slots = policy.schedule(now)
                for project in state.projects(self.store):
                    if self._stop.is_set():
                        return
                    state.seed(self.store, project, policy, slots, now)
        except sqlite3.Error:
            log.warning('PiMC startup schedule registration deferred')
        while not self._stop.wait(delay):
            next_tick = time.monotonic() + INTERVAL
            try:
                self.tick()
            except Exception:
                log.exception('PiMC maintenance tick failed')
            delay = max(0, next_tick - time.monotonic())

    def tick(self, now=None):
        """Synchronous pass; explicit now is a deterministic virtual wall clock."""
        if self._stop.is_set() or not self._busy.acquire(blocking=False):
            return 0
        try:
            clock = self.clock if now is None else (lambda: now)
            policy = self._policy
            if not policy.enabled:
                return 0
            instant = clock()
            projects = state.projects(self.store)
            slots = policy.schedule(instant)
            # Seed *every* project even when only eight can run. Otherwise an
            # unvisited project loses its first scheduled window on restart.
            cut = bisect_right(projects, self._after)
            work = []
            for project in projects[cut:] + projects[:cut]:
                if self._stop.is_set():
                    return 0
                try:
                    rows = state.plan(self.store, project, policy, slots, instant)
                except sqlite3.OperationalError:
                    log.warning('PiMC schedule planning deferred')
                    continue
                if rows and len(work) < MAX_PROJECTS:
                    work.append((project, rows))
            try:
                self._maintain(projects)
            except sqlite3.Error:
                log.warning('PiMC database maintenance deferred')
            count = 0
            for index, (project, rows) in enumerate(work):
                if index and threading.current_thread() is self._thread and self._stop.wait(2):
                    break
                self._after = project
                for row in rows:
                    if self._stop.is_set() or (self._pending and not self._pending.done()):
                        return count
                    cron = policy.crons[row['task_name']]
                    if not self._enabled(row['task_name'], cron):
                        continue
                    job = state.claim(self.store, row, cron, clock())
                    if job:
                        self._dispatch(job, clock, policy.timeout)
                        count += 1
            return count
        finally:
            self._busy.release()

    def _enabled(self, task, cron):
        policy = self._policy
        return policy.enabled and policy.crons[task].expression == cron.expression

    def _maintain(self, projects):
        # Use the separate vector pool. One bounded rotating sweep at a time,
        # including on quiet days when no scheduled model work is due.
        with self.store.lock, self.store.db:
            self.store.db.execute('PRAGMA optimize')
        pool = getattr(self.dreamer, 'index_pool', None)
        if pool is None:
            pool = getattr(getattr(self.dreamer, 'historian', None), 'index_pool', None)
        if not pool or not projects or (self._index_future and not self._index_future.done()):
            return
        cut = bisect_right(projects, self._index_after)
        batch = (projects[cut:] + projects[:cut])[:MAX_PROJECTS]
        self._index_after = batch[-1]
        try:
            self._index_future = pool.submit(self._index, batch)
        except RuntimeError:
            log.debug('PiMC index pool is closing')

    def _index(self, projects):
        for project in projects:
            with self.store.lock:
                scopes = self.store.db.execute('''SELECT scope_key FROM session_meta
                    WHERE authorized_project=?''', (project,)).fetchall()
            for (scope,) in scopes:
                if self._stop.is_set() or not self._policy.enabled:
                    return
                with self.store.lock:
                    bound = self.store.db.execute('''SELECT 1 FROM session_meta
                        WHERE scope_key=? AND authorized_project=?''', (scope, project)).fetchone()
                if bound:
                    try:
                        self.store.index_vectors(scope, project)
                    except Exception:
                        log.warning('PiMC vector maintenance deferred')

    def _execute(self, job, clock, deadline):
        # Revalidate after waiting in the shared pool. No DB lock around file
        # probes, transport, submit, or waiting on another thread.
        reason = state.check_input(self.store, job)
        if reason:
            return dict(state='skipped', reason=reason)
        if not state.renew(self.store, job, clock()):
            return None
        if self._stop.is_set() or not self._enabled(job.task, job.cron):
            return None
        if time.monotonic() >= deadline:
            return dict(state='failed', reason='timeout')
        def valid():
            return (not self._stop.is_set() and self._enabled(job.task, job.cron)
                    and time.monotonic() < deadline)

        with state.active(job, clock, valid):
            result = self.dreamer.run_task(job.task, job.project, force=False)
        return result if isinstance(result, dict) else dict(state='failed', reason='invalid_result')

    def _dispatch(self, job, clock, timeout):
        deadline = time.monotonic() + timeout
        try:
            future = self.dreamer.pool.submit(self._execute, job, clock, deadline)
        except Exception:
            state.release(self.store, job)
            log.warning('PiMC dream submission deferred')
            return
        self._pending = future
        heartbeat = time.monotonic() + HEARTBEAT
        while not future.done():
            if self._stop.is_set():
                if future.cancel():
                    state.release(self.store, job)
                else:
                    threading.Thread(target=self._guard, args=(job, future, clock),
                                     name='pimc-cron-lease', daemon=True).start()
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if time.monotonic() >= heartbeat:
                if not state.renew(self.store, job, clock()):
                    future.cancel()
                    return
                heartbeat = time.monotonic() + HEARTBEAT
            wait([future], timeout=min(0.2, remaining))
        if time.monotonic() >= deadline:
            future.cancel()
            running = not future.done()
            state.finish(self.store, job, clock(), dict(state='failed', reason='timeout'), keep_lease=running)
            if running:
                # Python cannot kill a synchronous worker. Fence its late result
                # and retain exclusive ownership until it actually returns.
                threading.Thread(target=self._guard, args=(job, future, clock),
                                 name='pimc-cron-lease', daemon=True).start()
        else:
            self._complete(job, future, clock)

    def _guard(self, job, future, clock):
        done = threading.Event()
        future.add_done_callback(lambda _: done.set())
        try:
            while not done.wait(HEARTBEAT):
                if not state.renew(self.store, job, clock()):
                    return
            state.release(self.store, job)
        except sqlite3.Error:
            log.debug('PiMC closing; outstanding lease will expire')

    def _complete(self, job, future, clock):
        try:
            try:
                result = future.result()
            except Exception:
                result = dict(state='failed', reason='task_error')
            if result is None:
                state.release(self.store, job)
                return
            state.finish(self.store, job, clock(), result)
        except sqlite3.Error:
            log.warning('PiMC completion deferred to lease expiry')
