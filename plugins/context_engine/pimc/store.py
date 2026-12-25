"""Session index. Only the sandbox/dict adapter keeps unpersisted message bodies."""
import json
import sqlite3
import threading
from collections import Counter
from contextvars import ContextVar

from . import host_backends as _host_backends
from .schema import SCHEMA, migrate
from .store_helpers import MARK, decode, dump, embedding, fingerprint as _fingerprint, stub, tokens, words

# Re-export backend helpers and classes at their historical import path. Resolve
# state paths through this module so existing monkeypatches keep taking effect.
_is_session_db_closed = _host_backends._is_session_db_closed
HostStoreAdapter = _host_backends.HostStoreAdapter
HostStateBackend = _host_backends.HostStateBackend
SqliteReadOnlyStateBackend = _host_backends.SqliteReadOnlyStateBackend
SqlitePathStateBackend = _host_backends.SqlitePathStateBackend


def _extract_state_db_path(handle, fallback=None):
    """Resolve the underlying state.db file path without opening it."""
    return _host_backends._extract_state_db_path(handle, fallback)


class Store:
    def __init__(self, db_path=':memory:', state_path=None, session_db=None, *, path=None, embeddings=None):
        from .embeddings import Embeddings
        self.embeddings = embeddings or Embeddings({'provider': 'local'})
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path if path is not None else db_path, check_same_thread=False, timeout=15)
        try:
            self._initialize(state_path, session_db)
        except Exception:
            self.db.close()
            raise

    def _initialize(self, state_path, session_db):
        self.db.row_factory = sqlite3.Row
        self.db.create_function('pimc_terms', 1, lambda text: ' '.join(words(text)))
        # On vulnerable builds even an existing WAL must be changed before writing.
        try:
            from sqlite_support import apply_wal_with_fallback, is_sqlite_wal_reset_vulnerable
        except ImportError:  # standalone or older hosts: conservative rollback journal
            unsafe = True
        else:
            unsafe = is_sqlite_wal_reset_vulnerable()
        if unsafe:
            # Do not stall startup behind another process holding an existing WAL.
            # The schema restores busy_timeout=15000 after a successful switch.
            self.db.execute('PRAGMA busy_timeout=0')
            mode = self.db.execute('PRAGMA journal_mode=DELETE').fetchone()[0].lower()
            if mode not in ('delete', 'memory'):
                raise sqlite3.OperationalError('unsafe WAL active; close other PiMC connections first')
            self.db.execute('PRAGMA synchronous=FULL')
        else:
            apply_wal_with_fallback(self.db, db_label='pimc_context.db')
        migrate(self.db)
        fingerprints = self.db.execute('''SELECT model_fingerprint FROM memories WHERE embedding IS NOT NULL
            UNION SELECT model_fingerprint FROM compartments WHERE p1_embedding IS NOT NULL
            UNION SELECT model_fingerprint FROM message_vectors''')
        self.embeddings.check_fingerprints([r[0] for r in fingerprints if r[0]])
        self.history_pressure = {}
        self.scratch = {}
        self.next_id = min(0, self.db.execute('SELECT min(db_message_id) FROM tags').fetchone()[0] or 0)
        self._state_path = state_path
        self._ro_backend = None
        self._default_backend = None
        self._binding = ContextVar('pimc_backend')
        self.bind_backend(session_db)

    def _ensure_ro_backend(self, session_db=None):
        resolved = _extract_state_db_path(session_db, self._state_path)
        if resolved is None:
            return self._ro_backend
        if self._ro_backend is None or self._ro_backend.path != resolved:
            if self._ro_backend is not None:
                try:
                    self._ro_backend.close()
                except Exception:
                    pass
            try:
                self._ro_backend = SqliteReadOnlyStateBackend(resolved)
            except sqlite3.Error:
                self._ro_backend = None
        return self._ro_backend

    @property
    def backend(self):
        return self._binding.get(self._default_backend)

    @property
    def state(self):
        # Compatibility for offline callers that inspect the connection directly.
        return getattr(self.backend, 'state', None)

    @property
    def columns(self):
        return getattr(self.backend, 'columns', set())

    def bind_backend(self, session_db):
        """Pin the requesting thread/task's host handle across concurrent agent starts."""
        with self.lock:
            ro = self._ensure_ro_backend(session_db)
            backend = self._default_backend
            if session_db is not None:
                if not isinstance(backend, HostStateBackend) or backend.session_db is not session_db:
                    if backend is not None and not isinstance(backend, HostStateBackend):
                        backend.close()
                    backend = HostStateBackend(session_db, ro_fallback=ro)
                else:
                    backend.ro_fallback = ro
            elif isinstance(backend, HostStateBackend):
                # A handle-less clone must not clear a sibling's binding or borrow its write authority.
                self._binding.set(ro or backend.ro_fallback)
                return
            elif backend is None and self._state_path is not None:
                backend = SqlitePathStateBackend(self._state_path)
            self._binding.set(backend)
            self._default_backend = backend

    def close(self):
        with self.lock:
            if self._default_backend is not None:
                self._default_backend.close()
            if self._ro_backend is not None:
                self._ro_backend.close()
                self._ro_backend = None
            self._binding.set(None)
            self._default_backend = None
            self.db.close()

    def bind(self, scope, sid):
        with self.lock, self.db:
            self.db.execute('INSERT OR IGNORE INTO session_meta(scope_key,session_id) VALUES(?,?)', (scope, sid))
            row = self.meta(scope)
            if not row or row['session_id'] != sid:
                raise ValueError('session and scope must have a stable one-to-one mapping')

    def meta(self, scope):
        return self.db.execute('SELECT * FROM session_meta WHERE scope_key=?', (scope,)).fetchone()

    def body(self, sid, mid):
        if mid in self.scratch:
            return self.scratch[mid].copy()
        active_backend = self.backend
        if active_backend is not None and mid > 0:
            try:
                return active_backend.get_message(sid, mid)
            except RuntimeError:
                if self._ro_backend is not None:
                    return self._ro_backend.get_message(sid, mid)
                raise
        if self._ro_backend is not None and mid > 0:
            return self._ro_backend.get_message(sid, mid)
        raise LookupError('message not persisted')

    def prune_orphan_negative_tags(self, scope, messages):
        """Retire abandoned temporary rows without recycling their published numbers."""
        if self.backend is None:
            return
        pending = Counter(_fingerprint(m) for m in messages)
        rows = self.db.execute('''SELECT t.db_message_id, f.fingerprint FROM tags t
            LEFT JOIN transient_tags f USING(db_message_id) WHERE t.scope_key=?
            AND t.db_message_id<0 ORDER BY tag_number''', (scope,)).fetchall()
        for mid, fingerprint in rows:
            if pending[fingerprint]:
                pending[fingerprint] -= 1
            else:
                self.db.execute('DELETE FROM tags WHERE db_message_id=?', (mid,))
                self.scratch.pop(mid, None)

    def index(self, scope, sid, messages, now):
        """Match replayed dict prefixes positionally, never collapse identical adjacent turns."""
        db = self.db
        meta = self.meta(scope)
        last = db.execute('SELECT max(tag_number) FROM tags WHERE scope_key=?', (scope,)).fetchone()[0] or 0
        last = max(
            last,
            (db.execute('SELECT last_tag FROM tag_watermarks WHERE scope_key=?', (scope,)).fetchone() or [0])[0],
            int(meta['materialized_up_to_tag'] or 0),
            int(meta['view_floor_tag'] or 1) - 1,
        )
        from .channels import channel_max
        last = channel_max(db, meta, last)
        cursor = meta['view_floor_tag']
        if cursor > 1 and len(messages) >= last and last >= cursor and not messages[0].get('_db_id'):
            first = db.execute('SELECT db_message_id FROM tags WHERE scope_key=? AND tag_number=1', (scope,)).fetchone()
            if first and self.scratch.get(first[0]) == messages[0]:
                cursor = 1
        result = []
        for msg in messages:
            mid = msg.get('_db_id') or msg.get('_row_id')
            if mid is not None:
                mid = int(mid)
                if mid <= 0:
                    raise ValueError('invalid message id')
            row = db.execute('SELECT * FROM tags WHERE db_message_id=?', (mid,)).fetchone() if mid else None
            if mid and not row and self.backend and self.backend.role_of(sid, mid) != msg['role']:
                raise ValueError('state row identity mismatch')
            if row and row['scope_key'] != scope:
                raise ValueError('cross-session message id')
            if row is None and cursor <= last:
                old = db.execute('''SELECT t.*, f.fingerprint FROM tags t LEFT JOIN transient_tags f USING(db_message_id)
                    WHERE scope_key=? AND tag_number>=? ORDER BY tag_number LIMIT 1''', (scope, cursor)).fetchone()
                if old and old['db_message_id'] < 0 and old['role'] == msg['role']:
                    if old['fingerprint'] == _fingerprint(msg) or old['status'] == 'stub':
                        row = old
                        if mid:
                            db.execute('UPDATE tags SET db_message_id=? WHERE scope_key=? AND tag_number=?', (mid, scope, old['tag_number']))
                            db.execute('DELETE FROM transient_tags WHERE db_message_id=?', (old['db_message_id'],))
                            self.scratch.pop(old['db_message_id'], None)
                            db.execute('UPDATE messages_fts SET rowid=? WHERE rowid=?', (mid, old['db_message_id']))
                            db.execute('UPDATE tool_markers SET db_message_id=? WHERE db_message_id=?',
                                       (mid, old['db_message_id']))
            if row:
                tag = row['tag_number']
                mid = mid or row['db_message_id']
                when, cost = row['created_at'], row['token_count']
            else:
                if not mid:
                    self.next_id -= 1
                    mid = self.next_id
                    db.execute('INSERT INTO transient_tags VALUES(?,?)', (mid, _fingerprint(msg)))
                last += 1
                tag = last
                when = float(msg.get('_created_at') or msg.get('timestamp') or now)
                cost = tokens(msg) + 4
                db.execute('INSERT INTO tags VALUES(?,?,?,?,?,?,?,?,?)',
                           (scope, tag, sid, mid, msg['role'], msg.get('_sender_account'), cost, when, 'active'))
                from .search_text import message_text
                db.execute('INSERT INTO messages_fts(rowid,terms) VALUES(?,pimc_terms(?))',
                           (mid, message_text(msg)))
            cursor = tag + 1
            if tag < meta['view_floor_tag']:
                continue
            if row and row['status'] == 'stub':
                marker = db.execute('SELECT marker FROM tool_markers WHERE db_message_id=?', (mid,)).fetchone()
                msg = dict(msg, content=marker[0] if marker else stub(tag))
            if mid < 0 or self.backend is None:
                self.scratch[mid] = msg.copy()
            result.append(dict(msg, _tag=tag, _db_id=mid, _cost=cost, _created_at=when))
        return result

    def replay(self, sid):
        """Replay committed index intent after a crash between the two DB commits."""
        with self.lock:
            job = self.db.execute('SELECT * FROM outbox WHERE session_id=?', (sid,)).fetchone()
            if not job:
                return
            if self.backend:
                self.backend.archive_up_to(sid, job['cutoff'], json.loads(job['stubs']))
            for mid, text in json.loads(job['stubs']):
                if mid in self.scratch:
                    self.scratch[mid]['content'] = text
            with self.db:
                self.db.execute('DELETE FROM outbox WHERE session_id=?', (sid,))

    def index_vectors(self, scope, project=None):
        from .search import index_vectors
        index_vectors(self, scope, project)

    def search(self, scope, query, limit=5, *, project=None, note_scope=None,
               sources=None, from_tag=None, to_tag=None, include_visible=False, since=None, until=None):
        from .search import search
        return search(
            self, scope, project, query, limit,
            note_scope=note_scope, sources=sources,
            from_tag=from_tag, to_tag=to_tag, include_visible=include_visible, since=since, until=until,
        )
