from .tool_schema import schema, build_schemas, SCHEMAS, PROJECT_SCHEMAS, LIGHT_PARAM_DESCRIPTIONS, LIGHT_TOOL_DESCRIPTIONS
import json
import time

from . import prompt
from .memory_board import project_block as project_block
from .store import dump, stub, tokens
from .facts import unsafe_fact
from .schema import norm_hash
from .tool_args import coerce_tag_int, parse_tag_spec, unwrap_tool_args
from .notes import note
from .note_nudger import NOTE_NUDGE_COOLDOWN_S, maybe_note_nudge, _extract_call_names, _tool_name_for_row
from .tool_protection import PROTECTED_MID_LOOP_RECENT_TOOLS, compute_protected_tool_tags

from .archive_reader import expand, CTX_EXPAND_TOKEN_BUDGET, CTX_EXPAND_RANGE_VERBOSE_PREVIEW_CHARS
HOUSEKEEPING_RECLAIM_TOOLS = frozenset({'ctx_reduce', 'ctx_note', 'ctx_memory'})


def _content(value):
    if not isinstance(value, str) or not 0 < len(value.strip()) <= 4096:
        raise ValueError('content must be 1 to 4096 characters')
    return value.strip()


def memory(store, scope, action, id=None, content=None, category=None, importance=None):
    db, now = store.db, time.time()
    with db:
        if action == 'list':
            return [dict(r) for r in db.execute("""SELECT id,content,category,importance FROM memories
                WHERE scope_key=? AND status='active' ORDER BY importance DESC,updated_at DESC LIMIT 100""", (scope,))]
        if action == 'get' and type(id) is int:
            row = db.execute(
                'SELECT id,content,category,importance,status,updated_at FROM memories WHERE scope_key=? AND id=?',
                (scope, id),
            ).fetchone()
            if not row:
                raise LookupError(f'memory #{id} not found')
            return dict(row)
        if action == 'write':
            imp = 0.5 if importance is None else importance
            if isinstance(imp, bool) or not isinstance(imp, (float, int)) or not 0 <= imp <= 1:
                raise ValueError('importance must be between 0 and 1')
            cat = _content(category or 'fact')[:80]
            text = _content(content)
            if unsafe_fact(text) or unsafe_fact(cat):
                raise ValueError('memory content contains protected or unsafe text')
            key = norm_hash(text)
            existing = db.execute(
                "SELECT id FROM memories WHERE scope_key=? AND norm_hash=? AND status='active' LIMIT 1",
                (scope, key),
            ).fetchone()
            if existing:
                return {'id': existing[0], 'duplicate': True}
            cur = db.execute('''INSERT INTO memories(scope_key,content,category,importance,norm_hash,created_at,updated_at)
                              VALUES(?,?,?,?,?,?,?)''', (scope, text, cat, float(imp), key, now, now))
            return {'id': cur.lastrowid}
        if action == 'update' and type(id) is int:
            row = db.execute(
                "SELECT id,content,category,importance FROM memories WHERE scope_key=? AND id=? AND status='active'",
                (scope, id),
            ).fetchone()
            if not row:
                return {'updated': 0}
            new_text = _content(content) if content is not None else row['content']
            new_cat = _content(category)[:80] if category is not None else row['category']
            if unsafe_fact(new_text) or unsafe_fact(new_cat):
                raise ValueError('memory content contains protected or unsafe text')
            new_imp = row['importance'] if importance is None else importance
            if isinstance(new_imp, bool) or not isinstance(new_imp, (float, int)) or not 0 <= new_imp <= 1:
                raise ValueError('importance must be between 0 and 1')
            content_changed = new_text != row['content']
            count = db.execute(
                """UPDATE memories SET content=?,category=?,importance=?,updated_at=?,norm_hash=?,
                   embedding=CASE WHEN ? THEN NULL ELSE embedding END,
                   model_fingerprint=CASE WHEN ? THEN NULL ELSE model_fingerprint END
                   WHERE scope_key=? AND id=? AND status='active'""",
                (new_text, new_cat, float(new_imp), now, norm_hash(new_text), content_changed, content_changed, scope, id),
            ).rowcount
            return {'id': id, 'updated': count}
        if action in ('delete', 'archive') and type(id) is int:
            new_status = 'deleted' if action == 'delete' else 'archived'
            count = db.execute(
                """UPDATE memories SET status=?,updated_at=?,embedding=NULL,
                   model_fingerprint=NULL WHERE scope_key=? AND id=? AND status='active'""",
                (new_status, now, scope, id),
            ).rowcount
            return {'deleted': count} if action == 'delete' else {'archived': count}
        raise ValueError('expected write, update, get, archive, list or delete with id')


def _queued_reduce_tags(store, scope) -> frozenset[int]:
    return frozenset(
        tag
        for (raw_json,) in store.db.execute(
            "SELECT target_tags_json FROM pending_ops WHERE scope_key=? AND op_type='reduce' AND executed_at IS NULL",
            (scope,),
        )
        for tag in json.loads(raw_json or '[]')
    )


def has_recent_in_turn_reduce(rows) -> bool:
    if not rows:
        return False
    last_user_idx = max((i for i, r in enumerate(rows) if r['role'] == 'user'), default=0)
    call_names = _extract_call_names(rows[last_user_idx:])
    for row in rows[last_user_idx:]:
        if row['role'] == 'tool' and _tool_name_for_row(row, call_names).lower() == 'ctx_reduce':
            return True
    return False


def reclaimable_tool_outputs(store, scope, rows, *, tail_budget_tokens=16000):
    """Return ``[(tag_number, tool_name, token_cost), ...]`` for consumed, active, unstamped tool rows."""
    if not rows or rows[-1]['role'] not in ('user', 'tool'):
        return []
    last_assistant_idx = max((i for i, r in enumerate(rows) if r['role'] == 'assistant'), default=-1)
    if last_assistant_idx <= 0:
        return []
    active_tags = {
        r[0]
        for r in store.db.execute(
            "SELECT tag_number FROM tags WHERE scope_key=? AND tag_number>=? AND role='tool' AND status='active'",
            (scope, rows[0]['_tag']),
        )
    }
    if not active_tags:
        return []
    queued_tags = _queued_reduce_tags(store, scope)
    protected_tags = compute_protected_tool_tags(rows, tail_budget_tokens=tail_budget_tokens)
    call_names = _extract_call_names(rows)

    items = []
    for row in rows[:last_assistant_idx]:
        if row['role'] != 'tool':
            continue
        tag = row['_tag']
        if tag not in active_tags or tag in queued_tags or tag in protected_tags:
            continue
        tool_name = _tool_name_for_row(row, call_names)
        if tool_name.lower() in HOUSEKEEPING_RECLAIM_TOOLS:
            continue
        if len(dump(row.get('content'))) <= len(stub(tag)):
            continue
        items.append((tag, tool_name, int(row['_cost'])))
    return items


def reduce_nudge(store, scope, rows, *, tail_budget_tokens=16000, state=None):
    if not rows or rows[-1]['role'] not in ('user', 'tool'):
        return ''
    items = reclaimable_tool_outputs(store, scope, rows, tail_budget_tokens=tail_budget_tokens)
    tail_tokens = sum(int(row.get('_cost', 0)) for row in rows) or tail_budget_tokens
    queued_tags = _queued_reduce_tags(store, scope)
    in_turn_reduce = has_recent_in_turn_reduce(rows)
    return prompt.decide_channel1_reminder(
        state,
        items,
        tail_tokens=tail_tokens,
        tail_budget_tokens=tail_budget_tokens,
        tail_role=rows[-1]['role'],
        tail_tag=rows[-1].get('_tag'),
        queued_tags=queued_tags,
        has_in_turn_reduce=in_turn_reduce,
    )



def reduce(store, scope, drop_tags=None, reason='', *, drop=None):
    requested = parse_tag_spec(drop_tags) if drop_tags is not None else []
    if drop is not None:
        requested = list(dict.fromkeys([*requested, *parse_tag_spec(drop)]))
    accepted = []
    skipped = {}
    with store.db:
        for tag in dict.fromkeys(requested):
            row = store.db.execute(
                'SELECT role, status FROM tags WHERE scope_key=? AND tag_number=?',
                (scope, tag),
            ).fetchone()
            if not row:
                skipped[tag] = 'unknown'
            elif row['role'] != 'tool':
                skipped[tag] = f"non_tool:{row['role']}"
            elif row['status'] == 'stub':
                skipped[tag] = 'already_reduced'
            elif row['status'] != 'active':
                skipped[tag] = row['status']
            else:
                accepted.append(tag)
        if accepted:
            store.db.execute(
                "INSERT INTO pending_ops VALUES(NULL,?,'reduce',?,?,?,NULL)",
                (scope, dump(accepted), str(reason or ''), time.time()),
            )
    if accepted:
        return {'queued': accepted}
    if skipped:
        return {'queued': [], 'skipped': {str(k): v for k, v in skipped.items()}}
    return {'queued': []}


def _stub_single_tag(store, scope, tag, now, *, tool_name_override=None):
    db = store.db
    row = db.execute(
        "SELECT * FROM tags WHERE scope_key=? AND tag_number=? AND role='tool' AND status='active'",
        (scope, tag),
    ).fetchone()
    if not row:
        return None
    sid, mid = row['session_id'], row['db_message_id']
    try:
        msg = store.body(sid, mid)
    except LookupError:
        return None
    raw = dump(msg.get('content'))
    if len(raw) <= len(stub(tag)):
        return None
    tname = tool_name_override or msg.get('tool_name') or msg.get('name')
    db.execute(
        'INSERT OR IGNORE INTO archived_tool_blobs VALUES(?,?,?,?,?,?)',
        (mid, sid, tag, tname, raw, now),
    )
    db.execute("UPDATE tags SET status='stub', token_count=? WHERE db_message_id=?", (tokens(stub(tag)), mid))
    return (mid, stub(tag))


def prepare_stubs(store, scope, now, *, protected_tags=frozenset()):
    db = store.db
    stubs = []
    protected = frozenset(protected_tags or ())
    for op in db.execute('SELECT * FROM pending_ops WHERE scope_key=? AND executed_at IS NULL', (scope,)).fetchall():
        deferred = []
        for tag in json.loads(op['target_tags_json']):
            if tag in protected:
                row = db.execute(
                    "SELECT 1 FROM tags WHERE scope_key=? AND tag_number=? AND role='tool' AND status='active'",
                    (scope, tag),
                ).fetchone()
                if row:
                    deferred.append(tag)
                    continue
            res = _stub_single_tag(store, scope, tag, now)
            if res is not None:
                stubs.append(res)
        if deferred:
            db.execute('UPDATE pending_ops SET target_tags_json=? WHERE id=?', (dump(deferred), op['id']))
        else:
            db.execute('UPDATE pending_ops SET executed_at=? WHERE id=?', (now, op['id']))
    return stubs


def auto_reclaim_housekeeping(store, scope, rows, now, *, protected_tags=frozenset()):
    """Losslessly stub older consumed ``ctx_*`` management outputs outside the protection window."""
    if not rows:
        return []
    last_assistant_idx = max((i for i, r in enumerate(rows) if r['role'] == 'assistant'), default=-1)
    if last_assistant_idx <= 0:
        return []
    protected = frozenset(protected_tags or ())
    call_names = _extract_call_names(rows)
    # Keep at least the newest management tool result intact if it was in the most recent turn.
    candidates = []
    for row in rows[:last_assistant_idx]:
        if row['role'] != 'tool':
            continue
        tag = row['_tag']
        if tag in protected:
            continue
        tname = _tool_name_for_row(row, call_names).lower()
        if tname in HOUSEKEEPING_RECLAIM_TOOLS:
            candidates.append((tag, tname))
    stubs = []
    for tag, tname in candidates[:-1]:
        res = _stub_single_tag(store, scope, tag, now, tool_name_override=tname)
        if res is not None:
            stubs.append(res)
    return stubs
