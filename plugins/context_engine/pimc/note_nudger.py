"""Only real user-turn boundaries can surface a note; no elapsed-time polling nudges."""
import json
from html import escape

from .message_parts import tool_calls
from .note_conditions import matches

NOTE_NUDGE_COOLDOWN_S = 900
_RESUME_GAP = 1800


def _extract_call_names(rows):
    return {str(call['id']): str(call['name']) for row in rows if row['role'] == 'assistant'
            for call in tool_calls(row) if call.get('id') and call.get('name')}


def _tool_name_for_row(row, call_names):
    result = row.get('name') or row.get('tool_name') or call_names.get(str(row.get('tool_call_id') or ''))
    return str(result or 'tool')


def _visible_read(rows, shown, floor):
    names = _extract_call_names(rows)
    for row in reversed(rows[-8:]):
        if row['role'] != 'tool' or row['_tag'] <= floor or _tool_name_for_row(row, names).lower() != 'ctx_note':
            continue
        body = row.get('content')
        try:
            result = json.loads(body) if isinstance(body, str) else body
        except (ValueError, RecursionError):
            continue
        if isinstance(result, list):
            seen = {(n.get('id'), n.get('content')) for n in result
                    if isinstance(n, dict) and isinstance(n.get('content'), str) and type(n.get('id')) is int
                    and n.get('state') != 'pending'}
            if all((key, content) in seen for key, content, _ in shown):
                return True
    return False


def _eligible(db, scope):
    return db.execute('''SELECT n.id,n.content,c.ready_at FROM notes n
        LEFT JOIN note_conditions c ON n.id=c.note_id
        WHERE n.scope_key=? AND n.status='active' AND (c.note_id IS NULL OR c.ready_at IS NOT NULL)
        ORDER BY (c.ready_at IS NOT NULL AND c.surfaced_at IS NULL) DESC,
                 c.ready_at IS NOT NULL DESC, n.updated_at DESC, n.id DESC LIMIT 3''', (scope,)).fetchall()


def _render(shown):
    lines = [f'#{key}: {escape(text[:160], quote=False)}' for key, text, _ in shown]
    return '<note-nudge>\n' + '\n'.join(lines) + '\n</note-nudge>' if lines else ''


def _replay(db, scope, shown_ids):
    # Re-read live notes, not cached prose: dismissals and changed predicates still apply.
    rows = db.execute('''SELECT n.id,n.content,c.ready_at FROM json_each(?) j
        JOIN notes n ON n.id=j.value LEFT JOIN note_conditions c ON c.note_id=n.id
        WHERE n.scope_key=? AND n.status='active' AND (c.note_id IS NULL OR c.ready_at IS NOT NULL)
        ORDER BY j.key LIMIT 3''', (shown_ids, scope))
    return _render(rows)


def _check(db, scope, now, content, workspace):
    pending = db.execute('''SELECT c.note_id,c.predicate FROM note_conditions c
        JOIN notes n ON c.note_id=n.id WHERE n.scope_key=? AND n.status='active' AND c.ready_at IS NULL''',
        (scope,)).fetchall()
    for key, predicate in pending:
        try:
            if matches(json.loads(predicate), now, content, workspace):
                db.execute('UPDATE note_conditions SET ready_at=? WHERE note_id=? AND ready_at IS NULL', (now, key))
        except (TypeError, ValueError, KeyError, OSError, RecursionError):
            continue  # malformed or unavailable evidence must not count as a match


def maybe_note_nudge(store, scope, note_scope, rows, now, *, workspace=None):
    if not rows or rows[-1]['role'] != 'user':
        return ''
    current = rows[-1]['_tag']
    meta = store.meta(scope)
    last, tag = meta['last_note_nudge_at'], meta['last_note_nudge_tag']
    with store.db as db:
        prev = db.execute('SELECT user_tag,user_at,shown_ids FROM note_boundaries WHERE note_scope=?', (note_scope,)).fetchone()
        if prev and prev[0] == current:
            return _replay(db, note_scope, prev[2]) if tag == current else ''
        db.execute('INSERT OR REPLACE INTO note_boundaries(note_scope,user_tag,user_at) VALUES(?,?,?)',
                   (note_scope, current, now))
        resumed = prev is not None and now - prev[1] > _RESUME_GAP
        _check(db, note_scope, now, rows[-1].get('content'), workspace)
        ready = db.execute('''SELECT 1 FROM note_conditions c JOIN notes n ON c.note_id=n.id
            WHERE n.scope_key=? AND n.status='active' AND c.ready_at IS NOT NULL AND c.surfaced_at IS NULL LIMIT 1''',
            (note_scope,)).fetchone()
        if not (ready or resumed or meta['note_trigger_pending']):
            return ''
        if last is not None and now - last < NOTE_NUDGE_COOLDOWN_S:
            return ''  # leave pending until the next eligible user turn
        db.execute('UPDATE session_meta SET note_trigger_pending=0 WHERE scope_key=?', (scope,))
        shown = _eligible(db, note_scope)
        if not shown:
            return ''
        suppressed = _visible_read(rows, shown, abs(tag or 0))
        db.executemany('UPDATE note_conditions SET surfaced_at=? WHERE note_id=? AND surfaced_at IS NULL',
                       [(now, key) for key, _, at in shown if at is not None])
        db.execute('UPDATE session_meta SET last_note_nudge_at=?,last_note_nudge_tag=? WHERE scope_key=?',
                   (now, -current if suppressed else current, scope))
        if suppressed:
            return ''
        db.execute('UPDATE note_boundaries SET shown_ids=? WHERE note_scope=?',
                   (json.dumps([r[0] for r in shown]), note_scope))
        return _render(shown)
