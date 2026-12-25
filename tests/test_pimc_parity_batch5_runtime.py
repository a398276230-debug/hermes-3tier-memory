"""Offline coverage for the registered engine lifecycle and slash command."""
import json
import time
from copy import deepcopy
from types import SimpleNamespace

import pimc
from pimc import scheduler
from pimc.commands import dispatch
from pimc.embeddings import Embeddings
from pimc.store import Store


def test_registered_engine_resumes_overdue_slot_without_a_turn(tmp_path, monkeypatch):
    from hermes_cli import config
    import hermes_constants

    path = tmp_path / 'memory' / 'pimc_context.db'
    path.parent.mkdir()
    (tmp_path / 'config.yaml').write_text('''pimc:
  embedding: false
  dreamer:
    schedules:
      retrospective: '0 5 * * *'
''')
    store = Store(path, embeddings=Embeddings({'provider': 'off'}))
    store.bind('session', 'session')
    with store.db:
        store.db.execute("UPDATE session_meta SET authorized_project='project'")
        store.db.execute('''INSERT INTO task_schedule_state(project_key,task_name,cron_expr,next_due_at,updated_at)
            VALUES('project','retrospective','0 5 * * *',?,?)''', (time.time() - 86400, time.time() - 86400))
    store.close()
    monkeypatch.setattr(config, 'load_config_readonly', lambda: {'context': {'engine': 'pimc'}})
    monkeypatch.setattr(hermes_constants, 'get_hermes_home', lambda: tmp_path)
    monkeypatch.setattr(scheduler, 'STARTUP_DELAY', 0)
    monkeypatch.setattr(scheduler.random, 'uniform', lambda *_: 0)
    ctx = SimpleNamespace(register_context_engine=lambda engine: setattr(ctx, 'engine', engine))
    pimc.register(ctx)
    try:
        runtime, = ctx.engine._resources.values()
        assert runtime.dreamer_pool is runtime.dreamer.pool
        assert runtime.dreamer_pool._max_workers == 1
        assert len({runtime.dreamer_pool, runtime.index_pool, runtime.historian.pool}) == 3
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status = runtime.scheduler.status('project')['retrospective']
            if status['last_run_at'] is not None:
                break
            time.sleep(.01)
        assert status['last_status'] == 'ok' and status['next_due_at'] > time.time()
        assert ctx.engine.store is None
        clone = deepcopy(ctx.engine)
        clone.on_session_start('session', hermes_home=tmp_path)
        assert clone.runtime is runtime
        clone.close()
        assert runtime.scheduler._thread.is_alive()
    finally:
        ctx.engine.close(force=True)
    assert not runtime.scheduler._thread.is_alive()


def test_ctx_dream_selects_task_and_status_reports_schedule(monkeypatch):
    engine = pimc.PiMagicContextEngine(embedding={'provider': 'off'})
    try:
        engine.on_session_start('session', scope_key='project')
        seen = []

        def run(task, project, force, *, manual, source):
            seen.append((task, project, force, manual, source))
            return {'state': 'ok'}

        monkeypatch.setattr(engine.dreamer, 'run_task', run)
        assert 'queued' in dispatch(engine, 'ctx-dream', 'retrospective --force')
        engine.runtime.dreamer_pool.submit(lambda: None).result(5)
        assert seen == [('retrospective', 'project', True, True, 'project')]
        assert 'Usage' in dispatch(engine, 'ctx-dream', 'verify bogus')
        status = json.loads(dispatch(engine, 'ctx-status', ''))['scheduler']
        assert status['verify']['cron_expr'] == '30 3 * * *'
        assert status['retrospective']['last_run_at'] is None  # manual does not consume cron
        assert engine.runtime.scheduler._thread is None
    finally:
        engine.close(force=True)
