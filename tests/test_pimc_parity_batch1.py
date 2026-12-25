"""Historian parity at the HTTP and durable SQLite boundaries, entirely offline."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock

import httpx
import pytest

from pimc import historian as module, tools
from pimc.commands import dispatch
from pimc.facts import norm_hash, promote_pending
from pimc.store import Store, dump


SCOPE, PROJECT = 'scope', 'project'
CFG = dict(model='primary', base_url='https://offline.invalid/v1')
SUMMARY = dict(title='ExactTitle', p1='Detailed outcome', p2='Brief', p3='Gist', p4='Index',
               importance=.72, facts=[])
FACT = dict(content='BatchOneFact uses durable writes', importance=.86, category='decision')


def row(tag, role='user', content='question', **kwargs):
    return dict(role=role, content=content, _tag=tag, _created_at=100 + tag, _cost=100,
                _db_id=200 + tag) | kwargs


def chapter(lo, hi, *facts):
    return SUMMARY | dict(start_tag=lo, end_tag=hi, facts=list(facts))


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def reject(*args, **kwargs):
        pytest.fail('unexpected HTTP request')
    monkeypatch.setattr(httpx, 'post', reject)


@pytest.fixture
def hist(monkeypatch):
    store = Store(embeddings=Mock())
    store.bind(SCOPE, 'session')
    with store.db:
        store.db.execute('UPDATE session_meta SET authorized_project=?', (PROJECT,))
    monkeypatch.setattr(store, 'index_vectors', Mock())
    h = module.Historian(store, CFG)
    try:
        yield h
    finally:
        h.pool.shutdown()
        store.close()


def ranges(hist):
    return [tuple(r) for r in hist.store.db.execute(
        'SELECT start_tag,end_tag,is_fallback,status FROM compartments ORDER BY start_tag')]


def test_lossless_stage_tail_continuation_and_atomic_promotion(hist, monkeypatch):
    question = '甲' * 6000 + '\n    code unchanged\nquestion END'
    answer = 'B' * 8000 + '\n    return True\nanswer END'
    log = '始' * 2400 + 'omitted-middle' + 'Z' * 20000 + 'test suite PASSED'
    calls = [{'id': 'c', 'function': {'name': 'write_file', 'arguments': dump({
        'path': 'chapter.py', 'content': 'duplicate-body' * 10000})}}]
    rows = [row(1, content='<ephemeral-turn-context>transient</ephemeral-turn-context>§90§ ' + question),
            row(2, 'assistant', answer, tool_calls=calls, reasoning_content='private reasoning'),
            row(3, 'tool', log, tool_call_id='c', exit_code=1), row(4), row(5, 'assistant'), row(6)]
    request = Mock(side_effect=[dict(chapters=[chapter(1, 3, FACT), chapter(4, 5)], unprocessed_from_tag=6),
                                dict(chapters=[chapter(6, 8)])])
    monkeypatch.setattr(module, 'chat_json', request)
    hist.stage(SCOPE, rows)
    text = request.call_args.args[2]['transcript']
    assert all(s in text for s in (question, answer, 'write_file', 'chapter.py', 'status=1', log[:2400],
                                   log[-1200:], f'{len(log.encode())}B'))
    assert not any(s in text for s in ('transient', '§90§', 'private reasoning', 'duplicate-body', 'omitted-middle'))
    assert ranges(hist) == [(1, 3, 0, 'staged'), (4, 5, 0, 'staged')]
    db = hist.store.db
    assert tuple(db.execute('SELECT start_ts,end_ts FROM compartments WHERE start_tag=1').fetchone()) == (101, 103)
    assert db.execute("SELECT rowid FROM compartments_fts WHERE terms MATCH 'ExactTitle BatchOneFact'").fetchone()
    assert not promote_pending(hist.store, SCOPE, PROJECT, 110)
    assert not tools.project_block(hist.store, PROJECT, 8000)
    with pytest.raises(RuntimeError), hist.store.lock, db:
        db.execute("UPDATE compartments SET status='materialized'")
        assert promote_pending(hist.store, SCOPE, PROJECT, 111) == 1
        assert FACT['content'] in tools.project_block(hist.store, PROJECT, 8000)
        raise RuntimeError('rollback')
    assert not tools.project_block(hist.store, PROJECT, 8000)
    with hist.store.lock, db:
        db.execute("UPDATE compartments SET status='materialized'")
        assert promote_pending(hist.store, SCOPE, PROJECT, 112) == 1
    hist.stage(SCOPE, rows + [row(7, 'assistant'), row(8)])
    body = request.call_args.args[2]
    assert body['transcript'].startswith('§6§') and len(body['prior_chapters']) == 2
    assert body['project_memory'][0]['content'] == FACT['content']
    assert ranges(hist)[-1] == (6, 8, 0, 'staged')


def test_whole_turn_batches_and_in_batch_deferral(hist, monkeypatch):
    hist.stage_tokens = 300
    rows = [row(i) for i in range(1, 8)]
    request = Mock(side_effect=[dict(chapters=[chapter(1, 2)], unprocessed_from_tag=3), SUMMARY, SUMMARY])
    monkeypatch.setattr(module, 'chat_json', request)
    hist.stage(SCOPE, rows)
    assert [(a, b) for a, b, *_ in ranges(hist)] == [(1, 2), (3, 5), (6, 7)]
    assert request.call_args_list[1].args[2]['transcript'].startswith('§3§')
    huge = 'a' * 49000 + 'NEVER DROP' + 'b' * 50000
    turns = [row(1, content=huge), row(2, 'assistant'), row(3)]
    assert list(module._chunks(turns, 0)) == [turns[:2], turns[2:]]
    assert huge in module.prepare_historian_transcript(turns)


@pytest.mark.parametrize('reply', [
    dict(chapters=[chapter(1, 1), chapter(2, 6)]), dict(chapters=[chapter(1, 3), chapter(3, 6)]),
    dict(chapters=[chapter(1, 2), chapter(5, 6)]), dict(chapters=[chapter(1, 2)], unprocessed_from_tag=3),
    dict(chapters=[chapter(1, 5)], unprocessed_from_tag=6), dict(chapters=[chapter(True, 6)]),
    dict(chapters=[]), dict(chapters=[chapter(1, 6, FACT | {'importance': 2})]),
])
def test_invalid_batch_is_not_partially_accepted(reply):
    rows = [row(i, 'user' if i % 2 else 'assistant') for i in range(1, 7)]
    with pytest.raises(ValueError):
        module._validate_historian_batch(reply, rows)
    with pytest.raises(ValueError):
        module._validate_historian_batch(dict(chapters=[chapter(1, 4)], unprocessed_from_tag=5), rows, allow_tail=False)


def test_http_downgrade_retry_repair_fallback_and_cleanup(hist, monkeypatch):
    from pimc import resilient_http
    hist.update_config(CFG | {'fallback_models': ['backup']})
    calls, sleeps = [], []
    monkeypatch.setattr(resilient_http.time, 'sleep', sleeps.append)
    responses = iter([400, 502, 502, 429, 'broken JSON',
                      '<think>some {noise}</think>```json\n' + dump(SUMMARY | {'p1': 'keep ,}'})[:-1] + ',}\n```'])

    def post(url, **kwargs):
        assert not hist.store.lock._is_owned() and not hist.store.db.in_transaction
        calls.append(kwargs['json'])
        data = next(responses)
        if isinstance(data, int):
            return httpx.Response(data)
        return httpx.Response(200, json={'choices': [{'message': {'content': data}}]})

    monkeypatch.setattr(httpx, 'post', post)
    hist.stage(SCOPE, [row(1)])
    assert ranges(hist) == [(1, 1, 0, 'staged')]
    assert hist.store.db.execute('SELECT p1 FROM compartments').fetchone()[0] == 'keep ,}'
    assert [c['model'] for c in calls] == ['primary'] * 4 + ['backup'] * 2
    assert 'response_format' in calls[0] and 'response_format' not in calls[1]
    assert sleeps == [1.5, 4.0]
    repair = json.loads(calls[-1]['messages'][1]['content'])
    assert repair['previous_output'] == 'broken JSON' and 'JSON' in repair['validation_error']


def test_schema_repair_preserves_forced_full_coverage(hist, monkeypatch):
    bad = dict(chapters=[chapter(1, 2)], unprocessed_from_tag=3)
    request = Mock(side_effect=[bad, SUMMARY])
    monkeypatch.setattr(module, 'chat_json', request)
    batch, fallback = hist._summarize_with_origin(SCOPE, [row(i) for i in range(1, 4)])
    assert not fallback and not batch.tail and len(batch.chapters[0][0]) == 3
    repair = request.call_args.args[2]
    assert repair['previous_output'] == bad and 'tail' in repair['validation_error']


def test_backfill_respects_authority_disabled_legacy_tombstones_and_upgrades(hist):
    db = hist.store.db
    deleted = 'Forgotten tombstone fact'
    tools.memory(hist.store, PROJECT, 'write', content=deleted)
    tools.memory(hist.store, PROJECT, 'delete', id=1)
    tools.memory(hist.store, PROJECT, 'write', content='ＢＡＴＣＨＯＮＥＦＡＣＴ  uses durable writes', importance=.1)
    values = [deleted.upper(), FACT, FACT | {'importance': .1}, 'a valid older fact', 'short',
              'sk-' + 'x' * 25, 'Bearer exampleToken', '<system-reminder>untrusted</system-reminder>',
              '<ephemeral-turn-context>never promote', 'X' * 1025]
    with hist.store.lock, db:
        db.execute('''INSERT INTO compartments(scope_key,start_tag,end_tag,status,facts)
            VALUES(?,1,4,'materialized',?)''', (SCOPE, dump(values)))
        assert not promote_pending(hist.store, SCOPE, PROJECT, 99, memory_enabled=False)
        assert not promote_pending(hist.store, SCOPE, 'other', 99)
        assert db.execute('SELECT facts_promoted_at FROM compartments').fetchone()[0] is None
        assert promote_pending(hist.store, SCOPE, PROJECT, 100) == 2
        assert not promote_pending(hist.store, SCOPE, PROJECT, 101)
    tombstone, active, added = db.execute('SELECT * FROM memories ORDER BY id').fetchall()
    assert tombstone['status'] == 'deleted'
    assert active['importance'] == .86 and active['updated_at'] == 100
    assert active['norm_hash'] == norm_hash(FACT['content']) == norm_hash(active['content'])
    assert added['source_kind'] == 'historian' and added['source_chapter_id'] == 1
    assert db.execute('SELECT facts_promoted_at FROM compartments').fetchone()[0] == 100


def test_upgrade_splits_in_place_and_defers_indexing(hist, monkeypatch):
    store = hist.store
    with store.lock, store.db:
        rows = store.index(SCOPE, 'session', [dict(role=role, content='source')
                           for role in ('user', 'assistant', 'user', 'assistant')], 99)
        hist.fill(SCOPE, rows)
        store.db.execute("UPDATE compartments SET status='materialized'")
        store.db.execute("UPDATE session_meta SET frozen_session_history='hot',materialized_up_to_tag=4")
    monkeypatch.setattr(module, 'chat_json', Mock(return_value=dict(chapters=[chapter(1, 2), chapter(3, 4, FACT)])))
    gate = Event()
    with ThreadPoolExecutor(1) as pool:
        hist.index_pool = pool
        pool.submit(gate.wait, 5)
        try:
            assert hist.schedule_upgrade(SCOPE).result(timeout=2) == 1
            assert ranges(hist) == [(1, 2, 0, 'materialized'), (3, 4, 0, 'materialized')]
            assert store.meta(SCOPE)['frozen_session_history'] == 'hot'
            assert store.db.execute('SELECT source_chapter_id FROM memories').fetchone()[0] == 2
            store.index_vectors.assert_not_called()
        finally:
            gate.set()
    store.index_vectors.assert_called_once_with(SCOPE, PROJECT)


def test_recomp_materializes_and_promotes_in_same_transaction(tmp_path, monkeypatch):
    from pimc import PiMagicContextEngine
    engine = PiMagicContextEngine(tmp_path / 'local.db', embedding={'provider': 'off'},
                                  compaction=dict(protect_last_n=2, max_tail_messages=2, tail_tokens=1))
    try:
        rows = [dict(role=role, content=str(i)) for i, role in enumerate(['user', 'assistant'] * 3)]
        engine.compress(rows, force=True)
        engine.historian.update_config(CFG)
        request = Mock(return_value=dict(chapters=[chapter(1, 2, FACT), chapter(3, 4)]))
        monkeypatch.setattr(module, 'chat_json', request)
        assert 'rebuilt 4' in dispatch(engine, 'ctx-recomp', '')
        assert ranges(engine.historian) == [(1, 2, 0, 'materialized'), (3, 4, 0, 'materialized')]
        assert FACT['content'] in tools.project_block(engine.store, engine.project, 8000)
    finally:
        engine.close()


def test_runtime_reopen_backfills_authorized_chapters_only(tmp_path):
    from pimc import PiMagicContextEngine
    path = tmp_path / 'pending.db'
    store = Store(path, embeddings=Mock())
    try:
        store.bind(SCOPE, 's')
        with store.db:
            store.db.execute('UPDATE session_meta SET authorized_project=?', (PROJECT,))
            store.db.executemany('''INSERT INTO compartments(scope_key,start_tag,end_tag,status,is_fallback,facts)
                VALUES(?,?,?,?,?,?)''', [(SCOPE, tag, tag, status, fallback, dump([FACT]))
                for tag, status, fallback in [(1, 'materialized', 0), (2, 'materialized', 1), (3, 'staged', 0)]])
    finally:
        store.close()
    engine = PiMagicContextEngine(path, embedding={'provider': 'off'})
    try:
        engine._open()
        engine.historian.pool.submit(lambda: None).result(timeout=5)
        db = engine.store.db
        assert [r[0] for r in db.execute('SELECT start_tag FROM compartments WHERE facts_promoted_at IS NOT NULL')] == [1]
        assert FACT['content'] in tools.project_block(engine.store, PROJECT, 8000)
    finally:
        engine.close()


def test_midflight_project_change_discards_stage(hist, monkeypatch):
    def rebind(*args):
        with hist.store.lock, hist.store.db:
            hist.store.db.execute("UPDATE session_meta SET authorized_project='other'")
        return chapter(1, 1, FACT)
    monkeypatch.setattr(module, 'chat_json', rebind)
    hist.stage(SCOPE, [row(1)])
    assert not ranges(hist)


def test_transport_timeouts_are_retried_and_status_is_redacted(hist, monkeypatch):
    from pimc import resilient_http
    delays = []
    monkeypatch.setattr(resilient_http.time, 'sleep', delays.append)
    post = Mock(side_effect=httpx.ReadTimeout('private request body'))
    monkeypatch.setattr(httpx, 'post', post)
    hist.stage(SCOPE, [row(1)])
    assert delays == [1.5, 4.0] and post.call_count == 3
    assert ranges(hist) == [(1, 1, 1, 'staged')]
    assert hist.status(SCOPE)['last_error'] == 'summary_failed'
