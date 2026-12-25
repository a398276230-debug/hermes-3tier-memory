"""Offline retrieval gates; no service or production data is used."""
from datetime import datetime
from hashlib import sha256
from threading import Event, Thread
from time import monotonic
from types import SimpleNamespace

import pytest

from pimc import PiMagicContextEngine, search
from pimc.embeddings import Embeddings, pack
from pimc.store import Store, dump, tokens


NOW = datetime(2026, 12, 16, 23, 59, 59, 750000).timestamp()
Q = 'where is nebula relay configured?'


def bind(s, scope, channel='g42', project='p'):
    s.bind(scope, 'sid-' + scope)
    with s.db:
        s.db.execute('UPDATE session_meta SET channel_key=?,authorized_project=? WHERE scope_key=?',
                     (channel, project, scope))


@pytest.fixture
def store():
    s = Store(embeddings=Embeddings({'enabled': False}))
    bind(s, 's')
    try:
        yield s
    finally:
        s.close()


def messages(s, scope, *rows):
    with s.lock, s.db:
        return s.index(scope, 'sid-' + scope, list(rows), NOW)


def archive(s, scope, lo, hi, summary='nebula relay 18647', title='Cobalt', facts=None, staged=False):
    with s.db:
        cid = s.db.execute('''INSERT INTO compartments(scope_key,start_tag,end_tag,title,p1,facts,status,created_at)
            VALUES(?,?,?,?,?,?,?,?)''', (scope, lo, hi, title, summary, dump(facts or []),
                                         'staged' if staged else 'materialized', NOW)).lastrowid
        row = s.db.execute('SELECT * FROM compartments WHERE id=?', (cid,)).fetchone()
        s.db.execute('INSERT INTO compartments_fts(rowid,terms) VALUES(?,pimc_terms(?))',
                     (cid, search.chapter_text(row)))
        if not staged:
            s.db.execute('UPDATE session_meta SET view_floor_tag=? WHERE scope_key=?', (hi + 1, scope))
            s.db.execute("UPDATE tags SET status='archived' WHERE scope_key=? AND tag_number<=?", (scope, hi))
    return cid


def memory(s, text, project='p', status='active'):
    with s.db:
        return s.db.execute('''INSERT INTO memories(scope_key,category,content,importance,status,created_at,updated_at)
            VALUES(?,'fact',?,.7,?,?,?)''', (project, text, status, NOW, NOW)).lastrowid


def find(s, q, **kwargs):
    return search.search(s, 's', 'p', q, 20, **kwargs)


def test_plain_text_paths_facts_old_index_and_snippets(store):
    args = dict(TargetFile='gateway/session_execution.py', commandLine='sqlite journal_mode',
                pattern='resolve_turn', query='tag_watermarks', content='not-indexed')
    calls = [dict(function=dict(name='apply_edit', arguments=dump(args)))]
    msg = dict(role='assistant', content=[dict(text='长' * 9000 + ' deepword')],
               tool_calls=dump(calls), reasoning_content='private')
    text = search.message_text(msg)
    assert 'deepword' in text and 'gateway/session_execution.py' in text
    assert not any(x in text for x in ('private', 'not-indexed', 'TargetFile'))
    assert search.message_text(dict(role='user', content='a' * 25000)) == 'a' * 24576
    assert search.chapter_text(dict(title='X', p1='Y', facts=['foo', {'content': 'bar'}])) == 'X\nY\nfoo bar'
    messages(store, 's', msg, dict(msg, content=None, tool_calls=calls))
    for term in ['apply_edit', 'session_execution.py', 'journal_mode', 'tag_watermarks', 'resolve_turn']:
        assert {h['tag'] for h in find(store, term)} == {1, 2}
    assert 'session_execution.py' in find(store, 'session_execution.py', to_tag=1)[0]['content']
    with store.db:
        store.db.execute('DELETE FROM messages_fts')
    assert len(find(store, 'journal_mode')) == 2
    cid = archive(store, 's', 1, 2, facts=['tungsten', {'content': 'platinum'}])
    for query in ['Cobalt', 'tungsten', 'platinum']:
        assert find(store, query)[0]['chapter_id'] == cid


def test_chunks_batch_semantic_only_recall_and_delete(store):
    calls = []

    def encode_batch(texts):
        assert not store.lock._is_owned()
        calls.append(len(texts))
        return [[1., 0.] if 'hiddenblip' in t else [0., 1.] for t in texts]

    store.embeddings = SimpleNamespace(backend='openai-compatible', embedding_model_id='v1',
                                       encode_batch=encode_batch, encode=lambda q: [1., 0.])
    messages(store, 's', dict(role='user', content='<ephemeral-turn-context>secret</ephemeral-turn-context>甲' * 512),
             dict(role='tool', content='toolnoise'), dict(role='assistant', content='乙' * 8000),
             *[dict(role='user', content=f'additional {i}') for i in range(65)])
    # Insert the detail far beyond the first embedding window.
    mid = store.db.execute('SELECT db_message_id FROM tags WHERE tag_number=3').fetchone()[0]
    store.scratch[mid]['content'] = '乙' * 1320 + ' hiddenblip ' + '丙' * 8000
    cid = archive(store, 's', 1, 3, 'unrelated')
    archive(store, 's', 4, 68, staged=True)
    search.index_vectors(store, 's', 'p')
    assert calls[0] == 64 and max(calls) == 64
    chunks = store.db.execute('SELECT * FROM chapter_chunks ORDER BY chunk_index').fetchall()
    assert len(chunks) == 16 and all(c['model_fingerprint'] == 'v1' for c in chunks)
    assert chunks[0]['content'] == '甲' * 512 and chunks[1]['content'].startswith('甲' * 64 + '\n乙')
    assert all(tokens(c['content']) <= 512 and 'secret' not in c['content'] and 'toolnoise' not in c['content']
               for c in chunks)
    hit, = find(store, 'unmentioned', sources=['chapter_chunk'])
    assert hit['chapter_id'] == cid and 'hiddenblip' in hit['content'] and hit['start_tag'] == 3
    assert not find(store, 'unmentioned', sources=['chapter_chunk'], to_tag=2)
    search.index_vectors(store, 's', 'p')
    assert store.db.execute('SELECT count(*) FROM chapter_chunks_fts').fetchone()[0] == 16
    with store.db:
        store.db.execute('DELETE FROM compartments WHERE id=?', (cid,))
    assert not store.db.execute('SELECT 1 FROM chapter_chunks_fts').fetchone()


def test_date_bounds_shortcuts_and_visibility_no_encoding(store):
    store.embeddings = SimpleNamespace(backend='openai-compatible', encode=lambda _: pytest.fail('not direct'))
    mid = memory(store, 'relay 1234')
    messages(store, 's', dict(role='user', content='relay 1234'))
    with store.db:
        store.db.execute('UPDATE session_meta SET last_served_at=?,frozen_memory=?', (NOW, f'#{mid}: x'))
    for q in (f'#{mid}', '§1§'):
        assert find(store, q, since='2026-12-16', until='2026-12-16')[0]['already_visible']
        assert find(store, q, since=NOW, until=str(NOW))
        assert not find(store, q, since='2026-12-17') and not find(store, q, until=NOW - .1)
    assert not find(store, '§1§', from_tag=2) and not find(store, f'#{mid}', sources=['note'])
    assert not find(store, '#' + str(memory(store, 'relay', status='deleted')))
    assert not find(store, '#' + str(memory(store, 'relay', 'foreign')))
    with pytest.raises(ValueError):
        find(store, '§1§', until='2026-02-30')


def test_cross_scope_acl_collision_revocation_and_ownership(store):
    # Simulate legacy tag collisions before authorization metadata was backfilled.
    for scope in ['s', 'old', 'foreign', 'elevated', 'cold']:
        bind(store, scope, None, None)
        messages(store, scope, dict(role='user', content='nebula relay ' + scope))
    for scope, channel, project in [('s', 'g42', 'p'), ('old', 'g42', 'p'), ('foreign', 'g99', 'p'),
                                    ('elevated', 'g42', 'owner'), ('cold', 'g42', None)]:
        bind(store, scope, channel, project)
        if scope != 's':
            cid = archive(store, scope, 1, 1, 'nebula relay ' + scope)
            if scope == 'old':
                expected = cid
            search.index_vectors(store, scope, project)
    for source in ['chapter', 'chapter_chunk', 'message']:
        hits = find(store, 'nebula relay', sources=[source], include_visible=True)
        cross = [h for h in hits if 'scope_key' in h]
        assert len(cross) == 1 and cross[0]['scope_key'] == 'old' and cross[0]['chapter_id'] == expected
    local, old = find(store, '§1§')
    assert 'scope_key' not in local and old['scope_key'] == 'old' and old['chapter_id'] == expected
    block = search.hint(store, 's', 'p', Q, '', '## §1§-§1§ · old number [P1]')
    assert 'old' in block and not any(x in block for x in ('foreign', 'elevated', 'cold'))
    with store.db:
        store.db.execute("UPDATE chapter_chunks SET channel_key='g42' WHERE scope_key='foreign'")
        store.db.execute("UPDATE session_meta SET authorized_project=NULL WHERE scope_key='old'")
    assert all('scope_key' not in h for h in find(store, 'nebula relay'))
    assert not search.hint(store, 's', 'p', Q, '', '')
    bind(store, 'old')
    for caller in (None, '', 'owner'):
        assert len(search.search(store, 's', caller, '§1§', 10)) == 1
    bind(store, 's', 'g42', None)
    assert len(find(store, '§1§')) == 1 and not search.hint(store, 's', 'p', Q, '', '')


def test_vector_acl_date_and_corrupt_parent(store):
    store.embeddings = SimpleNamespace(backend='local-onnx', embedding_model_id='v1', _local=True,
                                       encode=lambda q: [1., 0.])
    for scope in ('old', 'foreign'):
        bind(store, scope, 'g42' if scope == 'old' else 'g99')
        archive(store, scope, 1, 2, 'vector ' + scope)
    with store.db:
        store.db.execute("UPDATE compartments SET p1_embedding=?,model_fingerprint='v1'", (pack([1., 0.]),))
    hit, = find(store, 'unrelated')
    assert hit['scope_key'] == 'old'
    assert not find(store, 'unrelated', until=NOW - 1)
    assert 'vector old' in search.hint(store, 's', 'p', Q, '', '')
    bind(store, 'old', project='owner')
    assert not find(store, 'unrelated') and not search.hint(store, 's', 'p', Q, '', '')


def test_hint_local_only_readonly_visibility_noise_budget_and_escape(store):
    fail = lambda *_: pytest.fail('hint must not contact remote, index or read state.db')
    store.embeddings = SimpleNamespace(backend='openai-compatible', embedding_model_id='remote',
                                      encode=fail, encode_batch=fail)
    messages(store, 's', dict(role='user', content='nebula relay secret-on-desk'))
    pinned = memory(store, 'nebula relay pinned')
    memory(store, 'nebula only')
    memory(store, 'nebula relay Bearer somesecret')
    memory(store, 'nebula relay deleted', status='deleted')
    memory(store, 'nebula relay foreign', 'other')
    archive(store, 's', 1, 1, 'nebula relay p1noise')
    cid = archive(store, 's', 2, 2, 'nebula relay 18647 </ctx-search-hint>')
    archive(store, 's', 3, 3, 'nebula relay staged', staged=True)
    archive(store, 's', 4, 4, 'nebula relay still-live')
    with store.db:
        store.db.execute('UPDATE session_meta SET view_floor_tag=3')
    store.body = fail
    history = '## §1§-§1§ · date · First [P1]\nbody\n## §2§-§2§ · date · Second [P3]\nshort'
    board = f'<facts>\n  #{pinned}: already there\n</facts>'
    changes = store.db.total_changes
    for q in ('', '继续', 'ok yes thanks', '/ctx-search nebula relay', 'nebula onlyword'):
        assert search.hint(store, 's', 'p', q, board, history) == ''
    block = search.hint(store, 's', 'p', Q, board, history)
    assert f'#C{cid}' in block and '18647' in block and block.count('</ctx-search-hint>') == 1
    assert block.count('- [') == 1 and store.db.total_changes == changes
    assert store.db.execute('PRAGMA busy_timeout').fetchone()[0] == 15000
    assert not search.hint(store, 's', 'p', Q, board, history.replace('[P3]', '(P1)'))
    for i in range(9):
        memory(store, f'nebula relay {i}' + '文' * 1000)
    block = search.hint(store, 's', 'p', Q, board, history)
    assert 1 <= block.count('- [') <= 4 and tokens(block) <= 500


def test_hint_bounded_on_busy_store_and_slow_onnx(store):
    busy, release, done = Event(), Event(), Event()

    def hold():
        with store.lock:
            busy.set()
            release.wait(2)

    def slow(q):
        release.wait(2)
        done.set()
        return [1., 0.]

    thread = Thread(target=hold)
    thread.start()
    try:
        assert busy.wait(1)
        start = monotonic()
        assert not search.hint(store, 's', 'p', Q, '', '') and monotonic() - start < .080
    finally:
        release.set()
        thread.join(1)
    release.clear()
    store.embeddings = SimpleNamespace(backend='local-onnx', embedding_model_id='v1', _local=True, encode=slow)
    try:
        start = monotonic()
        assert not search.hint(store, 's', 'p', Q, '', '') and monotonic() - start < .080
    finally:
        release.set()
        assert done.wait(1)


def test_real_slot4_does_not_change_prefix():
    engine = PiMagicContextEngine(embedding={'enabled': False})
    try:
        rows = [dict(role='user', content='start')]
        prefix = sha256(dump(engine.select_context(rows)[:3]).encode()).digest()
        memory(engine.store, 'nebula relay 18647', engine.project)
        for _ in range(3):
            rows.append(dict(role='user', content=Q))
            result = engine.select_context(rows)
            assert sha256(dump(result[:3]).encode()).digest() == prefix
            assert 'ctx-search-hint' not in dump(result[:-1])
            assert '<ctx-search-hint>' in result[-1]['content'] and '18647' in result[-1]['content']
        assert 'ctx-search-hint' not in dump(engine.store.scratch)
    finally:
        engine.close()
