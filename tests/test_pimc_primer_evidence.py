from types import SimpleNamespace

import pytest

from pimc.dream_primers import run_primers
from pimc.store import Store


@pytest.mark.parametrize('change', ['bad_cites', 'off_topic', 'chapter', 'event', 'no_change'])
def test_evidence_rechecked_and_archived_votes_not_reused(change):
    store = Store()
    db = store.db
    store.bind('scope', 'sid')
    store.embeddings = SimpleNamespace(backend='local-onnx', encode_batch=lambda texts: [
        [1., 0.] if change != 'off_topic' or t != 'topic 3' else [0., 1.] for t in texts])
    calls = []

    def ask(*args):
        calls.append(args)
        with db:
            if change == 'chapter':
                db.execute("UPDATE compartments SET p1='new' WHERE id=3")
            if change == 'event':
                db.execute("UPDATE primer_events SET project_key='unrelated' WHERE compartment_id=1")
        cites = [1, 2, 2, 99] if change == 'bad_cites' else [1, 2, 3]
        return {'facts': [dict(content='One question about project persistence.', chapter_ids=cites)]}

    try:
        with db:
            db.execute("UPDATE session_meta SET authorized_project='project'")
            for key in [1, 2, 3]:
                db.execute('''INSERT INTO compartments(id,scope_key,start_tag,end_tag,status,title,created_at)
                    VALUES(?,'scope',?,?,'materialized','persistence',1)''', (key, key, key))
                db.execute('INSERT INTO primer_events VALUES(?,?,?,?,?)', (key, 'project', key, f'topic {key}', key))
        worker = SimpleNamespace(store=store, cfg={}, memory_enabled=True, has_model=True, ask=ask)
        outcome = run_primers(worker, 'project')
        if change == 'no_change':
            assert outcome['added'] == 1
            with db:
                db.execute("UPDATE memories SET status='archived'")
            assert run_primers(worker, 'project')['reason'] == 'up_to_date'
            assert len(calls) == 1
            assert db.execute('SELECT count(*) FROM primer_sources').fetchone()[0] == 3
        else:
            assert not list(db.execute('SELECT * FROM memories'))
            assert not list(db.execute('SELECT * FROM primer_consumed'))
            if change in ('event', 'chapter'):
                assert outcome['reason'] == 'stale_snapshot'
            if change == 'off_topic':
                assert not calls
    finally:
        store.close()
