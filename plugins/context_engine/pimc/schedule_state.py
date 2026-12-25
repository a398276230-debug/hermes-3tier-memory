"""Durable slots and fenced claims for PiMC's internal maintenance clock."""
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta

from .cron_expr import LocalCronExpr, local_timestamp


DEFAULT_SCHEDULES = {
    'map-memories': '0 2 * * *',
    'consolidate': '0 3 * * *',
    'verify': '30 3 * * *',
    'verify-broad': '0 4 * * 0',
    'curate': '0 4 * * 0',
    'promote-primers': '30 4 * * *',
    'retrospective': '0 5 * * *',
    'classify-memories': '0 6 * * *',
}
WORKSPACE_TASKS = {'map-memories', 'verify', 'verify-broad'}
LEASE_SECONDS = 600
HEARTBEAT = LEASE_SECONDS / 3
_ACTIVE = ContextVar('pimc_dream_lease', default=None)


class Policy:
    def __init__(self, config):
        dream = config.get('dreamer') or {}
        auto = config.get('dreamer_auto') or {}
        memory = config.get('memory') or {}
        overrides = dream.get('schedules') or {}
        self.enabled = dream.get('enabled', True) and memory.get('enabled', True)
        self.budget = memory.get('budget_tokens', 8000)
        self.cooldown = auto.get('cooldown_s', 1800)
        self.minimum = auto.get('min_chapters', 3)
        try:
            self.timeout = float(dream.get('task_timeout_s', LEASE_SECONDS))
        except (TypeError, ValueError, OverflowError):
            self.timeout = LEASE_SECONDS
        if not 0 < self.timeout < float('inf'):
            self.timeout = LEASE_SECONDS
        self.crons = {}
        self.invalid = set()
        for task, default in DEFAULT_SCHEDULES.items():
            try:
                cron = LocalCronExpr(overrides.get(task, default) or '')
            except ValueError:
                self.invalid.add(task)
                cron = LocalCronExpr('')
            self.crons[task] = cron

    def schedule(self, now):
        # Include the current minute on first registration, but don't invent a
        # backlog from before registration. Existing slots survive restarts.
        start = (now // 60) * 60 - 1
        return {task: cron.next_due_after(start) for task, cron in self.crons.items()}


def projects(store):
    with store.lock:
        rows = store.db.execute('''SELECT DISTINCT authorized_project FROM session_meta
            WHERE authorized_project IS NOT NULL ORDER BY authorized_project''').fetchall()
    return [p for (p,) in rows if isinstance(p, str) and p.strip()]


def _idle(db, project, now, policy):
    # A fallback is a per-session barrier, not a reason to starve other sessions.
    rows = db.execute('''WITH pending AS MATERIALIZED (
            SELECT c.scope_key,c.created_at,c.start_tag,c.end_tag,c.is_fallback,m.last_dreamed_at
            FROM session_meta m JOIN compartments c USING(scope_key)
            WHERE m.authorized_project=? AND c.status='materialized'
              AND c.start_tag>=coalesce(m.history_floor_tag,1) AND c.end_tag>coalesce(m.last_dreamed_tag,0)
        ), barriers AS (
            SELECT scope_key,min(start_tag) AS stop FROM pending WHERE is_fallback=1 GROUP BY scope_key
        ) SELECT min(created_at),count(*),last_dreamed_at FROM pending LEFT JOIN barriers USING(scope_key)
            WHERE coalesce(is_fallback,0)=0 AND (stop IS NULL OR end_tag<stop)
            GROUP BY scope_key''', (project,))
    for oldest, count, last in rows:
        elapsed = float('inf') if last is None else now - last
        if count >= policy.minimum and elapsed >= min(60, policy.cooldown):
            return True
        if oldest is not None and now - oldest >= policy.cooldown and elapsed >= policy.cooldown:
            return True
    return False


def _over_budget(db, project, now, row, policy):
    four = datetime.fromtimestamp(now).replace(hour=4, minute=0, second=0, microsecond=0)
    if local_timestamp(four) > now:
        four -= timedelta(days=1)
    boundary = local_timestamp(four)
    if row['last_run_at'] is not None and row['last_run_at'] >= boundary:
        return False
    if row['last_run_at'] is None and row['updated_at'] > boundary + 900:
        return False
    # Same per-entry UTF-8 estimate as store.tokens, without copying full text.
    tokens = db.execute('''SELECT sum(max(1,(length(cast(content AS blob))+2)/3))
        FROM memories WHERE scope_key=? AND status='active' AND created_at<=?''',
        (project, boundary)).fetchone()[0]
    return (tokens or 0) > 1.5 * policy.budget


def _slots(db, project):
    return {r['task_name']: r for r in db.execute(
        'SELECT * FROM task_schedule_state WHERE project_key=?', (project,))}


@contextmanager
def _lease_write(store):
    # A claim must be durable before launching a worker. Never nest BEGIN or
    # commit a caller's pending writes; leave this slot for the next tick.
    with store.lock:
        if store.db.in_transaction:
            yield False
            return
        with store.db:
            store.db.execute('BEGIN IMMEDIATE')
            yield True


def seed(store, project, policy, slots, now):
    """Persist new slots without overwriting a concurrent worker's claim."""
    db = store.db
    with store.lock:
        rows = _slots(db, project)
        changes = []
        for task, due in slots.items():
            row = rows.get(task)
            expr = policy.crons[task].expression
            if due is None and (not row or row['cron_expr'] != expr):
                expr = ''
            if (row is None and expr) or (row and row['cron_expr'] != expr):
                changes.append((project, task, expr, due or 0, now))
        if changes:
            with _lease_write(store) as ready:
                if not ready:
                    return rows
                db.executemany('''INSERT INTO task_schedule_state
                    (project_key,task_name,cron_expr,next_due_at,updated_at) VALUES(?,?,?,?,?)
                    ON CONFLICT(project_key,task_name) DO UPDATE SET cron_expr=excluded.cron_expr,
                        next_due_at=excluded.next_due_at, updated_at=excluded.updated_at
                    WHERE cron_expr<>excluded.cron_expr AND (lease_until IS NULL OR lease_until<=excluded.updated_at)''',
                    changes)
                rows = _slots(db, project)
        return rows


def plan(store, project, policy, slots, now):
    db = store.db
    with store.lock:
        rows = seed(store, project, policy, slots, now)
        due_rows = []
        for task in slots:
            if not policy.crons[task].enabled:
                continue
            row = rows.get(task)
            if not row or row['cron_expr'] != policy.crons[task].expression:
                continue
            if row['lease_until'] is not None and row['lease_until'] > now:
                continue
            due = row['next_due_at'] <= now
            if not due and task == 'consolidate':
                last = row['last_run_at']
                due = (last is None or now - last >= 60) and _idle(db, project, now, policy)
            if not due and task == 'curate':
                due = _over_budget(db, project, now, row, policy)
            if due:
                due_rows.append(row)
        return due_rows


@dataclass(frozen=True)
class Claim:
    project: str
    task: str
    owner: str
    due: float
    cron: LocalCronExpr

    @property
    def key(self):
        return self.project, self.task, self.owner


def claim(store, row, cron, now):
    """Compare both clocks: an idle pass may consume work without moving next_due_at."""
    job = Claim(row['project_key'], row['task_name'], uuid.uuid4().hex, row['next_due_at'], cron)
    db = store.db
    with _lease_write(store) as ready:
        if not ready:
            return None
        changed = db.execute('''UPDATE task_schedule_state SET lease_owner=?,lease_until=?,updated_at=?
            WHERE project_key=? AND task_name=? AND cron_expr=? AND next_due_at=? AND last_run_at IS ?
              AND (lease_until IS NULL OR lease_until<=?)
              AND EXISTS(SELECT 1 FROM session_meta WHERE authorized_project=?)''',
            (job.owner, now + LEASE_SECONDS, now, job.project, job.task, cron.expression, job.due,
             row['last_run_at'], now, job.project)).rowcount
        return job if changed else None


def check_input(store, job):
    with store.lock:
        paths = store.db.execute('''SELECT workspace_cwd FROM session_meta
            WHERE authorized_project=?''', (job.project,)).fetchall()
    if not paths:
        return 'unauthorized'
    if job.task in WORKSPACE_TASKS:
        roots = {path for (path,) in paths if path}
        if len(roots) != 1:
            return 'no_workspace'
        path = roots.pop()
        if (not isinstance(path, str) or not os.path.isabs(path)
                or path.replace('\\', '/').startswith('//') or not os.path.isdir(path)):
            return 'no_workspace'
    return None


def renew(store, job, now):
    with store.lock, store.db:
        return store.db.execute('''UPDATE task_schedule_state SET lease_until=max(lease_until,?)
            WHERE project_key=? AND task_name=? AND lease_owner=? AND lease_until>?''',
            (now + LEASE_SECONDS, *job.key, now)).rowcount == 1


def release(store, job):
    with store.lock, store.db:
        store.db.execute('''UPDATE task_schedule_state SET lease_owner=NULL,lease_until=NULL
            WHERE project_key=? AND task_name=? AND lease_owner=?''', job.key)


@contextmanager
def active(job, clock, valid):
    token = _ACTIVE.set((job, clock, valid))
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def owns_lease(db):
    lease = _ACTIVE.get()
    if lease is None:
        return True
    job, clock, valid = lease
    return valid() and db.execute('''SELECT 1 FROM task_schedule_state
        WHERE project_key=? AND task_name=? AND lease_owner=? AND lease_until>?''',
        (*job.key, clock())).fetchone() is not None


@contextmanager
def adhoc(store, task, project, source):
    """Manual and turn-triggered jobs share cron's lease without consuming its slot."""
    now = time.time()
    job = Claim(project, task, uuid.uuid4().hex, 0, LocalCronExpr(''))
    db = store.db
    with _lease_write(store) as ready:
        acquired = ready and db.execute('''INSERT INTO task_schedule_state
            (project_key,task_name,cron_expr,next_due_at,updated_at,lease_owner,lease_until)
            SELECT ?,?,'',0,?,?,? WHERE EXISTS(SELECT 1 FROM session_meta
                WHERE authorized_project=? AND (? IS NULL OR scope_key=?))
            ON CONFLICT(project_key,task_name) DO UPDATE SET
                lease_owner=excluded.lease_owner,lease_until=excluded.lease_until
            WHERE lease_until IS NULL OR lease_until<=?''',
            (project, task, now, job.owner, now + LEASE_SECONDS, project, source, source, now)).rowcount
    if not acquired:
        yield False
        return
    done = threading.Event()

    def heartbeat():
        while not done.wait(HEARTBEAT):
            try:
                if not renew(store, job, time.time()):
                    return
            except sqlite3.Error:
                return

    thread = threading.Thread(target=heartbeat, name='pimc-dream-lease', daemon=True)
    try:
        thread.start()
        with active(job, time.time, lambda: True):
            yield True
    finally:
        done.set()
        release(store, job)


def _code(value, default):
    return value if isinstance(value, str) and re.fullmatch('[a-z][a-z0-9_]{0,63}', value) else default


def finish(store, job, now, result, *, keep_lease=False):
    state = _code(result.get('state', result.get('status')), 'failed')
    error = _code(result.get('reason'), None)
    cursor = result.get('cursor_json', result.get('cursor'))
    if cursor is not None:
        try:
            if isinstance(cursor, str):
                cursor = json.loads(cursor)
            cursor = json.dumps(cursor, allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            state, error, cursor = 'failed', 'invalid_cursor', None
    due = job.due
    if due <= now:
        due = job.cron.next_due_after(now, consumed=due)
    # No occurrence in the search horizon (e.g. Feb 29): mark dormant;
    # plan() will seed it again when it comes into range.
    with store.lock, store.db:
        store.db.execute('''UPDATE task_schedule_state SET last_run_at=?,last_status=?,last_error=?,
            cursor_json=coalesce(?,cursor_json),next_due_at=?,cron_expr=?,updated_at=?,
            lease_owner=CASE WHEN ? THEN lease_owner END,lease_until=CASE WHEN ? THEN lease_until END
            WHERE project_key=? AND task_name=? AND lease_owner=? AND lease_until>?''',
            (now, state, error, cursor, due or 0, job.cron.expression if due is not None else '', now,
             keep_lease, keep_lease, *job.key, now))


def status(store, project, policy, now):
    if not isinstance(project, str) or not project.strip():
        return {}
    with store.lock:
        if not store.db.execute('SELECT 1 FROM session_meta WHERE authorized_project=?', (project,)).fetchone():
            return {}
        rows = _slots(store.db, project)
    result = {}
    for task, cron in policy.crons.items():
        row = rows.get(task)
        enabled = policy.enabled and cron.enabled
        due = None
        if enabled:
            due = (row['next_due_at'] if row and row['cron_expr'] == cron.expression
                   else cron.next_due_after((now // 60) * 60 - 1))
        result[task] = dict(enabled=enabled, cron_expr=cron.expression, next_due_at=due,
                            last_run_at=row and row['last_run_at'], last_status=row and row['last_status'],
                            last_error='invalid_cron' if task in policy.invalid else row and row['last_error'],
                            lease_until=row and row['lease_until'])
    return result
