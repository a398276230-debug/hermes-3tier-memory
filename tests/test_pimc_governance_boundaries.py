import json

from pimc import PiMagicContextEngine
from pimc.dream_governance import classify
from pimc.dream_plan import allowed


def test_private_dreamer_excludes_primers_from_general_jobs(tmp_path):
    engine = PiMagicContextEngine(tmp_path / 'p.db', embedding={'provider': 'off'})
    try:
        project = 'cli:demo'
        engine.on_session_start('s', scope_key=project)
        worker, db = engine.dreamer, engine.store.db
        with db:
            for category in ('primer', 'fact'):
                db.execute('''INSERT INTO memories(scope_key,content,category,importance,source_kind,created_at,updated_at)
                    VALUES(?,?,?,.95,?,1,1)''', (project, 'record ' + category, category, category))
        seen = []
        def ask(instruction, data, public):
            seen.extend(r['category'] for r in data['memories'])
            return {'classifications': [{'id': r['id'], 'importance': 40} for r in data['memories']]}
        worker.ask = ask
        classify(worker, project, (engine.scope,), force=True)
        assert seen == ['fact']
        assert dict(db.execute('SELECT category,importance FROM memories')) == {'primer': .95, 'fact': .4}
        assert not allowed(False, 'primer', 'synthetic primer')
        assert [r['category'] for r in worker._snapshot(engine.scope, project)[1]] == ['fact']
    finally:
        engine.close()


def test_prior_v2_note_boundary_survives_two_upgrades(tmp_path):
    from pimc.store import Store
    path = tmp_path / 'old.db'
    store = Store(path)
    with store.db:
        store.db.execute('ALTER TABLE note_boundaries DROP COLUMN shown_ids')
        store.db.execute("INSERT INTO note_boundaries VALUES('s', 21, 100)")
    store.close()
    for _ in range(2):
        store = Store(path)
        try:
            assert tuple(store.db.execute('SELECT * FROM note_boundaries').fetchone()) == ('s', 21, 100, None)
        finally:
            store.close()


def test_retry_keeps_exact_top_three_after_restart_without_resurrecting_dismissed(tmp_path):
    now = [10000.]
    e = PiMagicContextEngine(tmp_path / 'p.db', embedding={'provider': 'off'}, clock=lambda: now[0])
    messages = [dict(role='user', content='init')]
    try:
        e.on_session_start('s', scope_key='work')
        def note(**args):
            return json.loads(e.handle_tool_call('ctx_note', args))
        note(action='write', content='target', when={'after': '+20m'})
        for i in range(5):
            note(action='write', content=f'other-{i}', when={'mentions': ['init']})
        e.select_context(messages)
        now[0] += 1300
        messages.extend([dict(role='assistant', content='ok'), dict(role='user', content='next')])
        text = e.select_context(messages)[-1]['content']
        assert 'target' in text
        assert e.select_context(messages)[-1]['content'] == text
        e.close()
        e.on_session_start('s', scope_key='work')
        assert e.select_context(messages)[-1]['content'] == text
        target = next(n for n in note(action='read') if n['content'] == 'target')
        note(action='dismiss', id=target['id'])
        assert 'target' not in e.select_context(messages)[-1]['content']
    finally:
        e.close()
