from .store import tokens
from . import work_policy


def noop_anchor(store, scope, floor):
    durable_max = store.db.execute(
        'SELECT coalesce(max(tag_number), 0) FROM tags WHERE scope_key=? AND db_message_id>0',
        (scope,),
    ).fetchone()[0]
    staged_cnt = store.db.execute(
        "SELECT count(*) FROM compartments WHERE scope_key=? AND status='staged' AND end_tag>?",
        (scope, floor),
    ).fetchone()[0]
    pending_cnt = store.db.execute(
        'SELECT count(*) FROM pending_ops WHERE scope_key=? AND executed_at IS NULL',
        (scope,),
    ).fetchone()[0]
    return (int(durable_max), int(staged_cnt), int(pending_cnt))


class EngineStateMixin:
    def should_compress(self, prompt_tokens=None):
        self._open()
        if self.flush_requested or self._usage.keep is not None:
            return True
        store = self.store
        window = self._effective_window()
        with store.lock:
            meta = store.meta(self.scope)
            cost, count = store.db.execute('''SELECT coalesce(sum(token_count),0), count(*) FROM tags
                WHERE scope_key=? AND tag_number>=?''', (self.scope, meta['view_floor_tag'])).fetchone()
            current = self.last_prompt_tokens if prompt_tokens is None else prompt_tokens
            frozen_tokens = sum(
                tokens(meta[k]) for k in ('frozen_system', 'frozen_tools', 'frozen_memory', 'frozen_session_history')
                if meta[k]
            )
            pressure = max(current, cost + frozen_tokens) / window
            deferred = getattr(self._usage, 'deferred_noop_state', None)
            if deferred is not None:
                if pressure < .88 and noop_anchor(store, self.scope, meta['materialized_up_to_tag']) == deferred:
                    return False
                self._usage.deferred_noop_state = None
            if pressure >= self.threshold_percent:
                return True
            if meta['last_served_at'] is not None and self.clock() - meta['last_served_at'] < self.cache_ttl:
                return False
            if count > self._max_tail_messages or (store.backend and store.backend.count_active(self.session_id) > self._max_tail_messages):
                return True
            return work_policy.cold_work(self, count, pressure)

    def should_compress_info(self, prompt_tokens=None):
        if not self.should_compress(prompt_tokens):
            return False, None
        # Sub-threshold maintenance passes (max_tail_messages, cold_work, flush_requested)
        # are not context-overflow emergencies and must not trigger Hermes overflow warnings.
        if prompt_tokens is not None and prompt_tokens > 0 and prompt_tokens < self.threshold_tokens:
            return False, None
        return True, None
