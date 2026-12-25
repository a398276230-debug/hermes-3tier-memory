"""Wave 1.5: verify the behaviours at the point the host actually uses them."""
import hashlib
import json
from gateway.api_actor import register_turn_authority, unregister_turn_authority
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from pimc import PiMagicContextEngine, tools
from pimc.commands import dispatch
from pimc.store import dump


@pytest.fixture
def engine(tmp_path):
    e = PiMagicContextEngine(tmp_path / 'context.db', embedding={'provider': 'off'})
    e.on_session_start('sid', conversation_id='qq:group:42')
    try:
        yield e
    finally:
        e.close()


def test_reasoning_hot_prefix_survives_new_turn_and_reopen(tmp_path):
    def new():
        return PiMagicContextEngine(tmp_path / 'trim.db', config={'keep_reasoning_tokens': 100}, clock=lambda: 1000)

    e = new()
    messages = [{'role': 'user', 'content': 'q'}]
    try:
        for i in range(2):
            messages.extend([{'role': 'assistant', 'content': str(i), 'reasoning_content': str(i) * 240},
                             {'role': 'user', 'content': f'followup {i}'}])
        first = e.select_context(messages)
        assert 'reasoning_content' not in first[4] and first[6]['reasoning_content'] == '1' * 240
        digest = hashlib.sha256(dump(first).encode()).digest()
        e.close()
        e = new()
        for i in range(2, 12):
            messages.extend([{'role': 'assistant', 'content': str(i), 'reasoning_content': 'r' * 240},
                             {'role': 'user', 'content': f'followup {i}'}])
            out = e.select_context(messages)
            assert e.last_pass == 'stable'
            assert hashlib.sha256(dump(out[:len(first)]).encode()).digest() == digest
        assert 'reasoning_content' not in e.select_context(messages, force=True)[6]
    finally:
        e.close()


def test_preflight_and_nonresident_dream_use_authorized_project(engine, monkeypatch):
    actor = NS(session_id='sid', scope_key=engine.scope, sender_account='qq:42', trusted_transport=True)
    port = Mock(resolve_actor=Mock(return_value=actor), allow_owner_secrets=Mock(return_value=False),
                render_context_blocks=Mock(return_value=('', '')))
    register_turn_authority('sid', port)
    rows = [{'role': 'user', 'content': 'hi'}]
    engine.compress(rows)
    pre = engine.project
    engine.on_session_start('sid', conversation_id=actor.scope_key)
    schedule = Mock()
    monkeypatch.setattr(engine.dreamer, 'schedule', schedule)
    dispatch(engine, 'ctx-dream', '')
    engine.select_context(rows)
    assert pre == schedule.call_args.args[1] == engine.project == dump([actor.scope_key, False, True])
    # A cold slash command outside the provider lifecycle has no actor or registry.
    unregister_turn_authority('sid', port)
    engine.on_session_start('sid', conversation_id=actor.scope_key)
    schedule.reset_mock()
    queue = Mock()
    monkeypatch.setattr(engine, 'queue_vectors', queue)
    dispatch(engine, 'ctx-dream', '')
    queue.assert_called_once_with(project=pre)
    status = Mock(return_value={'state': 'ok'})
    monkeypatch.setattr(engine.dreamer, 'status', status)
    assert json.loads(dispatch(engine, 'ctx-status', ''))['dreamer']['state'] == 'ok'
    status.assert_called_once_with(pre)
    assert schedule.call_args.args[1] == pre
    assert engine.project == actor.scope_key and not engine._private


def test_dreamer_stops_before_first_pending_upgrade(engine):
    engine.historian._enabled = True
    db = engine.store.db
    with db:
        db.executemany("INSERT INTO compartments(scope_key,start_tag,end_tag,status,is_fallback) "
                       "VALUES(?,?,?,'materialized',?)", [(engine.scope, i, i, int(i == 2)) for i in (1, 2, 3)])
    for incremental in (True, False):
        chapters, _ = engine.dreamer._snapshot(engine.scope, engine.project, incremental=incremental)
        assert [c['end_tag'] for c in chapters] == [1]
    with db:
        engine.dreamer._advance_cursor(db, engine.scope, chapters)
        db.execute('UPDATE compartments SET is_fallback=0')
    chapters, _ = engine.dreamer._snapshot(engine.scope, engine.project, incremental=True)
    assert [c['end_tag'] for c in chapters] == [2, 3]


def test_closed_persistence_readonly_fallback(tmp_path):
    import persistence_assembly as pa
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession

    host = pa.open_persistence(pa.profile_scope(home=tmp_path), eager=True)
    e = PiMagicContextEngine(tmp_path / 'index.db', persistence=host, session_id='req')
    try:
        host.sessions.create(NewSession(session_id='req', source='api_server'))
        host.messages.append_batch('req', [NewMessage.from_live({'role': 'user', 'content': 'durable'})])
        e._open()
        e.select_context(e.store.backend.list_active('req'))
        host.close()
        assert e.store.backend.list_active('req')[0]['content'] == 'durable'
        assert json.loads(e.handle_tool_call('ctx_expand', {'tag': 1}))[0]['content'] == 'durable'
        e.store.bind_backend(None)
        assert e.store.backend.count_active('req') == 1
    finally:
        host.close()
        e.close()


def test_protect_across_user_boundary_and_single_housekeeping_item(engine):
    rows = [{'role': 'tool', '_tag': i, 'name': 'ctx_note', '_cost': 1200} for i in range(1, 6)]
    rows += [{'role': 'assistant', '_tag': 6}, {'role': 'user', '_tag': 7}]
    assert tools.compute_protected_tool_tags(rows) == {2, 3, 4, 5}
    live = [{'role': 'user', 'content': 'notes'}, {'role': 'assistant', 'tool_calls': [{'id': 'n'}]},
            {'role': 'tool', 'name': 'ctx_note', 'tool_call_id': 'n', 'content': 'z' * 600},
            {'role': 'assistant', 'content': 'ok'}, {'role': 'user', 'content': 'followup'}]
    engine.select_context(live)
    engine.handle_tool_call('ctx_reduce', {'drop_tags': [3]})
    assert engine.compress(live)[2]['content'] == live[2]['content']
    with engine.store.db:
        indexed = engine.store.index(engine.scope, 'sid', live, 1000)
        assert tools.auto_reclaim_housekeeping(engine.store, engine.scope, indexed, 1000) == []


def test_multiplex_scope_and_embedding_reload(tmp_path, monkeypatch):
    from copy import deepcopy
    from agent import secret_scope
    from pimc import config

    monkeypatch.setenv('PIMC_CACHE_TTL', '777')
    monkeypatch.setenv('OTHER_PROFILE_KEY', 'wrong')
    token = secret_scope.set_multiplex_context(True)
    scope = secret_scope.set_secret_scope({'LOCAL_KEY': 'right'}, profile_home=str(tmp_path))
    template = PiMagicContextEngine()
    try:
        cfg = config.load_config(hermes_home=tmp_path)
        assert cfg['cache_ttl'] != 777
        assert config._lookup_runtime_secret('OTHER_PROFILE_KEY', cfg['dreamer']) is None
        assert config._lookup_runtime_secret('LOCAL_KEY', cfg['dreamer']) == 'right'
        other = config.load_config(hermes_home=tmp_path / 'other')
        assert config._lookup_runtime_secret('LOCAL_KEY', other['dreamer']) is None
        a = deepcopy(template)
        a.on_session_start('one', hermes_home=tmp_path)
        (tmp_path / 'config.yaml').write_text('pimc:\n  embedding:\n    provider: "off"\n')
        b = deepcopy(template)
        b.on_session_start('two', hermes_home=tmp_path)
        assert b.store is a.store and b.store.embeddings.backend == 'disabled'
        observed = []
        monkeypatch.setattr(b.dreamer, 'run', lambda *a, **kw: observed.append(secret_scope.get_secret('LOCAL_KEY')))
        b.dreamer.schedule(b.scope, b.project).result(timeout=5)
        assert observed == ['right']
    finally:
        template.close()
        secret_scope.reset_secret_scope(scope)
        secret_scope.reset_multiplex_context(token)


def test_config_routing(engine):
    from pimc import config
    cfg = config.load_config({'embedding': {'provider': 'off', 'disable': False}})
    assert not cfg['embedding']['enabled']
    section = {'pi': {'model': {'provider': 'test', 'model': 'nested'}}}
    assert config._section_patch({'historian': section}, 'historian')['provider'] == 'test'
    engine.update_model('gpt-5.6-pro', 400000, provider='openai')
    table = {'openai/*': 300, 'openai/gpt*': 500, 'gpt-5.6-pro*': 1000, 'openai/gpt-5.6*': 1800}
    assert engine._lookup_model_map(table, 10) == 1800


def test_symbolic_reduce_does_not_earn_grace():
    from pimc.prompt import Channel1NudgeState, decide_channel1_reminder
    state = Channel1NudgeState()
    def decide(tag, cost, **kw):
        return decide_channel1_reminder(state, [(2, 'read', cost)], tail_tag=tag, tail_tokens=130000, **kw)
    assert decide(1, 90000)
    assert not decide(3, 88000, tail_role='tool', queued_tags={4}, has_in_turn_reduce=True)
    assert decide(5, 88000, queued_tags={4})
    assert state.post_reduce_baseline is None


@pytest.mark.parametrize('result', [{'id': 5}, {'changed': 1}, [], [{'id': 1, 'content': 'open'}]])
def test_only_actual_note_reads_suppress_once(engine, result):
    engine.handle_tool_call('ctx_note', {'action': 'write', 'content': 'open'})
    rows = [dict(role='tool', name='ctx_note', content=dump(result), _tag=1), dict(role='user', _tag=2)]
    nudge = lambda now: tools.maybe_note_nudge(engine.store, engine.scope, engine.note_scope, rows, now)
    with engine.store.db:
        engine.store.db.execute('UPDATE session_meta SET note_trigger_pending=1 WHERE scope_key=?', (engine.scope,))
    assert bool(nudge(1000)) == (not isinstance(result, list) or not result)
    rows.append(dict(role='user', _tag=3))
    assert not nudge(1901)
    rows.append(dict(role='user', _tag=4))
    assert nudge(3702)


def test_fallback_upgrade_receives_original_after_replay(engine, monkeypatch):
    rows = [dict(role='user', content='ask'), dict(role='assistant', tool_calls=[{'id': 'a'}]),
            dict(role='tool', tool_call_id='a', content='finding' * 100), dict(role='assistant', content='yes')]
    engine.select_context(rows)
    engine.handle_tool_call('ctx_reduce', {'drop_tags': [3]})
    engine.on_session_reset(mode='fold')
    seen = []
    def summarize(scope, chunk):
        seen.extend(r.get('content') for r in chunk)
        return {}, 1
    engine.historian._enabled = True
    monkeypatch.setattr(engine.historian, '_summarize_with_origin', summarize)
    engine.historian.upgrade_fallbacks(engine.scope)
    assert 'finding' * 100 in seen


def test_stream_and_interim_prefixes(engine):
    from agent.stream_delivery import StreamDeliveryMixin
    from pimc.store import MARK
    class Sink(StreamDeliveryMixin):
        _strip_think_blocks = staticmethod(lambda t: t)
        _enqueue_stream_hook = staticmethod(lambda *a, **kw: None)
    sink = Sink()
    sink.context_compressor = engine
    display, audio, interim = [], [], []
    sink.stream_delta_callback = display.append
    sink._stream_callback = audio.append
    sink.interim_assistant_callback = lambda text, **kw: interim.append(text)
    prefix = f' {MARK}43{MARK}\n{MARK}42{MARK} '
    body = f'hello {MARK}4{MARK} world'
    for char in prefix + body:
        sink._fire_stream_delta(char)
    sink._emit_stream_end(final_text=prefix + body, finished=True, error=None)
    assert ''.join(display) == ''.join(audio) == body == sink._current_streamed_assistant_text
    sink._fire_streamed_codex_commentary(prefix + 'first')
    msg = {'content': prefix + 'second'}
    sink._emit_interim_assistant_message(msg)
    assert interim == ['first', 'second'] and msg['content'] == prefix + 'second'
    sink._reset_stream_delivery_tracking()
    sink._fire_stream_delta(MARK + '3')
    sink._claim_stream_writer()
    sink._fire_stream_delta(MARK + '12')
    sink._emit_stream_end(final_text=MARK + '12', finished=True, error=None)
    assert sink._current_streamed_assistant_text == MARK + '12'


def test_expand_caps_utf8_and_metadata_without_truncating_storage(engine):
    from pimc.store import tokens
    raw = 'HEAD' + ('中\n"' * 180000) + 'END'
    engine.select_context([dict(role='user', content=raw)])
    result = engine.handle_tool_call('ctx_expand', {'tag': 1, 'verbose': True})
    assert tokens(result) <= int(.35 * engine.context_length)
    item, = json.loads(result)
    assert item['content_truncated'] and item['original_bytes'] == len(raw.encode())
    assert 'HEAD' in item['content'] and 'END' in item['content']
    assert tools.expand(engine.store, engine.scope, tag=1, verbose=True, single_budget=None)[0]['content'] == raw


def test_dream_memory_window_rotates_with_full_fields(engine):
    for i in range(140):
        tools.memory(engine.store, engine.project, action='write', content=str(i).zfill(4096), category='c' * 80)
    db = engine.store.db
    seen = set()
    for _ in range(20):
        _, batch = engine.dreamer._snapshot(engine.scope, engine.project)
        assert batch and all(len(m['content']) == 4096 and len(m['category']) == 80 for m in batch)
        seen.update(m['id'] for m in batch)
        with db:
            engine.dreamer._advance_cursor(db, engine.scope, [{'end_tag': 2}], batch)
    assert len(seen) == 140


def test_current_pressure_used_on_commit(engine, monkeypatch):
    render = Mock(return_value='history')
    monkeypatch.setattr(engine.historian, 'render', render)
    engine.compress([dict(role='user', content='ask')], current_tokens=engine.context_length * 1.3)
    assert render.call_args.kwargs['pressure'] == pytest.approx(1.3 / engine.threshold_percent)


def test_sqlite_fails_closed_on_unsafe_build(engine):
    from sqlite_support import is_sqlite_wal_reset_vulnerable
    if is_sqlite_wal_reset_vulnerable():
        assert engine.store.db.execute('pragma journal_mode').fetchone()[0] == 'delete'


def test_wrapup_locks_releases_and_publishes_kept_history(tmp_path):
    import pimc
    import persistence_assembly as pa
    from hermes_cli.plugins import invoke_engine_command
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession
    host = pa.open_persistence(pa.profile_scope(home=tmp_path), eager=True)
    sid = 'wrapup'
    host.sessions.create(NewSession(session_id=sid, source='api_server'))
    live = [dict(role=role, content=f'{role}-{i}') for i in range(4) for role in ('user', 'assistant')]
    host.messages.append_batch(sid, [NewMessage.from_live(m) for m in live])
    commands = {}
    e = PiMagicContextEngine(tmp_path / 'wrap.db', session_id=sid, persistence=host)
    pimc.register(NS(register_context_engine=lambda eng: None, register_command=lambda name, fn, *_: commands.update({name: fn})))
    agent = NS(session_id=sid, context_compressor=e, messages=[dict(role='system', content='anchor'), *live],
               _session_messages=live.copy())
    def now():
        return invoke_engine_command(commands['ctx-wrapup'], '--now 2', agent, sid)
    try:
        e._open()
        for kind in ('turn_lease', 'compression_lock'):
            assert getattr(host.coordination, 'try_acquire_' + kind)(session_id=sid, holder='other')
            try:
                assert 'busy' in now()
                assert e._usage.keep is None and len(e.store.backend.list_active(sid)) == 8
            finally:
                getattr(host.coordination, 'release_' + kind)(session_id=sid, holder='other')
        assert 'kept 2' in now()
        assert len(e.store.backend.list_active(sid)) == 2
        assert [m['content'] for m in agent.messages] == ['anchor', 'user-3', 'assistant-3']
        assert agent._session_messages == agent.messages[1:]
        assert 'rebuilt' in dispatch(e, 'ctx-recomp', '1-2')
        assert 'outside' in dispatch(e, 'ctx-recomp', '7-8')
        assert 'kept 2' in now()
    finally:
        e.close()
        host.close()


def test_ttl_without_explicit_default_and_scalar_layer():
    from pimc import config
    e = PiMagicContextEngine(config={'cache_ttl': {'vendor/*': '3m'}})
    try:
        e.update_model('gpt-6-pro', 400000, provider='openai')
        assert e.cache_ttl == 1800
        e.update_model('gpt-6-pro', 400000, provider='vendor')
        assert e.cache_ttl == 180
        assert config._merge_cache_ttl(300, {'vendor/*': 180})['default'] == 300
    finally:
        e.close()


def test_existing_wal_contention_fails_fast_and_recovers(tmp_path, monkeypatch):
    import sqlite3
    import sqlite_support
    from contextlib import closing
    from pimc.store import Store
    monkeypatch.setattr(sqlite_support, 'is_sqlite_wal_reset_vulnerable', lambda: True)
    path = tmp_path / 'existing.db'
    with closing(sqlite3.connect(path)) as owner:
        owner.execute('PRAGMA journal_mode=WAL')
        owner.execute('create table example(a int)')
        owner.execute('begin immediate')
        with pytest.raises(sqlite3.OperationalError):
            Store(path)
    with closing(Store(path)) as store:
        assert store.db.execute('pragma journal_mode').fetchone()[0] == 'delete'
        assert store.db.execute('pragma busy_timeout').fetchone()[0] == 15000
