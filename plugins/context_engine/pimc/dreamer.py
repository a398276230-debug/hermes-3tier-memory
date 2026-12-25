"""Project-scoped maintenance. All entry points run outside the Store lock."""
import json
import logging
import sqlite3
import time
from collections import Counter
from concurrent.futures import Future
from contextvars import copy_context
from threading import Lock
from time import monotonic as _monotonic

from . import schedule_state
from .config import _ServiceConfig
from .http_diagnostics import (
    DiagnosticThrottle, llm_call_scope, log_dream_unavailable,
    log_dream_validation_failure, reset_attempt_buffer,
)
from .http_sanitize import safe_obj_chars
from .resilient_http import chat_json, chat_json_resilient
from .dream_plan import (COLUMNS, INSTRUCTION, Skip, allowed, apply, plan, prompt_rows,
                         report, scopes_for, shared, transaction)
from .dream_governance import classify, curate
from .dream_retro import retrospective
from .dream_workspace import workspace_task

TASKS = ('consolidate', 'retrospective', 'curate', 'map-memories', 'verify',
         'verify-broad', 'classify-memories', 'promote-primers')
_MEMORY_LIMIT = 128
_CHAPTER_LIMIT = 8
log = logging.getLogger(__name__)


def _facts(raw, public):
    try:
        facts = json.loads(raw) if raw and len(raw) <= 24000 else []
    except (ValueError, RecursionError):
        return []
    if not isinstance(facts, list):
        return []
    result = []
    for fact in facts[:16]:
        item = fact if isinstance(fact, dict) else {'content': fact}
        content, category = item.get('content'), item.get('category', 'fact')
        if isinstance(content, str) and isinstance(category, str) and allowed(public, category, content):
            result.append(fact)
    return result


class Dreamer:
    def __init__(self, store, cfg, pool, *, historian=None, index_pool=None):
        self.historian = historian
        self.store, self.pool, self.index_pool = store, pool, index_pool
        self.memory_enabled, self.memory_budget = True, 8000
        self._lock = Lock()
        self._states = {}
        self._pending = {}
        self._diag_throttle = DiagnosticThrottle()
        self.update_config(cfg)

    def update_config(self, cfg):
        raw = cfg or {}
        home = getattr(raw, 'hermes_home', None)
        self.cfg = _ServiceConfig(raw, hermes_home=home) if home else raw

    def status(self, project):
        with self._lock:
            return self._states.get(project, {'state': 'idle'}).copy()

    def schedule(self, scope, project, *, incremental=False):
        """Compatibility entry point for consolidation and turn-triggered work."""
        return self._submit('consolidate', project, scope, self.run, scope, project, incremental=incremental)

    def schedule_task(self, task, project, *, source=None, force=False, manual=True):
        return self._submit(task, project, source, self.run_task, task, project, force,
                            manual=manual, source=source)

    def _submit(self, task, project, origin, run, *args, **kwargs):
        key = (task, project, origin)
        with self._lock:
            future = self._pending.get(key)
            if future is not None and not future.done():
                return future
            queued = self._states[project] = report('queued')
            try:
                future = self.pool.submit(copy_context().run, self._run_queued, task, project, origin, run, args, kwargs)
            except RuntimeError:
                self._states[project] = report('failed', 'pool_unavailable')
                future = Future()
                future.set_result(self._states[project].copy())
                return future
            self._pending[key] = future
        future.add_done_callback(lambda done: self._forget(key, queued, done))
        return future

    def _run_queued(self, task, project, origin, run, args, kwargs):
        try:
            with schedule_state.adhoc(self.store, task, project, origin) as acquired:
                if acquired:
                    return run(*args, **kwargs)
            result = report('skipped', 'leased_or_unauthorized')
        except sqlite3.Error:
            result = report('failed', 'store_error')
        with self._lock:
            self._states[project] = result
        return result.copy()

    def _forget(self, key, queued, future):
        with self._lock:
            if self._pending.get(key) is future:
                del self._pending[key]
            if future.cancelled() and self._states.get(key[1]) is queued:
                self._states[key[1]] = report('skipped', 'cancelled')

    def run(self, scope, project, *, incremental=False):
        return self.run_task('consolidate', project, manual=not incremental, source=scope)

    def run_task(self, task, project, force=False, *, manual=False, source=None):
        """Synchronous. Cron drains; manual consolidation consumes at most four pages."""
        if not isinstance(project, str) or not project.strip():
            return report('skipped', 'invalid_scope')
        with self._lock:
            self._states[project] = report('running')
        with llm_call_scope(caller='dreamer', task=task, project=project, manual=manual,
                            throttle=self._diag_throttle) as dscope:
            try:
                if not self.memory_enabled or self.cfg.get('enabled') is False:
                    raise Skip('disabled')
                if task not in TASKS:
                    raise Skip('unknown_task')
                with self.store.lock:
                    scopes = scopes_for(self.store.db, project)
                if not scopes or (source is not None and source not in scopes):
                    raise Skip('unauthorized_project')
                if task == 'consolidate':
                    counts = self._consolidate(project, scopes, force, manual)
                elif task == 'retrospective':
                    counts = retrospective(self, project, scopes)
                elif task == 'curate':
                    counts = curate(self, project, scopes)
                elif task == 'promote-primers':
                    from .dream_primers import run_primers
                    counts = run_primers(self, project, scopes=scopes)
                elif task == 'classify-memories':
                    counts = classify(self, project, scopes, force)
                else:
                    counts = workspace_task(self, project, scopes, task, force)
                result = counts if 'state' in counts else report('ok', **counts)
                if result.get('state') == 'ok':
                    self._diag_throttle.clear(project, task)
                elif (result.get('state') == 'skipped' and result.get('reason') == 'invalid_response'
                        and not dscope.get('dream_diag_emitted')):
                    log_dream_validation_failure(log, dscope, self.cfg, reason_override='invalid_primer_response')
                if task == 'curate' or counts.get('added') or counts.get('updated'):
                    self._vectors(project, scopes)
            except Skip as exc:
                result = report('skipped', str(exc))
            except sqlite3.Error:
                result = report('failed', 'store_error')
            except (TypeError, ValueError, RecursionError, OverflowError) as exc:
                log_dream_validation_failure(log, dscope, self.cfg, exc)
                result = report('skipped', 'invalid_response')
            except (OSError, RuntimeError, LookupError):
                result = report('failed', 'source_unavailable')
        with self._lock:
            self._states[project] = result.copy()
        return result

    def _vectors(self, project, scopes):
        if self.store.embeddings.backend == 'disabled':
            return
        for scope in scopes:
            try:
                if self.index_pool:
                    self.index_pool.submit(copy_context().run, self.store.index_vectors, scope, project)
                else:
                    self.store.index_vectors(scope, project)
            except Exception:
                # Best effort; never undo committed watermarks on an embedding failure.
                break

    @property
    def has_model(self):
        pi = self.cfg.get('pi')
        return bool(self.cfg.get('model') or (isinstance(pi, dict) and pi.get('model')))

    def ask(self, instruction, data, public):
        with self.store.lock:
            if not schedule_state.owns_lease(self.store.db):
                raise Skip('lease_lost')
        if not self.has_model:
            raise Skip('no_model')
        if public:
            instruction += '\nShared context: no personal profiles, preferences, member identities or private data.'
        with llm_call_scope(caller='dreamer', task='ask', project=None, manual=True) as dscope:
            reset_attempt_buffer(dscope)
            t0 = _monotonic()
            try:
                reply = chat_json_resilient(self.cfg, instruction, data, lambda value: value,
                                            request=chat_json)
            except Exception as exc:
                diag = log_dream_unavailable(
                    log, dscope, self.cfg, exc,
                    elapsed_ms=max(0, int(round((_monotonic() - t0) * 1000))),
                    payload_chars=(len(instruction) if isinstance(instruction, str) else 0) + safe_obj_chars(data),
                )
                skip = Skip('llm_unavailable')
                skip.diagnostics = diag
                raise skip from None
            reset_attempt_buffer(dscope)
            dscope['last_reply_shape'] = (
                {k: None for k in reply if isinstance(k, str)} if isinstance(reply, dict) else type(reply).__name__
            )
            if not isinstance(reply, dict):
                raise ValueError('invalid response')
            return reply

    def pending_chapters(self, scope, *, limit, recent=False):
        """Never jump over an unresolved fallback, even with Historian disabled."""
        db = self.store.db
        meta = self.store.meta(scope)
        if not meta:
            return []
        floor = meta['history_floor_tag'] or 1
        after = 0 if recent else (meta['last_dreamed_tag'] or 0)
        stop = db.execute('''SELECT min(start_tag) FROM compartments
            WHERE scope_key=? AND status='materialized' AND is_fallback=1
            AND start_tag>=? AND end_tag>?''', (scope, floor, after)).fetchone()[0]
        order = 'DESC' if recent else 'ASC'
        rows = db.execute(f'''SELECT id,start_tag,end_tag,title,p1,facts,created_at
            FROM compartments WHERE scope_key=? AND status='materialized' AND coalesce(is_fallback,0)=0
            AND start_tag>=? AND end_tag>? AND (? IS NULL OR end_tag<?)
            ORDER BY end_tag {order}, id {order} LIMIT ?''', (scope, floor, after, stop, stop, limit)).fetchall()
        return rows[::-1] if recent else rows

    def _snapshot(self, scope, project, *, incremental=False, recent=False):
        db = self.store.db
        meta = self.store.meta(scope)
        if not meta or meta['authorized_project'] != project:
            return [], []
        chapters = self.pending_chapters(scope, limit=_CHAPTER_LIMIT, recent=recent)
        candidates = db.execute(f'''SELECT {COLUMNS} FROM memories WHERE scope_key=? AND status='active'
            AND category<>'primer' AND length(content)<=4096 AND length(category)<=80
            ORDER BY CASE WHEN id < ? THEN 0 ELSE 1 END, id DESC LIMIT ?''',
            (project, meta['dream_memory_cursor'], _MEMORY_LIMIT))
        memories, used = [], 0
        for row in candidates:
            used += len(row['content']) + len(row['category'])
            if used > min(64000, max(4096, self.memory_budget * 8)):
                break
            memories.append(row)
        return chapters, memories

    @staticmethod
    def _advance_cursor(db, scope, chapters, memories=()):
        db.execute('''UPDATE session_meta SET last_dreamed_tag=max(coalesce(last_dreamed_tag,0),?),
            last_dreamed_at=?,dream_memory_cursor=? WHERE scope_key=?''',
            (chapters[-1]['end_tag'], time.time(), memories[-1]['id'] if memories else None, scope))

    def _consolidate(self, project, scopes, force, manual):
        counts = Counter(batches=0, chapters=0, added=0, updated=0, archived=0)
        public = shared(project, scopes)
        for recent in (False, True):
            if recent and (not force or counts['batches']):
                break
            for scope in scopes:
                while not manual or counts['batches'] < 4:
                    with self.store.lock:
                        snapshot = self._snapshot(scope, project, recent=recent)
                    chapters, memories = snapshot
                    if not chapters:
                        break
                    visible = [r for r in memories if allowed(public, r['category'], r['content'])]
                    def visible_text(value, limit):
                        value = value or ''
                        return value[:limit] if allowed(public, 'fact', value) else ''

                    data = {'chapters': [dict(id=r['id'], title=visible_text(r['title'], 128),
                            p1=visible_text(r['p1'], 3500), facts=_facts(r['facts'], public)) for r in chapters],
                            'memories': prompt_rows(visible)}
                    reply = self.ask(INSTRUCTION, data, public)
                    by_id = {r['id']: r for r in visible}
                    ops = plan(reply, {r['id'] for r in chapters}, by_id, public)
                    with transaction(self, project, scopes) as db:
                        if self._snapshot(scope, project, recent=recent) != snapshot:
                            raise Skip('stale_snapshot')
                        counts.update(apply(db, project, by_id, ops))
                        self._advance_cursor(db, scope, chapters, memories)
                    counts.update(batches=1, chapters=len(chapters))
                    if recent:
                        break
        if not counts['batches']:
            raise Skip('up_to_date')
        return counts
