"""Integration gates. PIMC_HOST_ROOT points at the patched, isolated Hermes checkout."""
import hashlib
import json
import logging
import sqlite3
from copy import deepcopy
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from pimc import PiMagicContextEngine
from pimc.store import dump

from conftest import HOST

SID = 'test-pimc'


class _PersistenceGateHandle:
    """Thin test harness adapter over v1.0.4+ ``Persistence`` matching legacy gate verbs."""

    def __init__(self, store):
        self._store = store

    @property
    def _holder(self):
        return self._store._bound_store().holder()

    @property
    def _conn(self):
        return self._holder._conn

    def create_session(self, sid, source):
        from persistence.conversation.sessions import NewSession
        return self._store.sessions.create(NewSession(session_id=sid, source=source))

    def get_session(self, sid):
        rec = self._store.sessions.get(sid)
        return None if rec is None else rec.as_session_row()

    def append_messages_batch(self, sid, rows):
        from persistence.conversation.messages import NewMessage
        res = self._store.messages.append_batch(sid, [NewMessage.from_live(dict(r)) for r in rows])
        for row, outcome in zip(rows, res.outcomes):
            row.update((k, v) for k, v in outcome.as_row_annotation().items() if v is not None)
        return len(res.outcomes)

    def get_messages_as_conversation(self, sid, include_row_ids=False, repair_alternation=False):
        from persistence.conversation.messages import ConversationRequest
        req = ConversationRequest(repair_alternation=repair_alternation, include_row_ids=include_row_ids)
        return [m.as_openai_message() for m in self._store.messages.read_conversation(sid, req)]

    def get_message_by_row_id(self, sid, mid):
        return self._store.messages.get_message_by_row_id(sid, mid)

    def get_active_message_ids(self, sid):
        return [int(i) for i in self._store.messages.active_message_ids(sid)]

    def _read_one(self, sql, params=()):
        rows = self._holder._read_all(sql, params)
        return rows[0] if rows else None

    def close(self):
        self._store.close()


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.syspath_prepend(str(HOST))
    if (HOST / 'persistence_assembly.py').is_file():
        import persistence_assembly
        assert Path(persistence_assembly.__file__).resolve().parent == HOST
        raw_store = persistence_assembly.open_persistence(
            persistence_assembly.profile_scope(home=tmp_path), eager=True
        )
        db = _PersistenceGateHandle(raw_store)
        db.create_session(SID, 'cli')
        engine = PiMagicContextEngine(tmp_path / 'index.db', persistence=raw_store, session_id=SID)
    else:
        import hermes_state
        assert Path(hermes_state.__file__).resolve().parent == HOST
        db = hermes_state.SessionDB(db_path=tmp_path / 'state.db')
        db.create_session(SID, 'cli')
        engine = PiMagicContextEngine(tmp_path / 'index.db', session_db=db, session_id=SID)
    try:
        yield db, engine
    finally:
        engine.close()
        assert db.get_session(SID)
        db.close()


def turn(i, size=1):
    return [dict(role='user', content=str(i) + 'X' * size), dict(role='assistant', content='ok')]


def chain(size=1):
    def calls(*ids):
        return dict(role='assistant', content=None, tool_calls=[dict(id=k, type='function',
                    function=dict(name='read', arguments='{}')) for k in ids])

    def tool(k):
        return dict(role='tool', tool_call_id=k, content=k * size)
    return [dict(role='user', content='tools'), calls('a', 'b'), tool('a'), tool('b'), calls('c'), tool('c'),
            dict(role='assistant', content='done')]


def load(db, rows):
    assert db.append_messages_batch(SID, rows) == len(rows)
    return db.get_messages_as_conversation(SID, include_row_ids=True)


def totals(db):
    return tuple(db._read_one('SELECT count(*),sum(active),sum(compacted) FROM messages WHERE session_id=?', (SID,)))


def test_hot_prefix_and_cold_reduction(host):
    db, e = host
    now = [100.]
    e.clock = lambda: now[0]
    rows = load(db, chain(10240))
    prefix = lambda out: hashlib.sha256(dump([*out[:3], e.frozen_tools]).encode()).hexdigest()
    hashes = {prefix(e.select_context(rows, entity_directory='A', tool_schemas=['tool']))}
    for i in range(10):
        now[0] += 20
        rows = load(db, sum([turn(4*i+j, 1400) for j in range(4)], []))
        e.on_turn_complete(rows)
        if i == 2:
            assert json.loads(e.handle_tool_call('ctx_reduce', {'drop_tags': [3]})) == {'queued': [3]}
        assert not e.should_compress()
        hashes.add(prefix(e.select_context(rows, entity_directory=str(i), tool_schemas=[i])))
        assert e.last_pass == 'stable'
    assert len(hashes) == 1
    e.historian.future.result(timeout=10)
    assert e.store.db.execute("SELECT count(*) FROM compartments WHERE status='staged'").fetchone()[0] > 0
    assert db.get_message_by_row_id(SID, rows[2]['_row_id'])['content'] == 'a'*10240
    assert e.store.db.execute('SELECT executed_at FROM pending_ops').fetchone()[0] is None
    now[0] += 300
    assert e.should_compress()
    e.select_context(e.compress(rows))
    for verbose in (False, True):
        msg, = json.loads(e.handle_tool_call('ctx_expand', dict(tag=3, verbose=verbose)))
        assert all(not k.startswith('_') for k in msg)
        if verbose:
            assert msg['content'] == 'a'*10240
        else:
            assert msg['content'].startswith('[reduced ') and len(msg['content']) < 100
    print('prefix hashes', len(hashes), 'tool bytes', 10240)


def test_no_reinsertion_and_originals(host):
    db, e = host
    raw = sum([turn(i) for i in range(993)], []) + chain() + chain()
    rows = load(db, raw)
    assert totals(db) == (2000, 2000, 0)
    assert e.should_compress(0)
    kept = e.compress(rows)
    out = e.select_context(kept)
    n, active, archived = totals(db)
    assert n == active + archived == 2000 and 12 <= active <= 40
    assert len(kept) == active and out[3]['role'] == 'user'
    assert db.get_active_message_ids(SID) == [m['_row_id'] for m in kept]
    hit = json.loads(e.handle_tool_call('ctx_expand', dict(start=1, end=5)))
    assert [m['content'] for m in hit] == [m['content'] for m in raw[:5]]
    assert not any(k.startswith('_') for m in hit for k in m)
    print('rows,active,archived', n, active, archived)


@pytest.mark.parametrize('offset', range(7))
def test_seven_boundaries(host, offset):
    db, e = host
    rows = load(db, turn(0) + chain() + [dict(role='user', content=str(i)) for i in range(33 + offset)])
    assert len(rows) - 40 == 2 + offset and e.should_compress()
    kept = e.compress(rows)
    assert db.get_active_message_ids(SID) == [m['_row_id'] for m in rows[2:]]
    assert db._read_one('SELECT role FROM messages WHERE active=1 ORDER BY id LIMIT 1')[0] == 'user'
    assert e.select_context(kept)[3]['role'] == 'user'
    assert [m.get('tool_call_id') for m in kept if m['role'] == 'tool'] == ['a', 'b', 'c']


def test_read_only_selection_even_with_unplayed_outbox(host):
    db, e = host
    rows = load(db, sum([turn(i) for i in range(30)], []))
    e._open()
    with e.store.db:
        e.store.db.execute('INSERT INTO outbox VALUES(?,?,?)', (SID, rows[1]['_row_id'], '[]'))
    attempts = []
    def authorize(action, *args):
        if action in (sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE):
            attempts.append(action)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    db._conn.set_authorizer(authorize)
    try:
        assert len(e.select_context(rows, force=True)) == len(rows) + 3
        assert not attempts and totals(db) == (60, 60, 0)
    finally:
        db._conn.set_authorizer(None)


@pytest.mark.parametrize('enabled', [False, True])
def test_wire_payload(host, monkeypatch, enabled):
    from agent.context_compressor import ContextCompressor
    from agent.conversation_loop import _apply_context_engine_selection
    from agent import turn_api_request
    assert Path(turn_api_request.__file__).resolve().parents[1] == HOST
    from agent.turn_api_request import build_api_request
    db, e = host
    agent = MagicMock(tools=[], _empty_content_retries=0, _is_user_initiated_turn=False)
    agent.context_compressor = e if enabled else ContextCompressor(model='test', quiet_mode=True, config_context_length=128000)
    agent._build_api_kwargs.side_effect = lambda msgs: {'messages': msgs}
    monkeypatch.setattr('agent.conversation_loop._redecorate_prompt_cache_for_provider', lambda a, m, **kw: (m, None, []))
    for i in range(2):
        rows = chain()
        rows[0]['content'] = [dict(type='text', text=str(i)), dict(type='image_url', image_url={'url':'data:image/png;base64,AA=='})]
        agent.messages = load(db, rows)
        selected = _apply_context_engine_selection(agent, deepcopy(agent.messages), agent.messages, None, logger=logging.getLogger())
        assert len(selected) == len(agent.messages) + 3 * enabled
        result = build_api_request(agent, api_messages=selected, _moa_prepared_request=None, tools_for_api=[],
            system_message='', messages=agent.messages, original_user_message='q', approx_tokens=1, total_chars=1,
            retry_count=0, api_call_count=1, api_request_id='r', api_start_time=0, effective_task_id='t', turn_id='u')
        agent.client.create(**result.api_kwargs)
        payload = dump(agent.client.create.call_args.kwargs)
        assert '_row_id' not in payload and '_db_persisted' not in payload
        assert 'image_url' in payload and 'tool_calls' in payload and 'tool_call_id' in payload
        assert all(m['_row_id'] > 0 and m['_db_persisted'] for m in agent.messages)


def test_agent_clones_upgrade_and_recover(host):
    db, template = host
    e = deepcopy(template)
    e.on_session_start(SID, session_db=db)
    e.select_context(chain())
    rows = load(db, chain())
    rows[1]['content'] = ''
    e.on_turn_complete(rows, usage={'prompt_tokens': 120})
    assert not e.store.scratch
    e.select_context(rows + [dict(role='user', content='aborted')])
    e.request_flush()
    e.on_session_end(SID, rows)
    next_agent = deepcopy(template)
    next_agent.on_session_start(SID, session_db=db)
    assert next_agent.store is e.store and next_agent.historian.pool is e.historian.pool
    assert next_agent.last_prompt_tokens == 120 and next_agent.flush_requested
    assert next_agent.compress(rows) == rows
    assert not e.store.scratch
    next_agent.on_session_reset(SID, 'hard')
    assert totals(db) == (7, 0, 7) and not next_agent.flush_requested


def test_preflight_in_place_compaction_persists_new_user_row_with_zero_negative_ids(host, monkeypatch):
    from agent.conversation_compression import compress_context
    from agent.session_persistence import SessionPersistenceMixin
    from agent.turn_context_compaction import CompactionOutcome, _preflight_compression

    db, e = host
    e._max_tail_messages = 4
    e.protect_last_n = 2
    e._tail_tokens = 10

    monkeypatch.setattr('agent.turn_context._preflight_request_tokens', lambda *args: 0)

    class _TurnAgent(SessionPersistenceMixin):
        def __init__(self, raw_store, engine):
            self.session_id = SID
            self.persistence = raw_store if hasattr(raw_store, 'messages') else None
            self._session_db = raw_store
            self._session_db_created = True
            self._persist_disabled = False
            self.compression_enabled = True
            self.context_compressor = engine
            self._last_flushed_db_idx = 0
            self._flushed_db_message_ids = set()

        def _compress_context(self, *args, **kwargs):
            return compress_context(self, *args, **kwargs)

    raw_store = getattr(db, '_store', db)
    agent = _TurnAgent(raw_store, e)

    # Seed 3 durable turns (6 rows) so Turn 4's preflight triggers in-place archival
    prior_history = load(db, turn(1, 40) + turn(2, 40) + turn(3, 40))
    e.on_turn_complete(prior_history)

    turn4_user = {'role': 'user', 'content': 'turn-4-new-question'}
    messages = [*prior_history, turn4_user]
    agent._persist_user_message_idx = len(messages) - 1
    outcome = CompactionOutcome(messages, 'sys', list(prior_history), len(messages) - 1)
    _preflight_compression(agent, outcome, 'sys', 'turn-4-new-question', 'task-4')

    assert outcome.compressed is True
    assert agent._persist_session(outcome.messages, outcome.conversation_history) is True
    new_user_live = outcome.messages[outcome.current_turn_user_idx]
    assert new_user_live.get('_db_persisted') is True
    assert isinstance(new_user_live.get('_row_id'), int) and new_user_live['_row_id'] > 0

    # Append Turn 4 assistant reply, persist, and run pimc.on_turn_complete
    outcome.messages.append({'role': 'assistant', 'content': 'turn-4-answer'})
    assert agent._persist_session(outcome.messages, outcome.conversation_history) is True
    e.on_turn_complete(outcome.messages)

    neg_count = e.store.db.execute(
        'SELECT count(*) FROM tags WHERE session_id=? AND db_message_id < 0', (SID,)
    ).fetchone()[0]
    assert neg_count == 0

    # Turn 5 compaction must also advance cleanly with valid user/assistant alternation in state.db
    e._usage.keep = 2
    e.request_flush()
    turn5_msgs = [*outcome.messages, {'role': 'user', 'content': 'turn-5-followup'}]
    kept5 = e.compress(turn5_msgs)
    assert kept5[-1]['content'] == 'turn-5-followup'

