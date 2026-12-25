"""Explicit maintenance requests. Only the host compression seam may shorten live history."""
import re

from . import tools
from .dreamer import TASKS
from .store import MARK, dump, tokens


DESCRIPTIONS = {
    'ctx-status': 'Show current session pressure, cache, queue and model backends',
    'ctx-flush': 'Refresh frozen context on the next request',
    'ctx-recomp': 'Rebuild archived chapters from original messages (optional start-end tag range)',
    'ctx-wrapup': 'Queue a page break or use --now when idle; keep at least N messages (default 20)',
    'ctx-dream': 'Queue project maintenance tasks in the background',
    'ctx-embed': 'Show project vector coverage or queue a backfill (status | drain)',
}
_DREAM_USAGE = 'Usage: /ctx-dream [' + '|'.join(('all', *TASKS)) + '] [--force]'

_RANGE_ARG_RE = re.compile(rf'^\s*(?:{MARK})?(\d+)(?:{MARK})?\s*(?:-|\.\.|:)\s*(?:{MARK})?(\d+)(?:{MARK})?\s*$')


def status(engine):
    store, scope = engine.store, engine.scope
    with store.lock:
        meta = store.meta(scope)
        live = store.db.execute('''SELECT coalesce(sum(token_count),0) FROM tags
            WHERE scope_key=? AND tag_number>=?''', (scope, meta['view_floor_tag'])).fetchone()[0]
        frozen = sum(tokens(meta[k]) for k in ('frozen_system', 'frozen_session_history', 'frozen_memory', 'frozen_tools') if meta[k])
        used = max(live + frozen, engine.last_prompt_tokens)
        served = meta['last_served_at']
        hot = served is not None and engine.clock() - served < engine.cache_ttl
        chapters = dict(store.db.execute('SELECT status,count(*) FROM compartments WHERE scope_key=? GROUP BY status', (scope,)))
        fallbacks = store.db.execute(
            "SELECT count(*) FROM compartments WHERE scope_key=? AND status='materialized' AND coalesce(is_fallback,0)=1",
            (scope,),
        ).fetchone()[0]
        pending = store.db.execute('SELECT count(*) FROM pending_ops WHERE scope_key=? AND executed_at IS NULL', (scope,)).fetchone()[0]
    result = dict(session_id=engine.session_id, tokens=used, live_tokens=live, frozen_tokens=frozen,
                  context_length=engine.context_length, pressure=used / engine.context_length,
                  execute_threshold_percentage=engine.execute_threshold_percentage,
                  execute_threshold_tokens=engine.execute_threshold_tokens,
                  threshold_tokens=engine.threshold_tokens,
                  thresholds=engine.thresholds, cache='hot' if hot else 'cold', cache_ttl=engine.cache_ttl,
                  pending_ops=pending, flush_requested=engine.flush_requested, messages_to_keep=engine._usage.keep,
                  chapters=sum(chapters.values()), staged=chapters.get('staged', 0),
                  fallback_chapters=fallbacks,
                  last_dreamed_tag=meta['last_dreamed_tag'],
                  memory_enabled=engine.memory_enabled)
    project = engine.dream_project()
    result.update(scheduler=engine.runtime.scheduler.status(project))
    for name, state in [('historian', engine.historian.status(scope)), ('dreamer', engine.dreamer.status(project)),
                        ('embedding', store.embeddings.status())]:
        cfg = engine.config[name]
        result[name] = {key: cfg[key] for key in ('enabled', 'promote_facts', 'model', 'provider', 'dimensions', 'timeout_s') if key in cfg} | state
        if name == 'embedding':
            from .usage import usage_status
            usage_fn = getattr(store.embeddings, 'usage_status', None)
            result[name]['usage'] = usage_fn() if callable(usage_fn) else usage_status(cfg)
        else:
            online = cfg['enabled'] and cfg['model'] and cfg['base_url']
            result[name]['backend'] = 'openai-compatible' if online else ('extractive' if name == 'historian' else 'skip')
    return dump(result)


def _parse_recomp_range(args: str) -> tuple[int, int] | None:
    if not args:
        return None
    m = _RANGE_ARG_RE.match(args)
    if not m:
        raise ValueError('Usage: /ctx-recomp [start-end]')
    lo, hi = int(m.group(1)), int(m.group(2))
    if lo < 1 or hi < lo:
        raise ValueError('Usage: /ctx-recomp [start-end]')
    return lo, hi


def rebuild(engine, args=''):
    from contextvars import copy_context
    from .historian import _chunks
    tag_range = _parse_recomp_range(args)
    store, scope = engine.store, engine.scope
    stage_limit = engine.historian.stage_tokens
    with store.lock:
        meta = store.meta(scope)
        top = meta['materialized_up_to_tag']
        if not top:
            return 'pimc: no archived messages'
        if tag_range is None:
            lo_bound, hi_bound = 1, top
            overlapping_ids = None
        else:
            req_lo, req_hi = tag_range
            if req_lo > top:
                return 'pimc: range outside archived messages'
            overlap = store.db.execute(
                '''SELECT id, start_tag, end_tag FROM compartments
                   WHERE scope_key=? AND status='materialized' AND end_tag>=? AND start_tag<=?
                   ORDER BY start_tag''',
                (scope, req_lo, min(req_hi, top)),
            ).fetchall()
            if overlap:
                lo_bound = min(r['start_tag'] for r in overlap)
                hi_bound = max(r['end_tag'] for r in overlap)
                overlapping_ids = [r['id'] for r in overlap]
            else:
                lo_bound, hi_bound = req_lo, min(req_hi, top)
                overlapping_ids = []

        # Materialize every source before deleting any derived chapter. Recover the original tool blobs too.
        rows = []
        for tag, cost, mid, created in store.db.execute(
            '''SELECT tag_number,token_count,db_message_id,created_at
               FROM tags WHERE scope_key=? AND tag_number BETWEEN ? AND ? ORDER BY tag_number''',
            (scope, lo_bound, hi_bound),
        ):
            original, = tools.expand(store, scope, tag=tag, verbose=True, single_budget=None)
            rows.append(dict(original, _tag=tag, _cost=cost, _db_id=mid, _created_at=created))
        if not rows or (tag_range is None and rows[-1]['_tag'] != top):
            raise LookupError('incomplete archive')
        if not engine.historian._enabled:
            with store.db:
                if overlapping_ids is None:
                    store.db.execute('DELETE FROM compartments WHERE scope_key=?', (scope,))
                    engine.historian.rebuild(scope, rows)
                    store.db.execute("UPDATE compartments SET status='materialized' WHERE scope_key=?", (scope,))
                else:
                    engine.historian.invalidate(scope)
                    for cid in overlapping_ids:
                        store.db.execute('DELETE FROM compartments WHERE id=?', (cid,))
                    for chunk in _chunks(rows, 0, stage_limit):
                        summary, is_fb = engine.historian._summarize_with_origin(scope, chunk)
                        engine.historian._insert(scope, chunk, summary, is_fallback=is_fb)
                    store.db.execute(
                        "UPDATE compartments SET status='materialized' WHERE scope_key=? AND end_tag<=?",
                        (scope, top),
                    )
                # A manual rebuild is an explicit cache break, not a background prefix edit.
                store.db.execute('UPDATE session_meta SET frozen_session_history=NULL,last_served_at=NULL WHERE scope_key=?', (scope,))
            engine.queue_vectors()
            return f'pimc: rebuilt {len(rows)} archived messages'
        engine.historian.invalidate(scope)

    chunks = list(_chunks(rows, 0, stage_limit))
    timeout = max(30.0, float(engine.config['historian'].get('timeout_s', 30.0)) * max(1, len(chunks)))
    chapters = engine.historian.pool.submit(
        copy_context().run,
        lambda: [(chunk, *engine.historian._summarize_with_origin(scope, chunk)) for chunk in chunks],
    ).result(timeout=timeout)

    with store.lock, store.db:
        if store.meta(scope)['materialized_up_to_tag'] != top:
            raise ValueError('archive watermark moved during rebuild')
        engine.historian.invalidate(scope)
        if overlapping_ids is None:
            store.db.execute('DELETE FROM compartments WHERE scope_key=?', (scope,))
        else:
            for cid in overlapping_ids:
                store.db.execute('DELETE FROM compartments WHERE id=?', (cid,))
        for chunk, summary, is_fb in chapters:
            engine.historian._insert(scope, chunk, summary, is_fallback=is_fb)
        store.db.execute("UPDATE compartments SET status='materialized' WHERE scope_key=? AND end_tag<=?", (scope, top))
        store.db.execute('UPDATE session_meta SET frozen_session_history=NULL,last_served_at=NULL WHERE scope_key=?', (scope,))
    engine.queue_vectors()
    return f'pimc: rebuilt {len(rows)} archived messages'


def _wrap_now(engine, keep_n, publish_history):
    try:
        from agent.context_reset import session_maintenance
    except ImportError:
        return 'pimc: immediate wrapup unavailable without host leases'
    db, sid = engine.session_db, engine.session_id
    if db is None or getattr(db, 'read_only', False):
        return 'pimc: immediate wrapup requires writable session persistence'
    try:
        with session_maintenance(db, sid, 'wrapup'), engine.store.lock:
            engine.store.replay(sid)
            active = engine.store.backend.list_active(sid)
            if not active:
                return 'pimc: no active messages'
            previous = engine._usage.keep
            engine._usage.keep = keep_n
            try:
                kept = engine.compress(active)
            except Exception:
                engine._usage.keep = previous
                raise
            engine.last_prompt_tokens = 0
            if publish_history is not None:
                publish_history(kept)
            return f'pimc: compacted immediately (kept {len(kept)} messages)'
    except BlockingIOError:
        return 'pimc: session busy; retry when idle'


def dispatch(engine, name, args, *, publish_history=None):
    try:
        engine._prepare_turn()
    except PermissionError as exc:
        if exc.errno is not None:
            raise
        return dump({'error': 'project authority unavailable'})
    args = args.strip()
    if name == 'ctx-status':
        return status(engine)
    if name == 'ctx-embed':
        from . import embed_drain
        if args not in ('', 'status', 'drain'):
            return 'Usage: /ctx-embed [status|drain]'
        if not engine.memory_enabled:
            return dump({'error': 'project memory disabled'})
        try:
            return dump(embed_drain.drain(engine) if args == 'drain' else embed_drain.status(engine))
        except PermissionError:
            return dump({'error': 'project authority unavailable'})
    if name == 'ctx-dream':
        if not engine.memory_enabled or not engine.config['dreamer']['enabled']:
            return 'pimc: dreaming disabled'
        parts = args.split()
        force = False
        if '--force' in parts:
            force = True
            parts.remove('--force')
        if len(parts) > 1:
            return _DREAM_USAGE
        task = parts[0] if parts else 'consolidate'
        if task == 'classify':
            task = 'classify-memories'
        if task != 'all' and task not in TASKS:
            return _DREAM_USAGE
        project = engine.dream_project()
        tasks = TASKS if task == 'all' else (task,)
        for selected in tasks:
            if selected == 'consolidate' and not force:
                engine.dreamer.schedule(engine.scope, project, incremental=False)
            else:
                engine.dreamer.schedule_task(selected, project, source=engine.scope, force=force, manual=True)
        engine.queue_vectors(project=project)
        return 'pimc: dream queued' if len(tasks) == 1 else f'pimc: queued {len(tasks)} dream tasks'
    if name == 'ctx-recomp':
        if args and not _RANGE_ARG_RE.match(args):
            return 'Usage: /ctx-recomp [start-end]'
        try:
            return rebuild(engine, args)
        except (LookupError, ValueError):
            return 'pimc: original messages unavailable; archive unchanged'
    if name == 'ctx-wrapup':
        parts = args.split()
        immediate = False
        if parts and parts[0] == '--now':
            immediate = True
            parts = parts[1:]
        if len(parts) > 1 or (parts and (not parts[0].isascii() or not parts[0].isdecimal() or len(parts[0]) > 9)):
            return 'Usage: /ctx-wrapup [--now] [messages_to_keep]'
        keep_n = int(parts[0]) if parts else 20
        if immediate:
            return _wrap_now(engine, keep_n, publish_history)
        with engine.store.lock:
            engine._usage.keep = keep_n
            return engine.request_flush()
    return engine.request_flush()
