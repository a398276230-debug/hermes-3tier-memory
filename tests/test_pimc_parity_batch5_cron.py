"""Isolated PiMC clock tests: real SQLite, borrowed pools, no host cron or network."""
import json
import multiprocessing
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from types import SimpleNamespace

import pytest

from pimc.cron_expr import LocalCronExpr
from pimc.dreamer import Dreamer
from pimc.embeddings import Embeddings
from pimc.scheduler import DEFAULT_SCHEDULES, DreamScheduler
from pimc.store import Store


def ts(hour=0, minute=0, day=16):
    return datetime(2026, 12, day, hour, minute).timestamp()


def only(**overrides):
    schedules = dict.fromkeys(DEFAULT_SCHEDULES, 'off')
    schedules.update(overrides)
    return {'dreamer': {'schedules': schedules}}


def bind(store, scope='s', project='p', workspace=None):
    with store.lock, store.db:
        store.db.execute('''INSERT INTO session_meta(scope_key,session_id,authorized_project,workspace_cwd)
            VALUES(?,?,?,?)''', (scope, scope, project, str(workspace) if workspace else None))


def chapter(store, tag, scope='s', fallback=0):
    with store.db:
        store.db.execute('''INSERT INTO compartments(scope_key,status,is_fallback,start_tag,end_tag,created_at,p1)
            VALUES(?,'materialized',?,?,?,?,?)''', (scope, fallback, tag, tag, ts(), 'text'))


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / 'context.db'
    store = Store(path, embeddings=Embeddings({'provider': 'off'}))
    bind(store)
    calls = []

    def run(task, project, *, force):
        assert not store.lock._is_owned() and not force
        calls.append((task, project))
        return {'state': 'ok'}

    try:
        with ThreadPoolExecutor(1) as pool:
            yield store, SimpleNamespace(pool=pool, run_task=run), calls
    finally:
        store.close()


@pytest.mark.parametrize('expr,after,expected', [
    ('0 5 * * *', ts(5), ts(5, day=17)),
    ('30 3 * * *', ts(3, 29) + 59.99, ts(3, 30)),
    ('0 4 * * 0', ts(), ts(4, day=20)),
    ('0 4 * * 7', ts(4, day=20), ts(4, day=27)),
    ('0,15-45/10 1-5/2 * */1 1-5', ts(1, 15), ts(1, 25)),
    ('*/10 3 * * *', ts(3, 55), ts(3, day=17)),
    ('0 4 1 * 0', ts(), ts(4, day=20)),  # restricted DOM OR DOW
    ('0 0 1 1 *', ts(), datetime(2027, 1, 1).timestamp()),
    ('0 0 31 2 *', ts(), None), (' OFF ', ts(), None), ('', ts(), None),
])
def test_local_calendar(expr, after, expected):
    assert LocalCronExpr(expr).next_due_after(after) == expected


@pytest.mark.parametrize('expr', ['* * *', '60 * * * *', '* */0 * * *', '* * 0 * *', '* * * 13 *',
                                  '* * * * 8', '1,,3 * * * *', '7-1 * * * *', '+1 * * * *'])
def test_invalid(expr):
    with pytest.raises(ValueError):
        LocalCronExpr(expr)


def test_restart_coalesces_all_eight_and_workspace_gate(setup, tmp_path):
    store, worker, calls = setup
    bind(store, 'alias', 'p', tmp_path)
    bind(store, 'orphan', None, tmp_path)
    bind(store, 'empty', '   ', tmp_path)
    clock = DreamScheduler(store, worker, {})
    clock.tick(ts())
    status = clock.status('p')
    assert status['consolidate']['next_due_at'] == ts(3)
    assert status['verify']['next_due_at'] == ts(3, 30)
    assert status['map-memories']['next_due_at'] == ts(2)
    assert status['promote-primers']['next_due_at'] == ts(4, 30)
    assert status['curate']['next_due_at'] == status['verify-broad']['next_due_at'] == ts(4, day=20)
    assert status['retrospective']['next_due_at'] == ts(5)
    assert status['classify-memories']['next_due_at'] == ts(6)
    clock.stop()
    assert not clock.tick(ts(6))
    now = ts(7, day=20)
    again = DreamScheduler(store, worker, {}, lambda: now)
    again.tick()
    again.tick()
    assert sorted(calls) == sorted((task, 'p') for task in DEFAULT_SCHEDULES)
    assert all(r['next_due_at'] > now and r['last_run_at'] == now and r['last_status'] == 'ok'
               for r in again.status('p').values())
    assert again.status('orphan') == {}
    with store.db:
        store.db.execute('UPDATE session_meta SET workspace_cwd=NULL')
    again.tick(ts(3, 30, day=21))
    assert again.status('p')['verify']['last_error'] == 'no_workspace'
    assert calls.count(('verify', 'p')) == 1


def test_idle_first_chapter_real_worker_and_fallback_barrier(setup, monkeypatch):
    store, fake, _ = setup
    chapter(store, 1)
    chapter(store, 2, fallback=1)
    chapter(store, 3)
    worker = Dreamer(store, {'model': 'stub'}, fake.pool)
    seen = []

    def ask(instruction, data, public):
        assert not store.lock._is_owned()
        seen.extend(r['id'] for r in data['chapters'])
        return {'operations': []}

    monkeypatch.setattr(worker, 'ask', ask)
    clock = DreamScheduler(store, worker, {})
    clock.tick(ts() + 1799)
    assert not seen
    clock.tick(ts() + 1801)
    assert store.meta('s')['last_dreamed_tag'] == 1 and seen == [1]
    assert clock.status('p')['consolidate']['next_due_at'] == ts(3)
    assert not clock.tick(ts(1, 15))


def test_over_budget_daily_and_durable_cursor(setup):
    store, fake, _ = setup
    worker = Dreamer(store, {}, fake.pool)
    with store.db:
        for body, status in [('x' * 45, 'active'), ('y' * 300, 'deleted')]:
            store.db.execute('''INSERT INTO memories(scope_key,content,category,importance,status,created_at,updated_at)
                VALUES('p',?,'fact',0.5,?,1,1)''', (body, status))
    config = only(curate='0 4 * * 0') | {'memory': {'budget_tokens': 10}}
    clock = DreamScheduler(store, worker, config)
    clock.tick(ts(3, 59))
    assert not clock.tick(ts(4))  # exactly 1.5x
    with store.db:
        store.db.execute("UPDATE memories SET content=content||'x' WHERE status='active'")
    assert clock.tick(ts(4, day=17)) == 1
    assert not clock.tick(ts(4, 15, 17))
    assert clock.tick(ts(5, day=18)) == 1  # missed 04:00
    assert clock.status('p')['curate']['next_due_at'] == ts(4, day=20)
    cursor = store.db.execute("SELECT cursor_json FROM task_schedule_state WHERE task_name='curate'").fetchone()
    assert json.loads(cursor[0])['category_index'] == 2


def test_real_retrospective_gate_and_no_friction_watermark(setup, monkeypatch):
    store, fake, _ = setup
    worker = Dreamer(store, {'model': 'stub'}, fake.pool)
    prompts = []

    def ask(instruction, data, public):
        prompts.append(instruction.split(':')[0])
        if 'FRICTION_GATE' in instruction:
            assert '别再用' in data['messages'][0]['content']
            return {'friction': True}
        return {'memories': [dict(content='Windows 使用 %LOCALAPPDATA% 下的配置目录', category='pitfall')]}

    monkeypatch.setattr(worker, 'ask', ask)
    clock = DreamScheduler(store, worker, only(retrospective='0 5 * * *'))
    messages = [dict(role='assistant', content='使用 ~/.hermes'),
                dict(role='user', content='别再用 ~/.hermes 了，Windows 路径是 %LOCALAPPDATA% 下的配置目录')]
    with store.db:
        store.index('s', 's', messages, ts(4))
    clock.tick(ts(5))
    assert prompts[0] == 'FRICTION_GATE' and len(prompts) == 2
    row = store.db.execute('SELECT category,importance FROM memories').fetchone()
    assert row[0] == 'pitfall' and row[1] >= .8
    with store.db:
        store.index('s', 's', messages + [dict(role='user', content='谢谢')], ts(6))
    clock.tick(ts(5, day=17))
    assert store.meta('s')['retrospective_watermark_tag'] == 3 and len(prompts) == 2
    assert store.db.execute('SELECT count(*) FROM memories').fetchone()[0] == 1


def test_real_verify_deleted_path_and_optimize_on_quiet_tick(setup, tmp_path):
    store, fake, _ = setup
    worker = Dreamer(store, {'model': 'stub'}, fake.pool)
    def ask(_instruction, data, _public):
        evidence = data['evidence'][0]
        if evidence['source_status'] == 'missing':
            return {'action': 'unresolved'}
        assert 'return 1' in evidence['source_excerpt']
        return {'action': 'keep', 'citations': [{'path': 'sample.py', 'quote': 'return 1'}]}

    worker.ask = ask
    clock = DreamScheduler(store, worker, only(verify='0 3 * * *'))
    target = tmp_path / 'sample.py'
    target.write_text('def sample():\n    return 1\n')
    with store.db:
        store.db.execute('UPDATE session_meta SET workspace_cwd=?', (str(tmp_path),))
        store.db.execute('''INSERT INTO memories(scope_key,content,category,importance,created_at,updated_at)
            VALUES('p','Code lives in `sample.py`','fact',0.5,1,1)''')
    sql = []
    store.db.set_trace_callback(sql.append)
    clock.tick(ts(1))
    store.db.set_trace_callback(None)
    assert 'PRAGMA optimize' in sql
    clock.tick(ts(3))
    assert worker.status('p')['verified'] == 1
    target.unlink()
    clock.tick(ts(3, day=17))
    assert worker.status('p')['drifted'] == 1
    assert store.db.execute('SELECT fail_count FROM memory_verifications').fetchone()[0] == 1


def test_hot_disable_reschedule_and_invalid_isolation(setup):
    store, worker, calls = setup
    clock = DreamScheduler(store, worker, {})
    clock.tick(ts())
    chapter(store, 1)
    cfg = only(consolidate='', retrospective='* broken', curate='20 6 * * *')
    clock.update_config(cfg)
    clock.tick(ts(6))
    status = clock.status('p')
    assert status['retrospective']['last_error'] == 'invalid_cron'
    assert not status['consolidate']['enabled']
    assert status['curate']['next_due_at'] == ts(6, 20) and not calls
    clock.update_config(cfg | {'memory': {'enabled': False}})
    assert not clock.tick(ts(7))
    clock.update_config(cfg)
    clock.tick(ts(7))
    assert calls == [('curate', 'p')]


def test_two_connections_atomic_lease_crash_recovery_and_fencing(setup, tmp_path):
    store, worker, calls = setup
    peer = Store(tmp_path / 'context.db', embeddings=Embeddings({'provider': 'off'}))
    started, release = threading.Event(), threading.Event()
    config = only(retrospective='0 5 * * *')

    def slow(*args, **kw):
        started.set()
        release.wait(5)
        return {'state': 'ok', 'cursor': {'old': True}}

    a = DreamScheduler(store, SimpleNamespace(pool=worker.pool, run_task=slow), config)
    with ThreadPoolExecutor(2) as pool:
        b = DreamScheduler(peer, SimpleNamespace(pool=pool, run_task=worker.run_task), config)
        try:
            running = pool.submit(a.tick, ts(5))
            assert started.wait(2)
            assert b.status('p')['retrospective']['lease_until'] == ts(5) + 600
            assert not b.tick(ts(5) + 599)
            assert b.tick(ts(5) + 601) == 1
            release.set()
            running.result(2)
            assert calls == [('retrospective', 'p')]
            row = store.db.execute('SELECT * FROM task_schedule_state').fetchone()
            assert row['last_run_at'] == ts(5) + 601 and row['cursor_json'] == '{}'
            assert row['lease_owner'] is None and row['next_due_at'] == ts(5, day=17)
        finally:
            release.set()
            peer.close()


def _lease_peer(path, now, result):
    with ThreadPoolExecutor(1) as pool:
        store = Store(path, embeddings=Embeddings({'provider': 'off'}))
        try:
            worker = SimpleNamespace(pool=pool, run_task=lambda *_a, **_k: {'state': 'ok'})
            scheduler = DreamScheduler(store, worker, only(retrospective='0 5 * * *'))
            result.put(scheduler.tick(now))
        finally:
            store.close()


def test_spawned_process_and_manual_command_share_cron_lease(setup, tmp_path, monkeypatch):
    store, worker, _ = setup
    peer = Store(tmp_path / 'context.db', embeddings=Embeddings({'provider': 'off'}))
    entered, resume = threading.Event(), threading.Event()
    ctx = multiprocessing.get_context('spawn')
    result = ctx.Queue()
    instant = time.time()
    config = only(retrospective='* * * * *')
    with ThreadPoolExecutor(2) as pool:
        manual = Dreamer(peer, {}, pool)

        def block(*_a, **_k):
            entered.set()
            assert resume.wait(25)
            return {'state': 'ok'}

        monkeypatch.setattr(manual, 'run_task', block)
        clock = DreamScheduler(store, worker, config)
        clock.register('p')
        with store.db:
            store.db.execute("UPDATE task_schedule_state SET cron_expr='0 5 * * *',next_due_at=?", (instant,))
        pending = manual.schedule_task('retrospective', 'p', source='s')
        child = ctx.Process(target=_lease_peer, args=(tmp_path / 'context.db', instant, result))
        try:
            assert entered.wait(5)
            child.start()
            assert result.get(timeout=15) == 0
            child.join(5)
            assert child.exitcode == 0
        finally:
            resume.set()
            if child.is_alive():
                child.terminate()
                child.join(5)
            result.close()
        assert pending.result(5)['state'] == 'ok'
    peer.close()


def test_rotating_cap_does_not_starve_idle_projects(setup):
    store, worker, calls = setup
    for i in range(12):
        bind(store, str(i), f'p{i:02}')
        chapter(store, 1, scope=str(i))
    clock = DreamScheduler(store, worker, only(consolidate='0 3 * * *'))
    assert clock.tick(ts(1)) == 8
    clock.tick(ts(1, 15))
    assert len(set(calls)) == 12


def test_pool_timeout_does_not_free_running_task_or_publish_late_result(setup):
    store, worker, _ = setup
    entered, done = threading.Event(), threading.Event()

    def block(*args, **kw):
        entered.set()
        done.wait(5)
        return {'state': 'ok'}

    worker.run_task = block
    config = only(retrospective='* * * * *')
    config['dreamer']['task_timeout_s'] = .1
    clock = DreamScheduler(store, worker, config)
    try:
        clock.tick(ts())
        assert entered.is_set()
        row = clock.status('p')['retrospective']
        assert row['last_error'] == 'timeout' and row['lease_until'] == ts() + 600
        assert not DreamScheduler(store, worker, config).tick(ts(0, 1))
    finally:
        done.set()
    for _ in range(100):
        if clock.status('p')['retrospective']['lease_until'] is None:
            break
        time.sleep(.01)
    row = clock.status('p')['retrospective']
    assert row['last_status'] == 'failed' and row['lease_until'] is None


def test_revoked_while_queued_and_lifecycle(setup):
    store, worker, calls = setup
    clock = DreamScheduler(store, worker, only(retrospective='* * * * *'))
    clock.start()
    thread = clock._thread
    clock.start()
    assert thread is clock._thread and thread.daemon and thread.name == 'pimc-cron'
    clock.stop()
    assert not thread.is_alive() and not calls
    gate = threading.Event()
    worker.pool.submit(gate.wait, 4)
    clock = DreamScheduler(store, worker, only(retrospective='* * * * *'))
    with ThreadPoolExecutor(1) as caller:
        tick = caller.submit(clock.tick, ts())
        try:
            for _ in range(100):
                if clock.status('p')['retrospective']['lease_until']:
                    break
                time.sleep(.01)
            assert clock.status('p')['retrospective']['lease_until']
            with store.lock, store.db:
                store.db.execute('UPDATE session_meta SET authorized_project=NULL')
        finally:
            gate.set()
        tick.result(2)
    assert not calls and not clock.status('p')
