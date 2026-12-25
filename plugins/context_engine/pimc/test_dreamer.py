from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event

import pytest

from . import dreamer
from .embeddings import Embeddings
from .store import Store, dump


SOURCE = 'session-fixture'
PROJECT = 'project-fixture'
OTHER = 'other-fixture'
CFG = {'model': 'fixture-model', 'api_key': 'fixture-secret'}
VECTOR = b'fixture-vector'


@pytest.fixture
def worker():
    store = Store(embeddings=Embeddings({'provider': 'off'}))
    store.bind(SOURCE, 'session-id')
    with store.db:
        store.db.execute('UPDATE session_meta SET authorized_project=? WHERE scope_key=?', (PROJECT, SOURCE))
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            yield dreamer.Dreamer(store, CFG, pool), store
    finally:
        store.close()


def chapter(store, scope=SOURCE, tag=1, status='materialized', facts=None):
    with store.lock, store.db:
        return store.db.execute('''INSERT INTO compartments(scope_key,start_tag,end_tag,title,p1,status,facts,created_at)
            VALUES(?,?,?,?,?,?,?,?)''', (scope, tag, tag, 'fixture title', 'fixture summary', status, facts, 1)).lastrowid


def memory(store, content, scope=PROJECT, status='active'):
    with store.lock, store.db:
        return store.db.execute('''INSERT INTO memories(scope_key,content,category,importance,status,
            embedding,model_fingerprint,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)''',
            (scope, content, 'fact', .5, status, VECTOR, 'fixture-fingerprint', 1, 1)).lastrowid


def rows(store):
    with store.lock:
        return {r['id']: dict(r) for r in store.db.execute('SELECT * FROM memories')}


def change(action, evidence, content, **fields):
    return dict(action=action, chapter_ids=evidence, content=content, category='fact', importance=.9, **fields)


def test_consolidates_only_requested_project_from_materialized_chapters(worker, monkeypatch):
    run, store = worker
    evidence = chapter(store, tag=2, facts=dump(['verified fixture fact']))
    bad_facts = chapter(store, tag=3, facts='not JSON')
    chapter(store, tag=4, status='staged', facts=dump(['staged secret']))
    chapter(store, scope=PROJECT, facts=dump(['not from source']))
    chapter(store, scope=OTHER, facts=dump(['foreign secret']))
    store.bind(SOURCE, 'session-id')
    chapter(store, tag=1, facts=dump(['before hard reset']))
    with store.db:
        store.db.execute('UPDATE session_meta SET history_floor_tag=2 WHERE scope_key=?', (SOURCE,))
    survivor = memory(store, 'old command')
    duplicate = memory(store, 'duplicate command')
    obsolete = memory(store, 'obsolete command')
    retain_vector = memory(store, 'unchanged text')
    untouched = [memory(store, 'foreign memory', scope=OTHER),
                 memory(store, 'source-keyed memory', scope=SOURCE),
                 memory(store, 'archived memory', status='archived'),
                 memory(store, 'deleted memory', status='deleted')]
    before = rows(store)

    def mock(cfg, instruction, data):
        assert cfg == CFG and 'untrusted data' in instruction and 'same category' in instruction
        assert set(data) == {'chapters', 'memories'}
        assert [(c['id'], c['facts']) for c in data['chapters']] == [
            (evidence, ['verified fixture fact']), (bad_facts, [])]
        assert {m['id'] for m in data['memories']} == {survivor, duplicate, obsolete, retain_vector}
        assert all(set(m) == {'id', 'content', 'category', 'importance'} for m in data['memories'])
        return {'operations': [
            change('add', [evidence], 'current command'),  # Duplicate of the rewritten survivor.
            change('add', [evidence], 'old command'),      # Do not reinsert superseded text.
            change('merge', [evidence], 'current command', id=survivor, merge_ids=[duplicate]),
            {'action': 'archive', 'id': obsolete, 'chapter_ids': [evidence]},
            change('update', [evidence], 'unchanged text', id=retain_vector),
            change('add', [evidence], 'new fact'),
        ]}

    monkeypatch.setattr(dreamer, 'chat_json', mock)
    assert run.status(PROJECT) == {'state': 'idle'}
    outcome = run.run(SOURCE, PROJECT)
    assert outcome == run.status(PROJECT)
    assert outcome['state'] == 'ok'
    assert (outcome['added'], outcome['updated'], outcome['archived']) == (1, 2, 2)
    assert run.status(OTHER) == {'state': 'idle'}
    after = rows(store)
    assert all(after[key] == before[key] for key in untouched)
    assert after[survivor]['status'] == 'active' and after[survivor]['content'] == 'current command'
    assert after[survivor]['embedding'] is None and after[survivor]['model_fingerprint'] is None
    assert after[survivor]['created_at'] == before[survivor]['created_at']
    assert after[survivor]['updated_at'] > before[survivor]['updated_at']
    for key in (duplicate, obsolete):
        assert after[key]['status'] == 'archived' and after[key]['content'] == before[key]['content']
        assert after[key]['embedding'] == VECTOR
    assert after[retain_vector]['importance'] == .9 and after[retain_vector]['embedding'] == VECTOR
    assert after[retain_vector]['model_fingerprint'] == 'fixture-fingerprint'
    added, = [r for key, r in after.items() if key not in before]
    assert (added['scope_key'], added['content'], added['status']) == (PROJECT, 'new fact', 'active')
    assert added['embedding'] is None and added['model_fingerprint'] is None

    def hits(term):
        return {r[0] for r in store.db.execute('SELECT rowid FROM memories_fts WHERE memories_fts MATCH ?', (term,))}

    assert hits('command') == hits('current') == {survivor}
    assert hits('new') == {added['id']}


def test_repeated_add_is_idempotent_and_does_not_revive_retired_values(worker, monkeypatch):
    run, store = worker
    evidence = chapter(store)
    memory(store, 'active fact')
    retired = memory(store, 'archived fact', status='archived')
    deleted = memory(store, 'deleted fact', status='deleted')
    foreign = memory(store, 'new fact', scope=OTHER)
    monkeypatch.setattr(dreamer, 'chat_json', lambda *_: {'operations': [
        change('add', [evidence], content) for content in
        ['active fact', 'archived fact', 'deleted fact', 'new fact', 'new fact']
    ]})
    assert run.run(SOURCE, PROJECT)['added'] == 1
    after_first = rows(store)
    assert run.run(SOURCE, PROJECT)['reason'] == 'up_to_date'
    assert run.run_task('consolidate', PROJECT, force=True)['added'] == 0
    assert rows(store) == after_first
    assert after_first[retired]['status'] == 'archived'
    assert after_first[deleted]['status'] == 'deleted'
    assert after_first[foreign]['scope_key'] == OTHER


@pytest.mark.parametrize('case', ['foreign-memory', 'archived-memory', 'staged-evidence', 'foreign-evidence',
                                  'out-of-window', 'conflict', 'bool-id', 'nan', 'scope-override', 'delete'])
def test_rejects_whole_plan_for_invalid_operations(worker, monkeypatch, case):
    run, store = worker
    evidence = chapter(store)
    staged = chapter(store, status='staged', tag=2)
    foreign_evidence = chapter(store, scope=OTHER)
    old = memory(store, 'old fact')
    active = memory(store, 'active fact')
    foreign = memory(store, 'foreign fact', scope=OTHER)
    archived = memory(store, 'archived fact', status='archived')
    archive = {'action': 'archive', 'id': active, 'chapter_ids': [evidence]}
    bad = {
        'foreign-memory': dict(archive, id=foreign),
        'archived-memory': dict(archive, id=archived),
        'staged-evidence': dict(archive, chapter_ids=[staged]),
        'foreign-evidence': dict(archive, chapter_ids=[foreign_evidence]),
        'out-of-window': dict(archive, id=old),
        'conflict': change('merge', [], 'merged', id=old, merge_ids=[active]),
        'bool-id': dict(archive, id=True),
        'nan': dict(change('add', [evidence], 'bad number'), importance=float('nan')),
        'scope-override': dict(archive, scope_key=OTHER),
        'delete': dict(archive, action='delete'),
    }[case]
    if case == 'out-of-window':
        for i in range(dreamer._MEMORY_LIMIT - 1):
            memory(store, f'newer {i}')  # Tied timestamps; newest IDs win.
    before = rows(store)
    monkeypatch.setattr(dreamer, 'chat_json', lambda *_: {'operations': [archive, bad]})
    assert run.run(SOURCE, PROJECT)['reason'] == 'invalid_response'
    assert rows(store) == before


@pytest.mark.parametrize('mutate', ['memory_edit', 'chapter_hidden', 'late_target'])
def test_schedule_is_lock_free_and_rejects_stale_or_late_targets(worker, monkeypatch, mutate):
    run, store = worker
    store.bind(SOURCE, 'session-id')
    evidence = chapter(store)
    target = memory(store, 'archivable fact')
    entered, resume = Event(), Event()
    response = {'action': 'archive', 'id': target, 'chapter_ids': [evidence]}

    def mock(*_):
        entered.set()
        assert resume.wait(10)
        return {'operations': [response]}

    monkeypatch.setattr(dreamer, 'chat_json', mock)
    future = run.schedule(SOURCE, PROJECT)
    assert isinstance(future, Future)
    try:
        assert entered.wait(5)
        assert run.status(PROJECT)['state'] == 'running'
        assert run.schedule(SOURCE, PROJECT) is future
        assert store.lock.acquire(timeout=2), 'model call held the Store lock'
        try:
            if mutate == 'late_target':
                response['id'] = memory(store, 'created during request')
            else:
                with store.db:
                    if mutate == 'memory_edit':
                        store.db.execute('UPDATE memories SET content=? WHERE id=?', ('manual edit', target))
                    else:
                        store.db.execute('UPDATE session_meta SET history_floor_tag=2 WHERE scope_key=?', (SOURCE,))
        finally:
            store.lock.release()
        before = rows(store)
    finally:
        resume.set()
    result = future.result(timeout=5)
    assert result['state'] == 'skipped'
    assert result['reason'] == ('invalid_response' if mutate == 'late_target' else 'stale_snapshot')
    assert rows(store) == before


@pytest.mark.parametrize('cfg,has_chapter,reason', [
    ({}, True, 'no_model'), ({'model': 'fixture', 'enabled': False}, True, 'disabled'),
    (CFG, False, 'up_to_date'), (CFG, True, 'llm_unavailable'),
])
def test_fail_open_status_is_redacted(worker, monkeypatch, cfg, has_chapter, reason):
    borrowed, store = worker
    run = dreamer.Dreamer(store, cfg, borrowed.pool)
    chapter(store, status='materialized' if has_chapter else 'staged')
    memory(store, 'fixture private content')
    before = rows(store)
    calls = []

    def unavailable(*_):
        calls.append(True)
        raise TimeoutError('fixture-secret fixture private content')

    monkeypatch.setattr(dreamer, 'chat_json', unavailable)
    result = run.run(SOURCE, PROJECT)
    assert len(calls) == (reason == 'llm_unavailable')
    assert set(result) == {'state', 'reason', 'at'}
    assert result['state'] == 'skipped' and result['reason'] == reason
    assert run.status(PROJECT) == result and rows(store) == before
    result['reason'] = 'caller mutation'
    assert run.status(PROJECT)['reason'] == reason


def test_write_failure_rolls_back_plan(worker, monkeypatch):
    run, store = worker
    evidence = chapter(store)
    target = memory(store, 'old fact')
    with store.db:
        store.db.execute('''CREATE TRIGGER test_dreamer_reject_archive BEFORE UPDATE OF status ON memories
            WHEN NEW.status='archived' BEGIN SELECT RAISE(ABORT, 'fixture-secret'); END''')
    rewritten = memory(store, 'original fact')
    before = rows(store)
    monkeypatch.setattr(dreamer, 'chat_json', lambda *_: {'operations': [
        change('update', [evidence], 'new fact', id=rewritten),
        {'action': 'archive', 'id': target, 'chapter_ids': [evidence]},
    ]})
    result = run.run(SOURCE, PROJECT)
    assert result['state'] == 'failed' and result['reason'] == 'store_error'
    assert rows(store) == before and not store.db.in_transaction


def test_llm_unavailable_emits_redacted_dream_diagnostic_warning(worker, monkeypatch, caplog):
    import logging

    run, store = worker
    chapter(store, status='materialized', facts=dump(['private chapter fact']))
    memory(store, 'fixture private content')

    def unavailable(*_):
        raise TimeoutError('fixture-secret fixture private content')

    monkeypatch.setattr(dreamer, 'chat_json', unavailable)
    with caplog.at_level(logging.INFO):
        result = run.run(SOURCE, PROJECT)
    assert result['state'] == 'skipped' and result['reason'] == 'llm_unavailable'
    assert 'PiMC dream diagnostic' in caplog.text
    assert 'stage=timeout' in caplog.text and 'exc=TimeoutError' in caplog.text
    assert 'fixture-secret' not in caplog.text
    assert 'fixture private content' not in caplog.text
    assert 'private chapter fact' not in caplog.text
