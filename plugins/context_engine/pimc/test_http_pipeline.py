"""Run the engine, not just worker doubles, against a mocked OpenAI HTTP boundary."""
import json
import threading

import httpx
import pytest

from pimc import PiMagicContextEngine
from pimc.commands import dispatch
from pimc.store import dump


@pytest.mark.parametrize('response', ['valid', 'timeout', 'invalid'])
def test_http_to_staged_chapter_then_dream_at_page_boundary(tmp_path, monkeypatch, response):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('PIMC_TEST_TOKEN', 'mock-value-never-show')
    (tmp_path / 'config.yaml').write_text('''pimc:
  historian:
    model: historian-model
    base_url: https://example.invalid/v1
    api_key_env: PIMC_TEST_TOKEN
    timeout_s: 2
  dreamer:
    pi:
      model: dreamer-model
    base_url: https://example.invalid/v1
    api_key_env: PIMC_TEST_TOKEN
    timeout_s: 2
''', encoding='utf-8')
    main = threading.current_thread()
    calls = []
    errors = []

    def fake(url, **kw):
        data = kw['json']
        calls.append((url, data['model'], kw['timeout'], kw['headers'].get('Authorization') == 'Bearer mock-value-never-show',
                      threading.current_thread() is not main))
        if response == 'timeout':
            raise httpx.ReadTimeout('mock-value-never-show')
        if response == 'invalid':
            body = 'not json'
        elif data['model'] == 'historian-model':
            body = dump(dict(title='story', p1='LLM result', p2='brief', p3='gist', p4='index',
                             importance=.8, facts=['verified fact']))
        else:
            source = json.loads(data['messages'][1]['content'])['chapters'][0]
            if source['facts'] != ['verified fact']:
                errors.append('missing facts')
            body = dump({'operations': [dict(action='add', content='persistent value', category='rule',
                                             importance=.9, chapter_ids=[source['id']])]})
        return httpx.Response(200, request=httpx.Request('POST', url), json={'choices': [{'message': {'content': body}}]})

    monkeypatch.setattr(httpx, 'post', fake)
    engine = PiMagicContextEngine(tmp_path / 'index.db', context_length=500000)
    rows = [dict(role='user', content=f'original {i}' + '文'*600) for i in range(60)]
    try:
        before = engine.select_context(rows)[:3]
        engine.on_turn_complete(rows)
        engine.historian.future.result(timeout=30)
        assert engine.select_context(rows)[:3] == before
        chapter = engine.store.db.execute('SELECT status,p1 FROM compartments').fetchone()
        assert chapter['status'] == 'staged'
        assert ('LLM result' if response == 'valid' else 'original 0') in chapter['p1']
        assert all(call == ('https://example.invalid/v1/chat/completions', 'historian-model', 2, True, True) for call in calls)
        assert calls
        kept = engine.compress(rows)
        frozen = engine.select_context(kept)[:3]
        dispatch(engine, 'ctx-dream', '')
        engine.historian.pool.submit(lambda: None).result(timeout=30)
        engine.dreamer.pool.submit(lambda: None).result(timeout=5)
        dream_call = ('https://example.invalid/v1/chat/completions', 'dreamer-model', 2, True, True)
        if response == 'valid':
            assert calls[-1] == dream_call
        else:
            # Failed upgrade must block even an explicit dream, not consume empty facts.
            assert all(call[1] == 'historian-model' for call in calls)
            assert not engine.store.meta(engine.scope)['last_dreamed_tag']
        assert not errors and engine.select_context(kept)[:3] == frozen
        status = dispatch(engine, 'ctx-status', '')
        assert 'mock-value-never-show' not in status and 'PIMC_TEST_TOKEN' not in status
        assert json.loads(status)['dreamer']['state'] == ('ok' if response == 'valid' else 'skipped')
        dispatch(engine, 'ctx-flush', '')
        refreshed = engine.select_context(engine.compress(kept))[1]['content']
        assert ('persistent value' in refreshed) is (response == 'valid')
        if response != 'valid':
            engine.historian.pool.submit(lambda: None).result(timeout=30)
            response = 'valid'
            engine.config['dreamer_auto']['min_chapters'] = 1
            engine.on_turn_complete(kept)
            engine.historian.pool.submit(lambda: None).result(timeout=30)
            engine.dreamer.pool.submit(lambda: None).result(timeout=5)
            assert calls[-1] == dream_call and not errors
            assert engine.store.meta(engine.scope)['last_dreamed_tag'] > 0
            assert 'persistent value' in engine.select_context(kept, force=True)[1]['content']
    finally:
        engine.close()


def test_low_compaction_thresholds_and_online_recomp_use_historian_llm(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('PIMC_TEST_TOKEN', 'mock-value-never-show')
    (tmp_path / 'config.yaml').write_text('''pimc:
  compaction:
    protect_last_n: 2
    max_tail_messages: 4
    tail_tokens: 20
    stage_tokens: 20
  historian:
    model: historian-model
    base_url: https://example.invalid/v1
    api_key_env: PIMC_TEST_TOKEN
    timeout_s: 2
''', encoding='utf-8')
    main = threading.current_thread()
    calls = []

    def fake(url, **kw):
        calls.append(threading.current_thread() is not main)
        n = len(calls)
        body = dump(dict(title=f'chap-{n}', p1=f'LLM summary #{n}', p2='brief', p3='gist', p4='idx',
                         importance=.7, facts=[f'fact-{n}']))
        return httpx.Response(200, request=httpx.Request('POST', url), json={'choices': [{'message': {'content': body}}]})

    monkeypatch.setattr(httpx, 'post', fake)
    engine = PiMagicContextEngine(tmp_path / 'low.db', context_length=500000)
    rows = [
        dict(role='user', content='turn 1 question ' + 'a' * 90),
        dict(role='assistant', content='turn 1 answer ' + 'b' * 90),
        dict(role='user', content='turn 2 question ' + 'c' * 90),
        dict(role='assistant', content='turn 2 answer ' + 'd' * 90),
    ]
    try:
        engine.select_context(rows)
        engine.on_turn_complete(rows)
        assert engine.historian.future is not None
        engine.historian.future.result(timeout=5)
        kept = engine.compress(rows)
        assert len(kept) == 2
        chapter = engine.store.db.execute('SELECT status,p1 FROM compartments').fetchone()
        assert chapter['status'] == 'materialized' and chapter['p1'] == 'LLM summary #1'
        out = dispatch(engine, 'ctx-recomp', '')
        assert 'rebuilt 2' in out
        rebuilt = engine.store.db.execute('SELECT status,p1 FROM compartments').fetchone()
        assert rebuilt['status'] == 'materialized' and rebuilt['p1'] == 'LLM summary #2'
        assert calls == [True, True]
    finally:
        engine.close()


def test_state_backends_ignore_and_sweep_session_meta_bookkeeping(tmp_path):
    import sqlite3
    from pimc.store import HostStateBackend

    state_path = tmp_path / 'state.db'
    conn = sqlite3.connect(state_path)
    conn.executescript('''
        CREATE TABLE messages(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT,
            api_content TEXT,
            tool_call_id TEXT,
            tool_calls TEXT,
            tool_name TEXT,
            timestamp REAL,
            active INTEGER DEFAULT 1,
            compacted INTEGER DEFAULT 0
        );
    ''')
    with conn:
        conn.executemany(
            'INSERT INTO messages(session_id, role, content, timestamp) VALUES (?,?,?,?)',
            [
                ('sid-1', 'user', 'first question', 1.0),
                ('sid-1', 'assistant', 'first answer', 2.0),
                ('sid-1', 'session_meta', '', 2.5),
                ('sid-1', 'user', 'second question', 3.0),
                ('sid-1', 'assistant', 'second answer', 4.0),
                ('sid-1', 'session_meta', '', 4.5),
            ],
        )
    conn.close()

    engine = PiMagicContextEngine(
        tmp_path / 'pimc.db',
        state_path=state_path,
        session_id='sid-1',
        config={'compaction': {'protect_last_n': 2, 'max_tail_messages': 10, 'tail_tokens': 10, 'stage_tokens': 10}},
    )
    try:
        engine.on_session_start('sid-1')
        active = engine.store.backend.list_active('sid-1')
        assert [r['_db_id'] for r in active] == [1, 2, 4, 5]
        assert engine.store.backend.boundary('sid-1', 2) == ([1, 2], 'user')
        kept = engine.compress(active)
        assert [m['content'] for m in kept] == ['second question', 'second answer']
        engine.on_session_reset('sid-1', mode='fold')
        assert engine.store.backend.count_active('sid-1') == 0
    finally:
        engine.close()

    conn = sqlite3.connect(state_path)
    rem = conn.execute("SELECT count(*) FROM messages WHERE session_id='sid-1' AND active=1").fetchone()[0]
    conn.close()
    assert rem == 0

    class FakeHostDB:
        def get_messages_as_conversation(self, sid, *, repair_alternation=False, include_row_ids=True):
            return [
                {'role': 'user', 'content': 'u', '_row_id': 1},
                {'role': 'session_meta', 'content': '', '_row_id': 2},
                {'role': 'assistant', 'content': 'a', '_row_id': 3},
            ]

    hb = HostStateBackend(FakeHostDB())
    assert [r['_db_id'] for r in hb.list_active('sid-1')] == [1, 3]


def test_compress_archives_absorbed_repair_rows(tmp_path):
    import sqlite3

    state_path = tmp_path / 'state.db'
    conn = sqlite3.connect(state_path)
    conn.executescript('''
        CREATE TABLE messages(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT,
            api_content TEXT,
            tool_call_id TEXT,
            tool_calls TEXT,
            tool_name TEXT,
            timestamp REAL,
            active INTEGER DEFAULT 1,
            compacted INTEGER DEFAULT 0
        );
    ''')
    with conn:
        conn.executemany(
            'INSERT INTO messages(session_id, role, content, timestamp) VALUES (?,?,?,?)',
            [
                ('sid-1', 'user', 'first question', 1.0),
                ('sid-1', 'user', 'internal notification', 2.0),
                ('sid-1', 'assistant', 'first answer', 3.0),
                ('sid-1', 'user', 'second question', 4.0),
                ('sid-1', 'assistant', 'second answer', 5.0),
            ],
        )
    conn.close()

    engine = PiMagicContextEngine(
        tmp_path / 'pimc.db',
        state_path=state_path,
        session_id='sid-1',
        config={'compaction': {'protect_last_n': 2, 'max_tail_messages': 10, 'tail_tokens': 10, 'stage_tokens': 10}},
    )
    try:
        engine.on_session_start('sid-1')
        active = engine.store.backend.list_active('sid-1')
        assert [r['_db_id'] for r in active] == [1, 2, 3, 4, 5]
        repaired = [
            dict(active[0], _absorbed_row_ids=[active[1]['_db_id']]),
            dict(active[2]),
            dict(active[3]),
            dict(active[4]),
        ]
        kept = engine.compress(repaired)
        assert [m['content'] for m in kept] == ['second question', 'second answer']
        remaining = engine.store.backend.list_active('sid-1')
        assert [r['_db_id'] for r in remaining] == [4, 5]
    finally:
        engine.close()

