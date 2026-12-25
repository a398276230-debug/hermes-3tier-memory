"""Cache-busting publication and archive boundaries. Caller holds the store transaction."""
from . import tools
from .history_render import adaptive_history_budget
from .store import dump, tokens


def _render_history(self, scope, *, pressure=1.0):
    # Keep the live pressure as telemetry only. The renderer computes its own
    # pressure from historical tiers; a large tool response cannot age a chapter.
    budget = self.config['compaction'].get('history_budget_tokens') or adaptive_history_budget(self._effective_window())
    return self.historian.render(scope, budget=budget, pressure=pressure / max(.01, self.threshold_percent))

def _commit_page(self, rows, cut, now, reset=None, *, current_tokens=None):
    store, scope, sid = self.store, self.scope, self.session_id
    db = store.db
    meta = store.meta(scope)
    top = rows[cut - 1]['_tag'] if cut else meta['materialized_up_to_tag']
    covered_ids = sorted({
        mid for row in rows[:cut]
        for mid in (row['_db_id'], *(row.get('_absorbed_row_ids') or ()))
        if isinstance(mid, int) and not isinstance(mid, bool) and mid > 0
    })
    cutoff = max([meta['materialized_up_to_db_id'], *covered_ids])
    if cut and store.backend:
        # A filtered request can omit intermediate DB rows. Never advance the
        # watermark past a row that the historian has not actually covered.
        # Host live-history repair folds consecutive rows into one survivor
        # (``_absorbed_row_ids``); those DB rows are covered by the survivor's tag.
        actual, following = store.backend.boundary(sid, cutoff)
        if covered_ids != actual or following not in (None, 'user'):
            raise ValueError('incomplete or unsafe state archive boundary')
    tail_rows = rows[cut:]
    protected_tags = (
        frozenset()
        if (reset or self.flush_requested)
        else tools.compute_protected_tool_tags(tail_rows, tail_budget_tokens=self._tail_tokens)
    )
    stubs = tools.prepare_stubs(store, scope, now, protected_tags=protected_tags)
    if not reset:
        auto_stubs = tools.auto_reclaim_housekeeping(
            store, scope, tail_rows, now, protected_tags=protected_tags,
        )
        if self.config['auto_reclaim']:
            from .reclaim import apply
            auto_stubs.extend(apply(store, scope, tail_rows, self._effective_window(), now,
                                    tail_budget_tokens=self._tail_tokens))
        if auto_stubs:
            existing_mids = {mid for mid, _ in stubs}
            stubs.extend((mid, st) for mid, st in auto_stubs if mid not in existing_mids)
    if cut:
        self.historian.fill(scope, rows[:cut])
        db.execute("UPDATE compartments SET status='materialized' WHERE scope_key=? AND end_tag<=?", (scope, top))
        promote_facts = self.historian_promote_facts and self.historian.promote_facts
        if self.memory_enabled and promote_facts:
            from .facts import promote_pending
            promote_pending(
                store, scope, self.dream_project(), now,
                memory_enabled=self.memory_enabled, promote_facts=promote_facts,
            )
        db.execute("UPDATE tags SET status='archived' WHERE scope_key=? AND tag_number<=?", (scope, top))
        db.execute('''UPDATE session_meta SET materialized_up_to_tag=?, materialized_up_to_db_id=?,
                    view_floor_tag=?, note_trigger_pending=1 WHERE scope_key=?''', (top, cutoff, top + 1, scope))
        self.compression_count += 1
    if reset:
        floor = top + 1 if reset == 'hard' else meta['history_floor_tag']
        db.execute(
            '''UPDATE session_meta SET fold_tag=?, history_floor_tag=?,
               note_epoch=coalesce(note_epoch, 0) + 1,
               last_note_nudge_at=NULL, last_note_nudge_tag=NULL, note_trigger_pending=0,
               last_served_at=NULL WHERE scope_key=?''',
            (top, floor, scope),
        )
    measured = self.last_prompt_tokens if current_tokens is None else current_tokens
    emergency = measured >= self._effective_window() * self.thresholds['emergency']
    if not (cut or stubs or reset or self.flush_requested or emergency):
        return {}
    frozen = sum(tokens(meta[k]) for k in ('frozen_system', 'frozen_tools', 'frozen_memory',
                                         'frozen_session_history') if meta[k])
    pressure = max(measured, frozen + sum(r['_cost'] for r in rows)) / self._effective_window()
    db.execute('UPDATE session_meta SET frozen_session_history=?,last_served_at=NULL WHERE scope_key=?',
               (self._render_history(scope, pressure=pressure), scope))
    if cut or stubs:
        db.executemany('INSERT OR REPLACE INTO tool_markers VALUES(?,?)', stubs)
        db.execute('INSERT INTO outbox VALUES(?,?,?)', (sid, cutoff, dump(stubs)))
    return dict(stubs)
