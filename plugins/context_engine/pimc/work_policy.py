"""Read-only cold work admission and speculative stage submission."""
import json

from . import tools


def cold_work(engine, count, pressure):
    store, scope = engine.store, engine.scope
    if count > engine._max_tail_messages or (store.backend and
            store.backend.count_active(engine.session_id) > engine._max_tail_messages):
        return True
    meta = store.meta(scope)
    rows = [dict(role=r[0], _tag=r[1], _cost=r[2], _db_id=r[3]) for r in store.db.execute('''
        SELECT role,tag_number,token_count,db_message_id FROM tags WHERE scope_key=? AND tag_number>=?
        ORDER BY tag_number''', (scope, meta['view_floor_tag']))]
    cut = engine._tail_cut(rows)
    if cut and (pressure >= engine.thresholds['soft'] or store.db.execute('''SELECT 1 FROM compartments
            WHERE scope_key=? AND status='staged' AND end_tag<=? LIMIT 1''',
            (scope, rows[cut-1]['_tag'])).fetchone()):
        return True
    protected = tools.compute_protected_tool_tags(rows, tail_budget_tokens=engine._tail_tokens)
    candidates = {r['_tag'] for r in rows if r['role'] == 'tool'} - protected
    if not candidates:
        return False
    pending = store.db.execute('SELECT target_tags_json FROM pending_ops WHERE scope_key=? AND executed_at IS NULL',
                               (scope,))
    if any(candidates.intersection(json.loads(r[0])) for r in pending):
        return True
    if not engine.config['auto_reclaim']:
        return False
    from .reclaim import plan
    for row in rows:
        if row['role'] in ('assistant', 'tool'):
            try:
                msg = store.body(engine.session_id, row['_db_id'])
            except (KeyError, LookupError):
                continue
            for key in ('content', 'tool_calls', 'tool_call_id', 'name', 'tool_name'):
                if key in msg:
                    row[key] = msg[key]
    return bool(plan(store, scope, rows, engine._effective_window(), tail_budget_tokens=engine._tail_tokens))


def prepare_during_tools(engine, rows):
    if not rows or rows[-1]['role'] != 'tool' or not engine.historian._enabled:
        return
    eligible = rows[:engine._tail_cut(rows)]
    if not eligible or any(row['_db_id'] <= 0 for row in eligible):
        return
    with engine.store.lock:
        covered = engine.store.db.execute('SELECT max(end_tag) FROM compartments WHERE scope_key=?',
                                          (engine.scope,)).fetchone()[0] or 0
    if sum(row['_cost'] for row in eligible if row['_tag'] > covered) >= engine._stage_tokens:
        engine.historian.schedule(engine.scope, eligible)
