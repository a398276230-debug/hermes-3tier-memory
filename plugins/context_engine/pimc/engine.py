import time
from copy import copy
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock

try:
    from agent.context_engine import ContextEngine
except ModuleNotFoundError as exc:
    if exc.name not in ('agent', 'agent.context_engine'):
        raise
    ContextEngine = object

from . import prompt, tools
from .actor_binding import ActorBinding
from .engine_config import EngineConfigMixin
from .engine_lifecycle import EngineLifecycleMixin
from .engine_maintenance import EngineMaintenanceMixin
from .engine_state import EngineStateMixin
from .prompt import Channel1NudgeState
from .store import dump
from .wire import (AssistantPrefixFilter, clean_message, safe_cut_index, safe_cutoff_db_id,
                   strip_imitated_tags, tail_cut)
from . import context_view, pagination, tool_dispatch, usage_state

_MAX_CACHED_SESSIONS = 512


@dataclass
class SessionUsage:
    prompt: int = 0
    completion: int = 0
    total: int = 0
    flush: bool = False
    keep: int | None = None
    vector_job: object = None
    compressions: int = 0
    deferred_noop_state: tuple[int, int, int] | None = None
    nudge_state: Channel1NudgeState = field(default_factory=Channel1NudgeState)


def usage_field(name):
    return property(lambda self: getattr(self._usage, name),
                    lambda self, value: setattr(self._usage, name, value))


class PiMagicContextEngine(EngineConfigMixin, EngineLifecycleMixin, EngineMaintenanceMixin, EngineStateMixin, ActorBinding, ContextEngine):
    manages_own_persistence = True
    freezes_tools = True
    last_prompt_tokens = usage_field('prompt')
    last_completion_tokens = usage_field('completion')
    last_total_tokens = usage_field('total')
    compression_count = usage_field('compressions')
    flush_requested = usage_field('flush')
    name = 'pimc'
    supports_in_place_reset = True
    threshold_percent = .65
    protect_last_n = 12
    protect_first_n = 0

    def __init__(self, db_path=None, state_path=None, *, session_db=None, persistence=None, session_id='local', scope_key=None,
                 cache_ttl=None, context_length=128000, registry=None, clock=time.time, config=None,
                 historian=None, dreamer=None, embedding=None, memory=None, execute_threshold_percentage=None,
                 execute_threshold_tokens=None, prompt_surface=None, compaction=None):
        self._overrides = dict(config or {})
        for key, value in dict(cache_ttl=cache_ttl, historian=historian, dreamer=dreamer,
                               embedding=embedding, memory=memory,
                               execute_threshold_percentage=execute_threshold_percentage,
                               execute_threshold_tokens=execute_threshold_tokens,
                               prompt_surface=prompt_surface,
                               compaction=compaction).items():
            if value is not None:
                self._overrides[key] = value
        self.model = self.provider = ''
        self.platform = None
        self.conversation_id = None
        self._is_clone = False
        self._hermes_home = None
        self._configure()
        self.db_path, self.state_path = db_path, state_path
        self.session_id, self.scope = session_id, scope_key or session_id
        self._project = scope_key or self.config['memory']['scope_key']
        self._actor_scope = None
        self._private = False
        self.clock, self.registry = clock, registry
        self.store = None
        self.session_db = persistence if persistence is not None else session_db
        self._lock, self._resources, self._sessions = RLock(), {}, {}
        self._usage = SessionUsage()
        self.update_model('', context_length)

    assistant_stream_filter = AssistantPrefixFilter

    @staticmethod
    def sanitize_assistant_text(text: str) -> str:
        return strip_imitated_tags(text)

    def _tail_cut(self, rows):
        return tail_cut(rows, min_rows=self.protect_last_n, max_rows=self._max_tail_messages,
                        tail_tokens=self._tail_tokens)

    def __deepcopy__(self, memo):
        # Hermes clones the registered template per agent. Share the pool and
        # session counters, while keeping the selected scope and budget local.
        clone = copy(self)
        clone.store = None
        clone._template = False
        clone._is_clone = True
        clone._actor_scope = None
        clone._usage = SessionUsage()
        return clone

    def _prune_sessions_cache(self, current_key):
        if len(self._sessions) <= _MAX_CACHED_SESSIONS:
            return
        overflow = len(self._sessions) - _MAX_CACHED_SESSIONS
        for key in tuple(self._sessions.keys()):
            if overflow <= 0:
                break
            if key == current_key:
                continue
            usage = self._sessions[key]
            job = getattr(usage, 'vector_job', None)
            if (job is None or job.done()) and not usage.flush and usage.keep is None:
                self._sessions.pop(key, None)
                overflow -= 1

    def update_model(self, model, context_length, base_url='', api_key='', provider='', api_mode=''):
        self._template = False
        self.model = model or ''
        self.provider = provider or ''
        self.context_length = context_length or 128000
        self._apply_cache_ttl()
        self._apply_thresholds()

    def update_from_response(self, usage):
        self.last_prompt_tokens = usage.get('prompt_tokens', usage.get('input_tokens', 0))
        self.last_completion_tokens = usage.get('completion_tokens', usage.get('output_tokens', 0))
        self.last_total_tokens = usage.get('total_tokens', self.last_prompt_tokens + self.last_completion_tokens)
        if self.store:
            usage_state.save(self)

    @property
    def memory_enabled(self):
        return self.config['memory']['enabled']

    @property
    def prompt_preset(self):
        surface = self.config.get('prompt_surface', 'full')
        if not isinstance(surface, dict):
            return surface if surface in prompt.PROMPT_PRESETS else 'full'
        val = self._lookup_model_map(surface, 'full')
        return val if val in prompt.PROMPT_PRESETS else 'full'

    @property
    def project(self):
        # Permission bits are part of the stable project key, never truncate to a route.
        return self._actor_scope or self._project or self.scope

    @property
    def note_scope(self):
        """Session- and reset-epoch-isolated scope for ``ctx_note`` so notes never leak across sessions or ``/new``."""
        epoch = 0
        if self.store is not None:
            with self.store.lock:
                meta = self.store.meta(self.scope)
                if meta is not None:
                    epoch = int(meta['note_epoch'] or 0)
        return dump(['note', self.session_id, epoch])

    def _load_guidance_override(self) -> str | None:
        opts = self.config.get('prompt_options') or {}
        gpath = opts.get('guidance_override_path')
        if not gpath:
            return None
        try:
            p = Path(gpath)
            if p.is_file():
                return p.read_text(encoding='utf-8-sig')
        except OSError:
            pass
        return None

    def request_flush(self, *args, **kwargs):
        with self.store.lock if self.store else self._lock:
            self.flush_requested = True
            self._usage.deferred_noop_state = None
        return 'pimc: refresh queued'

    _render_history = pagination._render_history
    _commit_page = pagination._commit_page
    select_context = context_view.select_context

    def compress(self, messages, current_tokens=None, focus_topic=None, force=False, memory_context='', **kwargs):
        from .engine_state import noop_anchor

        self._prepare_turn(kwargs.get('turn_actor'))
        store, scope, sid = self.store, self.scope, self.session_id
        system, clean = [], []
        for original in messages:
            msg = clean_message(original)[0]
            (system if msg['role'] in ('system', 'developer') else clean).append(msg)
        with store.lock:
            store.replay(sid)
            was_auto = not (force or self.flush_requested or self._usage.keep is not None)
            with store.db:
                store.prune_orphan_negative_tags(scope, clean)
                now = self.clock()
                rows = store.index(scope, sid, clean, now)
                keep = self._usage.keep
                cut = self._tail_cut(rows) if keep is None else safe_cut_index(rows, len(rows) - keep)
                if store.backend:
                    durable = next((i for i, r in enumerate(rows[:cut]) if r['_db_id'] < 0), cut)
                    cut = safe_cut_index(rows, durable)
                eligible = cut
                if was_auto and self.config['auto_reclaim']:
                    from .reclaim import choose_cut
                    measured = self.last_prompt_tokens if current_tokens is None else current_tokens
                    if measured:
                        measured = max(measured, sum(r['_cost'] for r in rows))
                    cut = choose_cut(store, scope, rows, cut, self._effective_window(), measured,
                                     self.threshold_percent, self.thresholds['emergency'],
                                     tail_budget_tokens=self._tail_tokens)
                stubs = self._commit_page(rows, cut, now, current_tokens=current_tokens)
            store.replay(sid)
            self.flush_requested = False
            self._usage.keep = None
            if eligible and not cut and not stubs:
                self.historian.schedule(scope, rows[:eligible])
            if cut or stubs:
                self.last_prompt_tokens = 0
                self._usage.deferred_noop_state = None
            elif was_auto:
                meta = store.meta(scope)
                self._usage.deferred_noop_state = noop_anchor(store, scope, meta['materialized_up_to_tag'])
            usage_state.save(self)
            if cut:
                self._schedule_consolidation(now)
                if self.store.embeddings.backend not in ('disabled', 'local-hash-fallback'):
                    self.queue_vectors()
            if was_auto and not cut and not stubs:
                return messages
            kept = clean[len(clean) - len(rows) + cut:]
            for msg, row in zip(kept, rows[cut:]):
                if row['_db_id'] in stubs:
                    msg['content'] = stubs[row['_db_id']]
                    msg.pop('api_content', None)
            return system + kept

    def on_turn_complete(self, messages, usage=None, **kwargs):
        self._usage.deferred_noop_state = None
        if usage:
            self.update_from_response(usage)
        self._prepare_turn(kwargs.get('turn_actor'))
        clean = [clean_message(m)[0] for m in messages if m['role'] != 'system']
        now = self.clock()
        with self.store.lock, self.store.db:
            rows = self.store.index(self.scope, self.session_id, clean, now)
            covered = self.store.db.execute(
                "SELECT max(end_tag) FROM compartments WHERE scope_key=? AND status='materialized'",
                (self.scope,),
            ).fetchone()[0] or 0
            eligible = rows[:self._tail_cut(rows)]
            persisted = self.store.backend is None or not any(m['_db_id'] <= 0 for m in eligible)
            if (eligible and persisted
                    and sum(m['_cost'] for m in eligible if m['_tag'] > covered) >= self._stage_tokens):
                self.historian.schedule(self.scope, eligible)
            if self.store.embeddings.backend not in ('disabled', 'local-hash-fallback'):
                self.queue_vectors()
        self._schedule_consolidation(now)

    def on_session_reset(self, session_id=None, mode='fold'):
        if mode not in ('fold', 'hard') or session_id not in (None, self.session_id):
            raise ValueError('invalid reset target')
        self._open()
        store, sid = self.store, self.session_id
        with store.lock:
            store.replay(sid)
            with store.db:
                if store.backend:
                    live = [clean_message(m)[0] for m in store.backend.list_active(sid)]
                    store.prune_orphan_negative_tags(self.scope, live)
                    store.index(self.scope, sid, live, self.clock())
                    store.prune_orphan_negative_tags(self.scope, [])
                rows = [dict(store.body(sid, r['db_message_id']), _tag=r['tag_number'], _cost=r['token_count'],
                             _db_id=r['db_message_id'], _created_at=r['created_at']) for r in store.db.execute(
                    "SELECT * FROM tags WHERE scope_key=? AND status!='archived' ORDER BY tag_number", (self.scope,))]
                self._commit_page(rows, len(rows), self.clock(), mode)
            store.replay(sid)
            self._usage.__dict__.update(vars(SessionUsage()))
            usage_state.save(self)
            if rows and store.embeddings.backend not in ('disabled', 'local-hash-fallback'):
                self.queue_vectors()

    get_tool_schemas = tool_dispatch.get_tool_schemas
    handle_tool_call = tool_dispatch.handle_tool_call
