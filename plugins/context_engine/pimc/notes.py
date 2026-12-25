"""Session/reset-local notes. Predicates are normalized once, not once per turn."""
import json
import time

from .note_conditions import compile_when
from .store import dump

_UNSET = object()


def workspace_for(engine):
    if engine.platform == 'cli' and engine.project == engine._project:
        return engine.store.meta(engine.scope)['workspace_cwd']
    return None


def _content(value):
    if not isinstance(value, str) or not 0 < len(value.strip()) <= 4096:
        raise ValueError('content must be 1 to 4096 characters')
    return value.strip()


def _read(db, scope, ids):
    extra = (' AND n.id IN (' + ','.join('?' for _ in ids) + ')') if ids else ''
    rows = db.execute('''SELECT n.id,n.content,n.updated_at,c.predicate,c.ready_at
        FROM notes n LEFT JOIN note_conditions c ON n.id=c.note_id
        WHERE n.scope_key=? AND n.status='active' ''' + extra + '''
        ORDER BY c.ready_at IS NOT NULL DESC, n.updated_at DESC LIMIT 100''', (scope, *ids))
    for key, body, stamp, raw, ready in rows:
        result = dict(id=key, content=body, updated_at=stamp)
        if raw:
            condition = json.loads(raw)
            condition.pop('root', None)
            result.update(when=condition, state='pending' if ready is None else 'ready')
        yield result


def note(store, scope, action, id=None, content=None, note_ids=None, ids=None, *,
         when=_UNSET, now=None, workspace=None):
    db = store.db
    now = time.time() if now is None else now
    batch = list(dict.fromkeys([*(note_ids or ()), *(ids or ()), *([id] if type(id) is int else [])]))
    if when is not _UNSET and action not in ('write', 'update'):
        raise ValueError('conditions apply to write and update only')
    with db:
        if action == 'read':
            return list(_read(db, scope, batch))
        if action == 'dismiss' and batch:
            marks = ','.join('?' for _ in batch)
            cur = db.execute(f"UPDATE notes SET status='dismissed',updated_at=? WHERE scope_key=? "
                             f"AND id IN ({marks}) AND status='active'", (now, scope, *batch))
            return {'changed': cur.rowcount}
        if action == 'write':
            cur = db.execute('INSERT INTO notes(scope_key,content,created_at,updated_at) VALUES(?,?,?,?)',
                             (scope, _content(content), now, now))
            id = cur.lastrowid
            result = {'id': id}
        elif action == 'update' and type(id) is int:
            cur = db.execute("UPDATE notes SET content=?,updated_at=? WHERE scope_key=? AND id=? AND status='active'",
                             (_content(content), now, scope, id))
            result = {'changed': cur.rowcount}
            if not cur.rowcount:
                return result
        else:
            raise ValueError('expected read, write, update or dismiss with id')
        if when is not _UNSET:
            db.execute('DELETE FROM note_conditions WHERE note_id=?', (id,))
            if when is not None:
                condition = compile_when(when, now, workspace)
                db.execute('INSERT INTO note_conditions(note_id,predicate) VALUES(?,?)', (id, dump(condition)))
        return result
