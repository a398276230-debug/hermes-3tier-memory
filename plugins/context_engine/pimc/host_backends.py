"""Host and SQLite state backends used by :mod:`pimc.store`."""
import json
import sqlite3
import threading
from pathlib import Path

from .store_helpers import decode


def _extract_state_db_path(handle, fallback=None) -> Path | None:
    """Resolve the underlying state.db file path from a SessionDB / Persistence handle without opening it."""
    candidates = []
    if handle is not None:
        candidates.append(getattr(handle, 'db_path', None))
        target = getattr(handle, '_target', None)
        if target is not None:
            candidates.append(getattr(target, 'db_path', None))
            pdir = getattr(target, 'profile_dir', None)
            if pdir is not None:
                candidates.append(Path(pdir) / 'state.db')
        for obj in (handle, getattr(handle, '_store', None)):
            scope = getattr(obj, 'scope', None) if obj is not None else None
            pdir = getattr(scope, 'profile_dir', None) if scope is not None else None
            if pdir is not None:
                candidates.append(Path(pdir) / 'state.db')
    if fallback is not None:
        candidates.append(fallback)
    for raw in candidates:
        if not raw:
            continue
        try:
            p = Path(raw).resolve()
            if p.is_file():
                return p
        except (OSError, TypeError, ValueError):
            continue
    return None


def _is_session_db_closed(handle) -> bool:
    if handle is None:
        return True
    # Persistence.__getattr__ can itself raise after close. Check its handle first.
    if getattr(handle, '_release', True) is None or getattr(handle, '_closed', False) is True:
        return True
    inner = getattr(handle, '_store', None)
    return (getattr(inner, '_closed', False) is True
            or getattr(getattr(inner, '_backend', None), '_closed', False) is True)


class HostStoreAdapter:
    """Adapt v1.0.4+ ``Persistence`` (or ``hermes_state.SessionDB`` stand-in) and legacy ``SessionDB``."""

    def __init__(self, handle):
        self.raw = handle
        store = handle if hasattr(handle, 'messages') else getattr(handle, '_store', None)
        self._messages = getattr(store, 'messages', None)

    def _live_messages_target(self):
        # Refresh _messages if handle._store was lazily cleared or rebound, never touching a closed SessionDB.
        store = self.raw if hasattr(self.raw, 'messages') else getattr(self.raw, '_store', None)
        msgs = getattr(store, 'messages', None)
        return msgs if msgs is not None else self.raw

    def archive_active_up_to(self, sid, max_row_id=None, tool_stubs=()):
        target = self._live_messages_target()
        return target.archive_active_up_to(sid, max_row_id, tool_stubs)

    def get_active_archive_boundary(self, sid, cutoff):
        target = self._live_messages_target()
        return target.get_active_archive_boundary(sid, cutoff)

    def get_message_by_row_id(self, sid, mid):
        target = self._live_messages_target()
        return target.get_message_by_row_id(sid, mid)

    def get_messages_as_conversation(self, sid, *, repair_alternation=False, include_row_ids=True):
        target = self._live_messages_target()
        if hasattr(target, 'read_conversation'):
            from persistence.conversation.messages import ConversationRequest
            req = ConversationRequest(repair_alternation=repair_alternation, include_row_ids=include_row_ids)
            return [m.as_openai_message() for m in target.read_conversation(sid, req)]
        return self.raw.get_messages_as_conversation(
            sid, repair_alternation=repair_alternation, include_row_ids=include_row_ids,
        )


class HostStateBackend:
    """Borrow the host's SessionStore / Persistence handle.

    Never open or close the host's writable SQLite connection. When an ephemeral
    per-request ``SessionDB`` (e.g. ``api_server``) has already been closed by
    ``AIAgent.close()``, read-only lookups seamlessly fall back to ``ro_fallback``
    so background ``Historian`` / ``index_vectors`` workers never trigger
    ``was used after close(); reopening its store`` warnings or read-only crashes.
    """

    def __init__(self, session_db, *, ro_fallback=None):
        from .store import HostStoreAdapter

        self.session_db = session_db
        self.adapter = HostStoreAdapter(session_db)
        self.ro_fallback = ro_fallback

    def _read_via_live_or_ro(self, live_fn, ro_fn):
        from .store import _is_session_db_closed

        if _is_session_db_closed(self.session_db) and self.ro_fallback is not None:
            return ro_fn(self.ro_fallback)
        try:
            return live_fn()
        except RuntimeError:
            if self.ro_fallback is not None and _is_session_db_closed(self.session_db):
                return ro_fn(self.ro_fallback)
            raise

    def archive_up_to(self, sid, cutoff, stubs):
        return self.adapter.archive_active_up_to(sid, cutoff if cutoff and cutoff > 0 else None, stubs)

    def boundary(self, sid, cutoff):
        return self._read_via_live_or_ro(
            lambda: self.adapter.get_active_archive_boundary(sid, cutoff),
            lambda ro: ro.boundary(sid, cutoff),
        )

    def get_message(self, sid, mid):
        def _live():
            msg = self.adapter.get_message_by_row_id(sid, mid)
            if msg is None or int(msg.get('_row_id', mid)) != mid:
                raise LookupError('message outside current session')
            return dict(msg, _db_id=mid)

        return self._read_via_live_or_ro(_live, lambda ro: ro.get_message(sid, mid))

    def list_active(self, sid):
        def _live():
            rows = self.adapter.get_messages_as_conversation(sid, repair_alternation=False, include_row_ids=True)
            return [
                dict(row, _db_id=int(row['_row_id']))
                for row in rows
                if row.get('role') not in ('session_meta', 'system')
            ]

        return self._read_via_live_or_ro(_live, lambda ro: ro.list_active(sid))

    def count_active(self, sid):
        ids, _ = self.boundary(sid, (1 << 63) - 1)
        return len(ids)

    def role_of(self, sid, mid):
        def _live():
            msg = self.adapter.get_message_by_row_id(sid, mid)
            return msg['role'] if msg is not None else None

        return self._read_via_live_or_ro(_live, lambda ro: ro.role_of(sid, mid))

    def close(self):
        pass


class SqliteReadOnlyStateBackend:
    """Long-lived read-only state.db connection owned by ``Store`` for safe background lookups."""

    def __init__(self, state_path):
        self.path = Path(state_path).resolve()
        self.state = sqlite3.connect(
            self.path.as_uri() + '?mode=ro',
            uri=True,
            check_same_thread=False,
            timeout=15,
        )
        self.state.row_factory = sqlite3.Row
        self.state.execute('PRAGMA busy_timeout=15000')
        self._lock = threading.RLock()

    def boundary(self, sid, cutoff):
        with self._lock:
            ids = [r[0] for r in self.state.execute(
                "SELECT id FROM messages WHERE session_id=? AND active=1 "
                "AND role NOT IN ('session_meta', 'system') AND id<=? ORDER BY id",
                (sid, cutoff),
            )]
            following = self.state.execute(
                "SELECT role FROM messages WHERE session_id=? AND active=1 "
                "AND role NOT IN ('session_meta', 'system') AND id>? ORDER BY id LIMIT 1",
                (sid, cutoff),
            ).fetchone()
            return ids, following[0] if following else None

    def get_message(self, sid, mid):
        with self._lock:
            row = self.state.execute('SELECT * FROM messages WHERE session_id=? AND id=?', (sid, mid)).fetchone()
        if not row:
            raise LookupError('message outside current session')
        return decode(row)

    def list_active(self, sid):
        with self._lock:
            rows = self.state.execute(
                "SELECT * FROM messages WHERE session_id=? AND active=1 "
                "AND role NOT IN ('session_meta', 'system') ORDER BY id",
                (sid,),
            ).fetchall()
        return [decode(r) for r in rows]

    def count_active(self, sid):
        with self._lock:
            return self.state.execute(
                "SELECT count(*) FROM messages WHERE session_id=? AND active=1 "
                "AND role NOT IN ('session_meta', 'system')",
                (sid,),
            ).fetchone()[0]

    def role_of(self, sid, mid):
        with self._lock:
            row = self.state.execute('SELECT role FROM messages WHERE session_id=? AND id=?', (sid, mid)).fetchone()
        return row[0] if row else None

    def close(self):
        with self._lock:
            self.state.close()


class SqlitePathStateBackend:
    """Standalone adapter for an explicitly supplied offline state database."""

    def __init__(self, state_path):
        self.state = sqlite3.connect(Path(state_path).resolve().as_uri() + '?mode=rw', uri=True,
                                     check_same_thread=False, timeout=15)
        self.state.row_factory = sqlite3.Row
        self.state.execute('PRAGMA busy_timeout=15000')
        self.columns = {r[1] for r in self.state.execute('PRAGMA table_info(messages)')}

    def archive_up_to(self, sid, cutoff, stubs):
        affected = 0
        with self.state:
            if cutoff and cutoff > 0:
                next_conv = self.state.execute(
                    "SELECT min(id) FROM messages WHERE session_id=? AND active=1 "
                    "AND role NOT IN ('session_meta', 'system') AND id>?",
                    (sid, cutoff),
                ).fetchone()
                next_id = next_conv[0] if next_conv and next_conv[0] is not None else None
                if next_id is None:
                    affected = self.state.execute(
                        "UPDATE messages SET active=0, compacted=1 "
                        "WHERE session_id=? AND active=1 AND (id<=? OR role IN ('session_meta', 'system'))",
                        (sid, cutoff),
                    ).rowcount
                else:
                    affected = self.state.execute(
                        "UPDATE messages SET active=0, compacted=1 "
                        "WHERE session_id=? AND active=1 AND (id<=? OR (id<? AND role IN ('session_meta', 'system')))",
                        (sid, cutoff, next_id),
                    ).rowcount
            api = ', api_content=NULL' if 'api_content' in self.columns else ''
            for mid, text in stubs:
                self.state.execute(f"UPDATE messages SET content=?{api} WHERE session_id=? AND id=? AND role='tool'",
                                   (text, sid, mid))
        return affected

    def boundary(self, sid, cutoff):
        ids = [r[0] for r in self.state.execute('''SELECT id FROM messages
            WHERE session_id=? AND active=1 AND role NOT IN ('session_meta', 'system') AND id<=? ORDER BY id''', (sid, cutoff))]
        following = self.state.execute('''SELECT role FROM messages
            WHERE session_id=? AND active=1 AND role NOT IN ('session_meta', 'system') AND id>?
            ORDER BY id LIMIT 1''', (sid, cutoff)).fetchone()
        return ids, following[0] if following else None

    def get_message(self, sid, mid):
        row = self.state.execute('SELECT * FROM messages WHERE session_id=? AND id=?', (sid, mid)).fetchone()
        if not row:
            raise LookupError('message outside current session')
        return decode(row)

    def list_active(self, sid):
        return [decode(r) for r in self.state.execute(
            "SELECT * FROM messages WHERE session_id=? AND active=1 AND role NOT IN ('session_meta', 'system') ORDER BY id",
            (sid,),
        )]

    def count_active(self, sid):
        return self.state.execute(
            "SELECT count(*) FROM messages WHERE session_id=? AND active=1 AND role NOT IN ('session_meta', 'system')",
            (sid,),
        ).fetchone()[0]

    def role_of(self, sid, mid):
        row = self.state.execute('SELECT role FROM messages WHERE session_id=? AND id=?', (sid, mid)).fetchone()
        return row[0] if row else None

    def close(self):
        self.state.close()
