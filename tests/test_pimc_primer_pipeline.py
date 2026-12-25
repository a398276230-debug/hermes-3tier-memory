import json
from datetime import datetime

from pimc import PiMagicContextEngine
from pimc.commands import dispatch
from pimc.embeddings import Embeddings
from pimc.historian_archive import _index
from pimc.schedule_state import DEFAULT_SCHEDULES
from pimc.store import dump


def test_explicit_search_expand_cron_and_frozen_board(monkeypatch):
    now = datetime(2026, 12, 18, 4, 29).timestamp()
    schedules = dict.fromkeys(DEFAULT_SCHEDULES, 'off')
    schedules['promote-primers'] = '30 4 * * *'
    engine = PiMagicContextEngine(':memory:', embedding={'provider': 'off'},
        dreamer={'model': 'offline', 'schedules': schedules}, clock=lambda: now)
    engine.on_session_start('sid', scope_key='project')
    try:
        scheduler = engine.runtime.scheduler
        db = engine.store.db
        scheduler.clock = lambda: now
        history = [dict(role='user', content='weekly storage query ' + str(i)) for i in range(4)]
        before = dump(engine.select_context(history))
        ids = []
        with engine.store.lock, db:
            for tag in (1, 2, 3, 4):
                title = f'quartz evidence {tag}'
                cid = db.execute('''INSERT INTO compartments(scope_key,start_tag,end_tag,title,p1,
                    status,is_fallback,created_at) VALUES('project',?,?,?,?,'materialized',?,?)''',
                    (tag, tag, title, 'quartz is stored in a vault', int(tag == 4), now)).lastrowid
                _index(db, cid, dict(title=title, p1='vault', facts=[]))
                ids.append(cid)
            db.execute("UPDATE task_schedule_state SET next_due_at=? WHERE task_name='promote-primers'", (now+60,))
        assert set(scheduler.status(engine.project)) == set(DEFAULT_SCHEDULES)
        assert scheduler.tick(now) == 0
        assert not list(db.execute('SELECT * FROM primer_events'))
        for _ in range(2):
            results = json.loads(engine.handle_tool_call('ctx_search', {'query':'quartz', 'sources':['chapter']}))
            assert len(results) == 4
        assert db.execute('SELECT count(*) FROM primer_events').fetchone()[0] == 1
        top = db.execute('SELECT compartment_id FROM primer_events').fetchone()[0]
        for tag, cid in enumerate(ids, 1):
            if cid != top:
                result = json.loads(engine.handle_tool_call('ctx_expand', {'tag': tag}))
                assert result[0]['tag'] == tag
        assert {r[0] for r in db.execute('SELECT compartment_id FROM primer_events')} == set(ids[:3])
        assert not list(db.execute('SELECT * FROM primer_events WHERE query LIKE "%weekly%"'))
        model = Embeddings({'provider': 'openai-compatible', 'model': 'mock', 'base_url': 'http://127.0.0.1:1'})
        monkeypatch.setattr(model, 'encode_batch', lambda texts: [[1., 0.] for t in texts])
        monkeypatch.setattr(model, 'encode', lambda text: [1., 0.])
        engine.store.embeddings = model
        calls = []
        answer = 'The vault holds the quartz reserve.'

        def fake(cfg, instruction, data):
            calls.append(data)
            return {'facts': [{'content': answer, 'chapter_ids': ids[:3]}]}

        monkeypatch.setattr('pimc.dreamer.chat_json', fake)
        assert scheduler.tick(now + 60) == 1
        status = scheduler.status('project')['promote-primers']
        assert status['last_status'] == 'ok', (status, engine.dreamer._states)
        assert len(calls) == 1
        memory = db.execute('SELECT * FROM memories').fetchone()
        assert memory['category'] == memory['source_kind'] == 'primer'
        assert {r[0] for r in db.execute('SELECT compartment_id FROM primer_sources')} == set(ids[:3])
        assert answer not in before and answer not in dump(engine.select_context(history))
        assert 'queued' in dispatch(engine, 'ctx-dream', 'promote-primers')
        engine.dreamer.pool.submit(lambda: None).result(timeout=3)
        assert len(calls) == 1
        dispatch(engine, 'ctx-flush', '')
        engine.compress(history)
        assert answer in dump(engine.select_context(history))
    finally:
        engine.close()
