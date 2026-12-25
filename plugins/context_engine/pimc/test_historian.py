import json
from threading import Event
from unittest.mock import Mock

import pytest

from . import historian as module
from .store import Store


SCOPE = 'mock-scope'
CFG = dict(model='mock-model', base_url='https://historian.invalid/v1', api_key_env='MOCK_KEY_NAME')
SUMMARY = dict(title='Chapter', p1='semanticresult', p2='Short recap', p3='Gist', p4='Index',
               importance=.75, facts=['测试事实', 'Second fact'])


@pytest.fixture
def setup_historian(monkeypatch):
    store = Store(embeddings=Mock())
    store.bind(SCOPE, 'mock-session')
    chat = Mock(return_value=SUMMARY)
    index = Mock()
    monkeypatch.setattr(module, 'chat_json', chat)
    monkeypatch.setattr(store, 'index_vectors', index)
    historians = []

    def make(cfg=CFG):
        hist = module.Historian(store, cfg)
        historians.append(hist)
        return hist

    yield store, chat, index, make
    for hist in historians:
        hist.pool.shutdown(wait=True)
    store.close()


def row(tag, role='user', content=None, cost=4000, **fields):
    return dict(_tag=tag, _db_id=tag + 100, _created_at=100, _cost=cost, role=role,
                content=f'text {tag}' if content is None else content) | fields


def chapters(store):
    return store.db.execute('SELECT * FROM compartments ORDER BY start_tag').fetchall()


def test_llm_chapter_is_staged_and_indexed_after_commit(setup_historian):
    store, chat, index, make = setup_historian
    hist = make()
    rows = [row(1, content=[{'text': '<ephemeral-turn-context>transient secret</ephemeral-turn-context>Request'},
                            {'type': 'image_url', 'image_url': {'url': 'image detail'}}],
                _sender_account='mock-sender'),
            row(2, 'assistant', tool_calls=[{'id': 'call', 'function': {'name': 'lookup'}}]),
            row(3, 'tool', 'x' * 1000 + 'omitted tail', _created_at=1000)]
    initial = hist.render(SCOPE)
    with store.db:
        store.db.execute('UPDATE session_meta SET frozen_session_history=? WHERE scope_key=?', (initial, SCOPE))

    binding = object()

    def check_index(scope):
        assert scope == SCOPE
        assert store.backend is binding
        assert not store.lock._is_owned()
        assert not store.db.in_transaction
        assert chapters(store)[0]['status'] == 'staged'

    index.side_effect = check_index
    token = store._binding.set(binding)
    try:
        hist.schedule(SCOPE, rows)
    finally:
        store._binding.reset(token)
    hist.future.result(timeout=5)
    cfg, instruction, data = chat.call_args.args
    assert cfg == CFG and 'untrusted' in instruction
    transcript = data['transcript']
    assert 'user: Request' in transcript and 'lookup' in transcript and '[+15m] tool: ' in transcript
    assert not any(secret in transcript for secret in ('transient secret', 'image detail', 'mock-sender', 'omitted tail'))
    chapter, = chapters(store)
    assert [chapter[k] for k in ('start_tag', 'end_tag', 'start_db_id', 'end_db_id')] == [1, 3, 101, 103]
    assert all(chapter[k] == SUMMARY[k] for k in ('title', 'p1', 'p2', 'p3', 'p4', 'importance'))
    assert json.loads(chapter['facts']) == SUMMARY['facts']
    assert chapter['p1_embedding'] is chapter['model_fingerprint'] is None
    assert store.db.execute("SELECT rowid FROM compartments_fts WHERE terms MATCH 'semanticresult'").fetchone()[0] == chapter['id']
    assert hist.render(SCOPE) == store.meta(SCOPE)['frozen_session_history'] == initial
    index.assert_called_once_with(SCOPE)
    assert hist.status()['llm_successes'] == 1 and hist.status()['last_error'] is None
    assert not hist.status()['running']


@pytest.mark.parametrize('bad', [RuntimeError('mock credential and response body'),
                                 {'p1': 'incomplete'}, SUMMARY | {'importance': float('nan')},
                                 SUMMARY | {'facts': ['valid', 42]}])
def test_invalid_model_result_falls_back_and_status_is_redacted(setup_historian, bad):
    store, chat, index, make = setup_historian
    hist = make()
    if isinstance(bad, Exception):
        chat.side_effect = bad
    else:
        chat.return_value = bad
    hist.schedule(SCOPE, [row(1, content='private transcript')])
    hist.future.result(timeout=5)
    chapter, = chapters(store)
    assert chapter['title'] == 'private transcript' and chapter['p1'] == 'user: private transcript'
    assert json.loads(chapter['facts']) == [] and chapter['status'] == 'staged'
    assert hist.status() == dict(staged=1, llm_successes=0, llm_fallbacks=1, last_error='summary_failed',
                                 enabled=True, running=False)
    index.assert_called_once_with(SCOPE)


@pytest.mark.parametrize('cfg', [None, CFG | {'enabled': False}, {'enabled': True, 'model': None}])
def test_offline_stage_skips_chat(setup_historian, cfg):
    store, chat, index, make = setup_historian
    hist = make(cfg)
    hist.schedule(SCOPE, [row(1)])
    hist.future.result(timeout=5)
    assert len(chapters(store)) == 1 and not hist.status()['enabled']
    chat.assert_not_called()
    index.assert_called_once_with(SCOPE)


def test_fill_preserves_turns_and_caller_transaction_without_inference(setup_historian):
    store, chat, index, make = setup_historian
    hist = make()
    rows = [row(1, cost=12000), row(2, 'assistant', tool_calls=[{'id': 'call'}]),
            row(3, 'tool'), row(4), row(5, 'assistant')]
    with pytest.raises(RuntimeError, match='rollback'), store.lock, store.db:
        hist.fill(SCOPE, rows)
        assert [(c['start_tag'], c['end_tag']) for c in chapters(store)] == [(1, 3), (4, 5)]
        assert all(c['p1_embedding'] is c['model_fingerprint'] is None and json.loads(c['facts']) == []
                   for c in chapters(store))
        raise RuntimeError('rollback')
    assert not chapters(store)
    assert store.db.execute('SELECT count(*) FROM compartments_fts').fetchone()[0] == 0
    chat.assert_not_called()
    index.assert_not_called()


@pytest.mark.parametrize('change', ['compress', 'recomp'])
def test_late_stage_cannot_cross_changed_coverage_or_generation(setup_historian, change):
    store, chat, index, make = setup_historian
    hist = make()
    started, resume = Event(), Event()

    def wait_for_writer(*_args):
        assert not store.lock._is_owned()
        started.set()
        assert resume.wait(5), 'writer did not finish'
        return SUMMARY

    chat.side_effect = wait_for_writer
    rows = [row(1), row(2, 'assistant'), row(3), row(4, 'assistant'), row(5), row(6, 'assistant')]
    hist.schedule(SCOPE, rows)
    future = hist.future
    try:
        assert started.wait(5)
        assert hist.status()['running']
        assert store.lock.acquire(blocking=False), 'chat_json was called under the DB lock'
        try:
            with store.db:
                if change == 'recomp':
                    hist.rebuild(SCOPE, [])  # Empty rebuild leaves the same coverage watermark.
                else:
                    hist.fill(SCOPE, rows[:2])
                    store.db.execute("UPDATE compartments SET status='materialized' WHERE scope_key=?", (SCOPE,))
                    store.db.execute('UPDATE session_meta SET materialized_up_to_tag=2,view_floor_tag=3 WHERE scope_key=?',
                                     (SCOPE,))
            hist.schedule(SCOPE, rows)
            assert hist.future is future  # An active worker never queues another remote job.
        finally:
            store.lock.release()
    finally:
        resume.set()
        future.result(timeout=5)
    assert [(c['start_tag'], c['end_tag'], c['status']) for c in chapters(store)] == (
        [(1, 2, 'materialized')] if change == 'compress' else [])
    index.assert_not_called()


def test_rebuild_fences_work_queued_before_it_starts(setup_historian):
    store, chat, index, make = setup_historian
    hist = make()
    resume = Event()
    occupying = hist.pool.submit(resume.wait, 5)
    try:
        hist.schedule(SCOPE, [row(1)])
        with store.lock, store.db:
            hist.rebuild(SCOPE, [])
    finally:
        resume.set()
    assert occupying.result(timeout=5)
    hist.future.result(timeout=5)
    assert not chapters(store)
    chat.assert_not_called()
    index.assert_not_called()


def test_fill_replaces_straddling_staged_suffix_without_leaving_gap(setup_historian):
    store, chat, index, make = setup_historian
    hist = make()
    rows = [row(1), row(2, 'assistant'), row(3), row(4, 'assistant'), row(5), row(6, 'assistant')]
    hist.stage(SCOPE, rows)
    assert [(c['start_tag'], c['end_tag']) for c in chapters(store)] == [(1, 4), (5, 6)]
    chat.reset_mock()
    index.reset_mock()
    with store.lock, store.db:
        hist.fill(SCOPE, rows[:2])
        store.db.execute("UPDATE compartments SET status='materialized' WHERE scope_key=?", (SCOPE,))
        store.db.execute('UPDATE session_meta SET materialized_up_to_tag=2,view_floor_tag=3 WHERE scope_key=?', (SCOPE,))
    chapter, = chapters(store)
    assert (chapter['start_tag'], chapter['end_tag'], chapter['status']) == (1, 2, 'materialized')
    assert store.db.execute("SELECT rowid FROM compartments_fts WHERE terms MATCH 'semanticresult'").fetchone() is None
    chat.assert_not_called()
    index.assert_not_called()
    hist.stage(SCOPE, rows)
    assert [(c['start_tag'], c['end_tag']) for c in chapters(store)] == [(1, 2), (3, 6)]


def test_rebuild_restages_archived_ranges_offline_without_materializing(setup_historian):
    store, chat, index, make = setup_historian
    hist = make()
    hist.stage(SCOPE, [row(1), row(2, 'assistant')])
    chat.reset_mock()
    index.reset_mock()
    with store.lock, store.db:
        store.db.execute('UPDATE session_meta SET materialized_up_to_tag=2,view_floor_tag=3 WHERE scope_key=?', (SCOPE,))
        store.db.execute('DELETE FROM compartments WHERE scope_key=?', (SCOPE,))
        hist.rebuild(SCOPE, [row(1), row(2, 'assistant')])
        assert store.db.in_transaction
    chapter, = chapters(store)
    assert (chapter['start_tag'], chapter['end_tag'], chapter['status']) == (1, 2, 'staged')
    assert chapter['p1'] == 'user: text 1 | assistant: text 2'
    assert store.db.execute("SELECT rowid FROM compartments_fts WHERE terms MATCH 'semanticresult'").fetchone() is None
    assert store.meta(SCOPE)['view_floor_tag'] == 3
    chat.assert_not_called()
    index.assert_not_called()


def test_index_failure_is_redacted_and_does_not_undo_staging(setup_historian):
    store, _, index, make = setup_historian
    hist = make()
    index.side_effect = RuntimeError('mock credential')
    hist.schedule(SCOPE, [row(1)])
    hist.future.result(timeout=5)
    assert len(chapters(store)) == 1
    assert hist.status()['last_error'] == 'index_failed'
