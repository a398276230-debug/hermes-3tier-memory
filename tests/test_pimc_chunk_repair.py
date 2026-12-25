"""A materialized chapter without any windows is not 100% indexed."""
import json

import pytest

from pimc import PiMagicContextEngine
from pimc.commands import dispatch
from pimc.embeddings import Embeddings


def enabled(monkeypatch):
    model = Embeddings({'provider': 'openai-compatible', 'model': 'test'})
    monkeypatch.setattr(model, 'encode_batch', lambda texts: [[1., 0.] for _ in texts])
    return model


def reset(engine, sid, project, mode='fold'):
    engine.on_session_start(sid, scope_key=project)
    engine.select_context([dict(role='user' if i % 2 == 0 else 'assistant',
                                content=f'{sid} indexed transcript {i}') for i in range(20)])
    engine.on_session_reset(sid, mode=mode)


def wait(engine):
    engine.runtime.index_pool.submit(lambda: None).result(timeout=5)


def test_drain_after_off_repairs_all_authorized_scopes_not_foreign(tmp_path, monkeypatch):
    e = PiMagicContextEngine(tmp_path / 'p.db', embedding={'provider': 'off'}, historian={'enabled': False})
    try:
        for sid, project in [('s1', 'work'), ('other', 'foreign'), ('s2', 'work')]:
            reset(e, sid, project)
        e.store.embeddings = enabled(monkeypatch)
        before = json.loads(dispatch(e, 'ctx-embed', 'status'))
        assert before['compartments']['total'] == 2
        assert before['chapter_chunks']['total'] == 0
        assert before['chapter_chunks']['coverage'] != 1.
        assert before['unchunked_chapters'] == 2
        db = e.store.db
        assert not db.execute('SELECT 1 FROM chapter_chunks').fetchone()
        assert json.loads(dispatch(e, 'ctx-embed', 'drain'))['queued']
        wait(e)
        after = json.loads(dispatch(e, 'ctx-embed', 'status'))
        assert after['unchunked_chapters'] == 0
        assert after['chapter_chunks']['total'] >= 2
        for kind in ['memories', 'compartments', 'chapter_chunks']:
            assert after[kind]['total'] == after[kind]['compatible']
        assert not db.execute("SELECT 1 FROM chapter_chunks WHERE scope_key='foreign'").fetchone()
        assert db.execute('SELECT COUNT(*) FROM chapter_chunks_fts').fetchone()[0] == after['chapter_chunks']['total']
    finally:
        e.close()


def test_revoked_peer_cannot_publish_windows(tmp_path, monkeypatch):
    from pimc import chapter_chunks
    e = PiMagicContextEngine(tmp_path / 'p.db', embedding={'provider': 'off'}, historian={'enabled': False})
    try:
        reset(e, 's1', 'work')
        peer = e.scope
        reset(e, 's2', 'work')
        e.store.embeddings = enabled(monkeypatch)
        original = chapter_chunks._dialogue

        def revoke(store, chapter):
            yield from original(store, chapter)
            if chapter['scope_key'] == peer:
                with store.lock, store.db:
                    store.db.execute("UPDATE session_meta SET authorized_project='foreign' WHERE scope_key=?", (peer,))
        monkeypatch.setattr(chapter_chunks, '_dialogue', revoke)
        assert json.loads(dispatch(e, 'ctx-embed', 'drain'))['queued']
        wait(e)
        assert not e.store.db.execute('SELECT 1 FROM chapter_chunks WHERE scope_key=?', (peer,)).fetchone()
        assert e.store.db.execute('SELECT 1 FROM chapter_chunks WHERE scope_key=?', (e.scope,)).fetchone()
    finally:
        e.close()


@pytest.mark.parametrize('mode', ['fold', 'hard'])
def test_enabled_reset_indexes_archive_without_followup_turn(tmp_path, monkeypatch, mode):
    e = PiMagicContextEngine(tmp_path / 'p.db', embedding={'provider': 'off'}, historian={'enabled': False})
    try:
        e.on_session_start('s', scope_key='work')
        e.select_context([dict(role='user', content='actual text'), dict(role='assistant', content='answer')])
        e.store.embeddings = enabled(monkeypatch)
        e.on_session_reset('s', mode=mode)
        wait(e)
        assert e.store.db.execute('SELECT 1 FROM chapter_chunks WHERE embedding IS NOT NULL').fetchone()
    finally:
        e.close()
