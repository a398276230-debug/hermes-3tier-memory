"""Prepare chapters in the background; only a page break can retire live rows."""
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from threading import Lock

from . import facts
from .config import _ServiceConfig
from .config_validation import _bool
from .historian_archive import ArchiveWriter, original_rows
from .historian_batch import Batch, _INSTRUCTION, _LIMITS, _validate_historian_batch, _validated
from .historian_transcript import _chunks, _extract, expand_tools, gap, prepare_historian_transcript
from .history_render import (adaptive_history_budget, compute_effective_half_life,
                             decay_tier_for_age, render_history)
from .http_diagnostics import llm_call_scope
from .resilient_http import chat_json, chat_json_resilient
from .store import MARK


class Historian(ArchiveWriter):
    def __init__(self, store, cfg=None, *, stage_tokens=12000, index_pool=None):
        self.store = store
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='pimc-hist')
        self.index_pool = index_pool
        self.memory_enabled = True
        self.promote_facts = True
        self.future = None
        self._generations = {}  # Protected by store.lock, along with the coverage snapshot.
        self._state_lock = Lock()
        self._jobs = {}
        self._upgrade_jobs = {}
        self._upgraded_scopes = set()
        self._last_scope = None
        self._stats = defaultdict(lambda: dict(staged=0, llm_successes=0, llm_fallbacks=0, last_error=None))
        self.update_config(cfg, stage_tokens=stage_tokens)

    def update_config(self, cfg, *, stage_tokens=None):
        raw = cfg or {}
        home = getattr(raw, 'hermes_home', None)
        self._cfg = _ServiceConfig(raw, hermes_home=home) if home else dict(raw)
        self._enabled = bool(self._cfg.get('enabled', True) and self._cfg.get('model') and self._cfg.get('base_url'))
        self.promote_facts = (
            _bool(self._cfg['promote_facts'], 'historian.promote_facts')
            if 'promote_facts' in self._cfg else True
        )
        if stage_tokens is not None:
            self.stage_tokens = max(1, int(stage_tokens or 12000))

    def consume_upgraded(self, scope) -> bool:
        with self._state_lock:
            if scope in self._upgraded_scopes:
                self._upgraded_scopes.discard(scope)
                return True
            return False

    def status(self, scope=None):
        with self._state_lock:
            scope = scope if scope is not None else self._last_scope
            job = self._jobs.get(scope)
            up_job = self._upgrade_jobs.get(scope)
            running = (job is not None and not job.done()) or (up_job is not None and not up_job.done())
            return dict(self._stats[scope], enabled=self._enabled, running=running)

    def invalidate(self, scope):
        """Fence queued and in-flight work; call inside the recomp writer's store.lock."""
        with self.store.lock:
            self._generations[scope] = self._generations.get(scope, 0) + 1

    def schedule(self, scope, rows):
        with self.store.lock, self._state_lock:
            pending = self._jobs.get(scope)
            if pending is not None and not pending.done():
                return
            self._last_scope = scope
            self.future = self._jobs[scope] = self.pool.submit(
                copy_context().run, self.stage, scope, tuple(rows),
                _expected_generation=self._generations.get(scope, 0))

    def schedule_upgrade(self, scope):
        if not self._enabled:
            return None
        with self.store.lock, self._state_lock:
            pending = self._upgrade_jobs.get(scope)
            if pending is not None and not pending.done():
                return pending
            if not self.store.db.execute('''SELECT 1 FROM compartments WHERE scope_key=?
                    AND status='materialized' AND is_fallback=1 LIMIT 1''', (scope,)).fetchone():
                return None
            gen = self._generations.get(scope, 0)
            fut = self._upgrade_jobs[scope] = self.pool.submit(
                copy_context().run, self.upgrade_fallbacks, scope, _expected_generation=gen)
            return fut

    def _project(self, scope):
        return facts.authorized_project(self.store, scope) if self.memory_enabled else None

    def _snapshot(self, scope):
        meta = self.store.meta(scope)
        floors = (meta['materialized_up_to_tag'], meta['view_floor_tag'] - 1, meta['history_floor_tag'] - 1) if meta else ()
        end = self.store.db.execute(
            "SELECT max(end_tag) FROM compartments WHERE scope_key=? AND status='materialized'",
            (scope,),
        ).fetchone()[0]
        return (self._generations.get(scope, 0), meta['session_id'] if meta else None,
                meta['fold_tag'] if meta else None, floors, self._project(scope), max((end or 0, *floors)))

    def _references(self, scope, before_tag):
        with self.store.lock:
            db = self.store.db
            project = self._project(scope)
            rows = db.execute('''SELECT start_tag,end_tag,title,p3 FROM compartments
                WHERE scope_key=? AND end_tag<? AND status='materialized' AND start_tag >=
                (SELECT history_floor_tag FROM session_meta WHERE scope_key=?)
                ORDER BY end_tag DESC LIMIT 4''', (scope, before_tag, scope)).fetchall()
            memory = db.execute('''SELECT content,category FROM memories WHERE scope_key=? AND status='active'
                AND (expires_at IS NULL OR expires_at>?) ORDER BY importance DESC,updated_at DESC,id DESC LIMIT 40''',
                (project, time.time())).fetchall() if project else []
        refs = [{'range': f'{MARK}{lo}{MARK}-{MARK}{hi}{MARK}', 'title': title, 'p3': gist}
                for lo, hi, title, gist in reversed(rows) if title]
        memories = [dict(content=text[:240], category=category) for text, category in memory
                    if not facts.unsafe_fact(text)]
        return project, refs, memories

    def _summarize_with_origin(self, scope, chunk, *, allow_tail=False):
        """Forced by default: upgrade/recomp must cover the entire archived range."""
        if self._enabled:
            project, refs, memory = self._references(scope, chunk[0]['_tag'])
            unbound = {}
            data = {'transcript': prepare_historian_transcript(chunk, unbound=unbound)}
            if unbound:
                data['unbound_outputs'] = unbound
            if refs:
                data['prior_chapters'] = refs
            if memory:
                data['project_memory'] = memory
            tail_rule = ('\nAn unfinished topic may be deferred: set top-level unprocessed_from_tag to '
                         'its first user tag in the final 35% of messages and stop immediately before it.'
                         if allow_tail else '\nCover the full transcript. No unprocessed_from_tag permitted.')

            def validate(reply):
                return _validate_historian_batch(reply, chunk, allow_tail=allow_tail, project=project)

            try:
                with llm_call_scope(caller='historian', task='summarize', project=project, manual=True):
                    batch = chat_json_resilient(self._cfg, _INSTRUCTION + tail_rule, data, validate, request=chat_json)
            except Exception:
                with self._state_lock:
                    self._stats[scope]['llm_fallbacks'] += 1
                    self._stats[scope]['last_error'] = 'summary_failed'
            else:
                with self._state_lock:
                    self._stats[scope]['llm_successes'] += 1
                    self._stats[scope]['last_error'] = None
                return batch, 0
        return _extract(chunk, list(expand_tools(chunk))), 1

    def _index(self, scope, project=None):
        def run():
            try:
                if project:
                    self.store.index_vectors(scope, project)
                else:
                    self.store.index_vectors(scope)
            except Exception:
                with self._state_lock:
                    self._stats[scope]['last_error'] = 'index_failed'

        pool = self.index_pool or getattr(self.store, 'index_pool', None)
        if pool is None:  # Standalone Store users do not own a RuntimeBundle.
            run()
        else:
            pool.submit(copy_context().run, run)

    def stage(self, scope, rows, *, _expected_generation=None):
        """Publish each validated batch atomically, never skip over deferred rows."""
        store = self.store
        staged = 0
        try:
            with store.lock:
                snapshot = self._snapshot(scope)
                if _expected_generation is not None and snapshot[0] != _expected_generation:
                    return
                covered = self.staged_prefix(scope, snapshot[-1], rows)
            remaining = [r for r in rows if r['_tag'] > covered]
            while remaining:
                chunk = next(_chunks(remaining, snapshot[-1], self.stage_tokens))
                result, fallback = self._summarize_with_origin(scope, chunk, allow_tail=True)
                chapters = [(chunk, result)] if fallback else result.chapters
                with store.lock, store.db:
                    if not store.db.in_transaction:
                        store.db.execute('BEGIN IMMEDIATE')
                    if self._snapshot(scope) != snapshot or (not fallback and result.project != snapshot[-2]):
                        break
                    # A racing writer or an older, non-contiguous staged suffix
                    # must never be overwritten by a stale summarization result.
                    if store.db.execute('''SELECT 1 FROM compartments WHERE scope_key=?
                            AND start_tag<=? AND end_tag>=? LIMIT 1''',
                            (scope, chapters[-1][0][-1]['_tag'], chunk[0]['_tag'])).fetchone():
                        break
                    for part, summary in chapters:
                        self._insert(scope, part, summary, is_fallback=fallback)
                    snapshot = self._snapshot(scope)
                staged += len(chapters)
                if len(chunk) == len(remaining):
                    break  # Never re-submit a lone unfinished suffix.
                remaining = remaining[sum(len(part) for part, _ in chapters):]
        except Exception:
            with self._state_lock:
                self._stats[scope]['last_error'] = 'stage_failed'
            raise
        finally:
            if staged:
                with self._state_lock:
                    self._stats[scope]['staged'] += staged
                self._index(scope)

    def upgrade_fallbacks(self, scope, *, _expected_generation=None, max_chapters=16):
        """Replace complete archived ranges only. Never edit frozen cache slots."""
        if not self._enabled:
            return 0
        store = self.store
        with store.lock:
            gen = self._generations.get(scope, 0)
            if _expected_generation is not None and gen != _expected_generation:
                return 0
            project = self._project(scope)
            targets = store.db.execute('''SELECT id,start_tag,end_tag FROM compartments
                WHERE scope_key=? AND status='materialized' AND is_fallback=1
                ORDER BY start_tag LIMIT ?''', (scope, max_chapters)).fetchall()
        upgraded = 0
        for cid, lo, hi in targets:
            with store.lock:
                if self._generations.get(scope, 0) != gen or project != self._project(scope):
                    break
                try:
                    rows = original_rows(store, scope, lo, hi)
                except LookupError:
                    continue
            parts = []
            for chunk in _chunks(rows, 0, self.stage_tokens):
                batch, fallback = self._summarize_with_origin(scope, chunk)
                if fallback or batch.project != project:
                    break
                parts.extend(batch.chapters)
            else:
                with store.lock, store.db:
                    if self._generations.get(scope, 0) != gen or project != self._project(scope):
                        break
                    claimed = store.db.execute('''UPDATE compartments SET is_fallback=0
                        WHERE id=? AND scope_key=? AND start_tag=? AND end_tag=?
                        AND status='materialized' AND is_fallback=1''', (cid, scope, lo, hi))
                    if claimed.rowcount:
                        self._publish(scope, Batch(parts, project=project), replace_id=cid)
                        upgraded += 1
        if upgraded:
            with self._state_lock:
                self._upgraded_scopes.add(scope)
            self._index(scope, project)
        return upgraded

    def render(self, scope, budget=None, *, context_length=128000, threshold_percent=0.65,
               pressure=1.0, fold_tag=None):
        if budget is None:
            budget = adaptive_history_budget(context_length)
        return render_history(self.store, scope, budget, fold_tag=fold_tag)
