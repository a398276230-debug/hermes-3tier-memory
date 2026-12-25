"""Offline coverage for the project embedding API, with a real indexing thread."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event, get_ident
from types import SimpleNamespace

import pytest

from pimc import embed_drain
from pimc.embeddings import pack
from pimc.store import Store, dump, embedding


PROJECT = dump(['qq:private:42', False, True])
OTHER = dump(['qq:private:42', True, True])
FINGERPRINT = 'test-model:v1'
OLD = pack([.6, .8])
KINDS = ('memories', 'compartments', 'chapter_chunks')


class FakeEmbeddings:
    backend = 'openai-compatible'
    embedding_model_id = FINGERPRINT

    def __init__(self):
        self.calls = []
        self.fail = False
        self.before_encode = lambda: None

    def check_fingerprints(self, fingerprints):
        pass

    def encode_batch(self, texts):
        self.calls.append(tuple(texts))
        self.before_encode()
        if self.fail:
            raise RuntimeError('temporary embedding failure')
        return [embedding(text) for text in texts]


def memory(db, text, project=PROJECT, state='active'):
    return db.execute('''INSERT INTO memories(scope_key,content,category,importance,status,created_at,updated_at)
        VALUES(?,?,'fact',.8,?,1,1)''', (project, text, state)).lastrowid


def chapter(db, scope, channel, text, *, state='materialized', tag=1):
    cid = db.execute('''INSERT INTO compartments(scope_key,start_tag,end_tag,status,title,p1,facts,created_at)
        VALUES(?,?,?,?,?,?,?,1)''', (scope, tag, tag, state, text, 'Detailed summary',
                                   dump([{'content': 'A fact', 'category': 'decision'}]))).lastrowid
    kid = db.execute('''INSERT INTO chapter_chunks(compartment_id,scope_key,channel_key,chunk_index,
        start_tag,end_tag,content,created_at) VALUES(?,?,?,0,?,?,?,1)''',
        (cid, scope, channel, tag, tag, f'{text} window')).lastrowid
    return cid, kid


def engine_for(store, pool, scope='s1'):
    def unexpected_dream_project():
        pytest.fail('embedding maintenance used the dream project')

    return SimpleNamespace(store=store, runtime=SimpleNamespace(index_pool=pool), scope=scope,
                           session_id=f'session-{scope}', project=PROJECT,
                           dream_project=unexpected_dream_project)


@pytest.fixture
def engine():
    store = Store(embeddings=FakeEmbeddings())
    try:
        with store.db:
            for scope, channel, project in [('s1', 'route', PROJECT), ('s2', 'other-route', PROJECT),
                                            ('foreign', 'route', OTHER), ('cold', 'route', None)]:
                store.bind(scope, f'session-{scope}')
                store.db.execute('UPDATE session_meta SET channel_key=?,authorized_project=? WHERE scope_key=?',
                                 (channel, project, scope))
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='embed-test') as pool:
            yield engine_for(store, pool)
    finally:
        store.close()


def flush(engine):
    engine.runtime.index_pool.submit(lambda: None).result(timeout=5)


def counts(total, compatible, null, old, coverage):
    return dict(total=total, compatible=compatible, null=null, old_fingerprint=old, coverage=coverage)


@pytest.mark.parametrize('peer_channel', ['route', 'other-route'], ids=['same-route', 'cross-route'])
def test_status_and_drain_cover_the_full_project_and_match_index_text(engine, peer_channel):
    db = engine.store.db
    model = engine.store.embeddings
    with db:
        memory(db, 'missing memory')
        memory(db, 'old memory')
        memory(db, 'compatible memory')
        memory(db, 'deleted memory', state='deleted')
        memory(db, 'foreign memory', project=OTHER)
        db.execute('UPDATE memories SET embedding=?,model_fingerprint=? WHERE content=?',
                   (OLD, FINGERPRINT, 'compatible memory'))
        db.execute('UPDATE memories SET embedding=? WHERE content=?', (OLD, 'old memory'))
        chapter(db, 's1', 'route', 'Here')
        db.execute("UPDATE session_meta SET channel_key=? WHERE scope_key='s2'", (peer_channel,))
        cid, kid = chapter(db, 's2', peer_channel, 'Peer')
        chapter(db, 's1', 'route', 'Staged', state='staged', tag=2)
        chapter(db, 'foreign', 'route', 'Foreign')
        chapter(db, 'cold', 'route', 'Cold')
        db.execute("UPDATE compartments SET p1_embedding=?,model_fingerprint='old' WHERE id=?", (OLD, cid))
        db.execute("UPDATE chapter_chunks SET embedding=?,model_fingerprint='old' WHERE id=?", (OLD, kid))

    before = embed_drain.status(engine)
    assert before['authorized'] is True
    assert before['memories'] == counts(3, 1, 1, 1, 1 / 3)
    for kind in KINDS[1:]:
        assert before[kind] == counts(2, 0, 1, 1, 0)
    assert model.calls == []

    queued = embed_drain.drain(engine)
    assert queued['queued'] is True and queued['deduplicated'] is False
    flush(engine)
    expected_texts = ['missing memory', 'old memory', 'Here\nDetailed summary\nA fact',
                      'Peer\nDetailed summary\nA fact', 'Here window', 'Peer window']
    assert sorted(text for batch in model.calls for text in batch) == sorted(expected_texts)
    after = embed_drain.status(engine)
    assert after['memories'] == counts(3, 3, 0, 0, 1)
    for kind in KINDS[1:]:
        assert after[kind] == counts(2, 2, 0, 0, 1)
    for table, column, text_column, keys in [
        ('memories', 'embedding', 'content', expected_texts[:2]),
        ('compartments', 'p1_embedding', 'title', ['Here', 'Peer']),
        ('chapter_chunks', 'embedding', 'content', expected_texts[4:]),
    ]:
        rows = dict(db.execute(f'SELECT {text_column},{column} FROM {table}'))
        for key in keys:
            text = f'{key}\nDetailed summary\nA fact' if table == 'compartments' else key
            assert rows[key] == pack(embedding(text))
        excluded = set(rows) - set(keys) - {'compatible memory'}
        assert all(rows[key] is None for key in excluded)
    assert db.execute("SELECT embedding FROM memories WHERE content='compatible memory'").fetchone()[0] == OLD


@pytest.mark.parametrize('scope', ['foreign', 'cold'])
def test_current_scope_must_be_authorized(engine, scope):
    with engine.store.db:
        memory(engine.store.db, 'private project contents')
    engine.scope, engine.session_id = scope, f'session-{scope}'
    status = embed_drain.status(engine)
    assert status['authorized'] is False
    assert all(status.get(kind, {}).get('total', 0) == 0 for kind in KINDS)
    result = embed_drain.drain(engine)
    assert result['authorized'] is False and result['queued'] is False
    flush(engine)
    assert engine.store.embeddings.calls == []


def test_same_project_deduplicates_across_sessions_during_unlocked_inference(engine):
    store = engine.store
    started, release = Event(), Event()
    worker_threads = []

    def pause():
        worker_threads.append(get_ident())
        started.set()
        if not release.wait(5):
            raise TimeoutError('test did not release the embedding worker')

    store.embeddings.before_encode = pause
    with store.db:
        memory(store.db, 'in flight')
    pool_thread = engine.runtime.index_pool.submit(get_ident).result(timeout=5)
    peer = SimpleNamespace(**(vars(engine) | dict(scope='s2', session_id='session-s2')))
    try:
        assert embed_drain.drain(engine)['queued'] is True
        assert started.wait(2)
        assert worker_threads == [pool_thread]
        assert pool_thread != get_ident()
        assert store.lock.acquire(timeout=1), 'inference held the store lock'
        store.lock.release()
        duplicate = embed_drain.drain(peer)
        assert duplicate['queued'] is False and duplicate['deduplicated'] is True
        # The original request object may detach while the shared runtime stays open.
        engine.store = None
        engine.scope, engine.session_id, engine.project = 'foreign', 'session-foreign', OTHER
    finally:
        release.set()
    flush(peer)
    assert embed_drain.status(peer)['memories']['compatible'] == 1
    assert store.embeddings.calls == [('in flight',)]


def test_failed_run_can_retry_with_the_same_model(engine):
    store = engine.store
    with store.db:
        mid = memory(store.db, 'retry me')
        store.db.execute("UPDATE memories SET embedding=?,model_fingerprint='old' WHERE id=?", (OLD, mid))
    model = store.embeddings
    model.fail = True
    assert embed_drain.drain(engine)['queued'] is True
    flush(engine)
    assert embed_drain.status(engine)['memories'] == counts(1, 0, 0, 1, 0)
    model.fail = False
    assert embed_drain.drain(engine)['queued'] is True
    flush(engine)
    assert model.calls == [('retry me',), ('retry me',)]
    assert embed_drain.status(engine)['memories'] == counts(1, 1, 0, 0, 1)


@pytest.mark.parametrize('change', ['content', 'model', 'caller_authority', 'peer_authority', 'parent_status'])
def test_inflight_results_are_discarded_after_invalidation(engine, change):
    store = engine.store
    started, release = Event(), Event()

    def pause():
        started.set()
        if not release.wait(5):
            raise TimeoutError('test did not release the embedding worker')

    store.embeddings.before_encode = pause
    with store.db:
        store.db.execute("UPDATE session_meta SET channel_key='route' WHERE scope_key='s2'")
        cid, kid = chapter(store.db, 's2', 'route', 'Changing')
        store.db.execute('UPDATE compartments SET p1_embedding=?,model_fingerprint=? WHERE id=?',
                         (OLD, FINGERPRINT, cid))
        store.db.execute("UPDATE chapter_chunks SET embedding=?,model_fingerprint='old' WHERE id=?", (OLD, kid))
    try:
        assert embed_drain.drain(engine)['queued'] is True
        assert started.wait(2)
        assert store.lock.acquire(timeout=1), 'inference held the store lock'
        try:
            with store.db:
                if change == 'content':
                    store.db.execute("UPDATE chapter_chunks SET content='new content' WHERE id=?", (kid,))
                elif change == 'model':
                    store.embeddings = FakeEmbeddings()
                    store.embeddings.embedding_model_id = 'test-model:v2'
                elif change == 'parent_status':
                    store.db.execute("UPDATE compartments SET status='staged' WHERE id=?", (cid,))
                else:
                    scope = 's1' if change == 'caller_authority' else 's2'
                    store.db.execute('UPDATE session_meta SET authorized_project=? WHERE scope_key=?', (OTHER, scope))
        finally:
            store.lock.release()
    finally:
        release.set()
    flush(engine)
    row = store.db.execute('SELECT embedding,model_fingerprint FROM chapter_chunks WHERE id=?', (kid,)).fetchone()
    assert tuple(row) == (OLD, 'old')


def test_fallback_preserves_real_vector_and_fills_missing(engine):
    store = engine.store
    with store.db:
        mid = memory(store.db, 'real vector')
        store.db.execute('UPDATE memories SET embedding=?,model_fingerprint=? WHERE id=?', (OLD, FINGERPRINT, mid))
        memory(store.db, 'missing vector')
    store.embeddings.backend = 'local-hash-fallback'
    store.embeddings.embedding_model_id = 'legacy-hash-512'
    assert embed_drain.drain(engine)['queued'] is True
    flush(engine)
    rows = {text: (blob, fp) for text, blob, fp in store.db.execute(
        'SELECT content,embedding,model_fingerprint FROM memories')}
    assert rows['real vector'] == (OLD, FINGERPRINT)
    assert rows['missing vector'] == (pack(embedding('missing vector')), 'legacy-hash-512')
