"""Regression coverage for Carbon audit fixes that cross PiMC subsystems."""
import contextvars
import json
import sqlite3
from gateway import turn_identity
from unittest.mock import Mock

import pytest
from types import SimpleNamespace as NS

from pimc import PiMagicContextEngine
from pimc.store import Store, dump


def test_cold_command_reuses_private_authority_only_for_same_route(tmp_path, monkeypatch):
    engine = PiMagicContextEngine(tmp_path / 'cold.db', embedding={'provider': 'off'})
    try:
        engine.on_session_start('sid', conversation_id='qq:private:42')
        saved = dump(['qq:private:42', True, True])
        with engine.store.db:
            engine.store.db.execute(
                'UPDATE session_meta SET authorized_project=? WHERE scope_key=?',
                (saved, engine.scope),
            )
        actor = NS(session_id='sid', scope_key='qq:private:42', trusted_transport=True)
        monkeypatch.setattr(turn_identity, 'resolve_ambient_turn_actor', lambda sid, **_: actor)
        engine.registry = None
        engine._prepare_turn()
        assert engine.project == saved == engine.store.meta(engine.scope)['authorized_project']
        assert engine._private is True
        engine.handle_tool_call('ctx_memory', {'action': 'write', 'content': 'restricted board entry'})

        downgraded = NS(session_id='sid', scope_key='qq:private:42', trusted_transport=False)
        monkeypatch.setattr(turn_identity, 'resolve_ambient_turn_actor', lambda sid, **_: downgraded)
        engine._actor_scope = None
        engine._private = False
        engine._prepare_turn()
        assert json.loads(engine.project) == ['qq:private:42', False, False]
        assert engine.project != saved
        assert engine.store.meta(engine.scope)['authorized_project'] == saved
        assert engine._private is False
        assert json.loads(engine.handle_tool_call('ctx_memory', {'action': 'list'})) == []
    finally:
        engine.close()


def test_archive_fill_discards_high_staged_suffix_before_fallback(tmp_path):
    engine = PiMagicContextEngine(tmp_path / 'archive.db', embedding={'provider': 'off'})
    rows = [
        {'role': 'user', 'content': f'archive row {index}'}
        for index in range(1, 7)
    ]
    try:
        engine.on_session_start('sid', scope_key='scope')
        with engine.store.lock, engine.store.db:
            indexed = engine.store.index(engine.scope, engine.session_id, rows, 100)
            engine.store.db.execute(
                "INSERT INTO compartments(scope_key,start_tag,end_tag,status,is_fallback) VALUES(?,?,?,?,?)",
                (engine.scope, 4, 6, 'staged', 0),
            )
            engine.historian.fill(engine.scope, indexed[:3])
            chapters = engine.store.db.execute(
                "SELECT start_tag,end_tag,status FROM compartments WHERE scope_key=? ORDER BY start_tag",
                (engine.scope,),
            ).fetchall()
        assert [(row['start_tag'], row['end_tag'], row['status']) for row in chapters] == [
            (1, 3, 'staged'),
        ]
    finally:
        engine.close()


def test_repeated_stage_only_summarizes_uncovered_tail(tmp_path, monkeypatch):
    engine = PiMagicContextEngine(tmp_path / 'repeat.db', embedding={'enabled': False})
    try:
        engine.on_session_start('repeat')
        h = engine.historian
        h._enabled = False
        with engine.store.lock, engine.store.db:
            rows = engine.store.index(engine.scope, 'repeat', [
                dict(role='user', content=f'turn {i}') for i in range(6)], 100)
        summarize = Mock(wraps=h._summarize_with_origin)
        monkeypatch.setattr(h, '_summarize_with_origin', summarize)
        for batch in (rows[:3], rows[:3], rows, rows):
            h.stage(engine.scope, batch)
        assert [c.args[1][0]['_tag'] for c in summarize.call_args_list] == [1, 4]
        assert h._snapshot(engine.scope)[-1] == 0
        assert list(map(tuple, engine.store.db.execute(
            'SELECT start_tag,end_tag,status FROM compartments ORDER BY start_tag'
        ))) == [(1, 3, 'staged'), (4, 6, 'staged')]
    finally:
        engine.close()


def test_inflight_stage_cannot_overwrite_concurrent_page_writer(tmp_path, monkeypatch):
    engine = PiMagicContextEngine(tmp_path / 'race.db', embedding={'enabled': False})
    try:
        engine.on_session_start('race')
        h, store = engine.historian, engine.store
        h._enabled = False
        with store.lock, store.db:
            rows = store.index(engine.scope, 'race', [dict(role='user', content='one')], 100)
        summarize = h._summarize_with_origin

        def race(scope, chunk, **kwargs):
            result = summarize(scope, chunk, **kwargs)
            with store.lock, store.db:
                h.fill(scope, chunk)
                store.db.execute("UPDATE compartments SET title='winner'")
            return result

        monkeypatch.setattr(h, '_summarize_with_origin', race)
        h.stage(engine.scope, rows)
        assert [row[0] for row in store.db.execute('SELECT title FROM compartments')] == ['winner']
        assert h.status(engine.scope)['staged'] == 0
    finally:
        engine.close()


@pytest.mark.parametrize('platform', ['cli', 'api_server', 'telegram'])
def test_real_provider_and_engine_share_ambient_identity(tmp_path, monkeypatch, platform):
    from contextlib import nullcontext
    from gateway import session_context as host
    from gateway.api_actor import direct_api_actor_scope
    from hermes_3tier import Hermes3TierMemoryProvider

    root = tmp_path / 'memory' / 'entity_registry'
    root.mkdir(parents=True)
    (root / 'objects.json').write_text(json.dumps({
        'owner_person_id': 'person:owner',
        'trusted_owner_scopes': ['cli:local', 'qq:private:42', 'tg:private:42'],
        'entities': {'person:owner': {'accounts': ['cli:local', 'qq:42', 'tg:42'],
                                      'private_only': {'note': 'secret-carbon-canary'}}},
    }), encoding='utf8')
    monkeypatch.setattr(host, '_session_context_engaged', False)

    def run():
        provider = Hermes3TierMemoryProvider(client=Mock())
        provider.initialize('owner', hermes_home=tmp_path, platform=platform)
        engine = PiMagicContextEngine(tmp_path / 'actor.db', embedding={'enabled': False})
        try:
            if platform != 'cli':
                host.set_session_vars(platform=platform, session_id='owner', chat_type='dm', chat_id='42', user_id='42')
            proof = direct_api_actor_scope({'x-hermes-session-key': 'qq:private:42'})
            with proof if platform == 'api_server' else nullcontext():
                engine.on_session_start('owner', platform=platform, hermes_home=tmp_path)
                wire = engine.select_context([dict(role='user', content='hello')])
                assert 'secret-carbon-canary' in str(wire)
                request = {'messages': wire}
                assert provider.request_guard(request, session_id='owner') is None
                assert provider.execution_guard(request, lambda _: 'sent', session_id='owner') == 'sent'
            if platform == 'api_server':
                assert provider.execution_guard(request, lambda _: 'sent', session_id='owner') is None
                with direct_api_actor_scope({'x-hermes-session-key': 'qq:group:42', 'x-hermes-sender-id': '42'}):
                    assert provider.execution_guard(request, lambda _: 'sent', session_id='owner') is None
                    assert provider.request_guard(request, session_id='owner')['reason'].endswith('private-content-blocked')
        finally:
            engine.close()
            provider.shutdown()
    contextvars.Context().run(run)


def test_store_closes_after_fingerprint_error(tmp_path):
    captured = []
    class BrokenStore(Store):
        def _initialize(self, *args):
            captured.append(self.db)
            super()._initialize(*args)
    embeddings = Mock()
    embeddings.check_fingerprints.side_effect = RuntimeError('fingerprint')
    with pytest.raises(RuntimeError, match='fingerprint'):
        BrokenStore(tmp_path / 'store.db', embeddings=embeddings)
    with pytest.raises(sqlite3.ProgrammingError, match='closed'):
        captured[0].execute('SELECT 1')


def test_private_fact_filter_and_normalized_tool_writes(tmp_path):
    from pimc.tools import memory
    from pimc.schema import norm_hash
    store = Store(tmp_path / 'facts.db')
    try:
        first = memory(store, 'p', 'write', content='ＦＯＯ bar')
        assert memory(store, 'p', 'write', content='Foo   BAR') == dict(first, duplicate=True)
        for key in ('content', 'category'):
            with pytest.raises(ValueError, match='unsafe'):
                memory(store, 'p', 'update', **first, **{key: '［Private］hidden'})
        with pytest.raises(ValueError, match='unsafe'):
            memory(store, 'p', 'write', content='Bearer test-value')
        assert store.db.execute('SELECT norm_hash FROM memories').fetchone()[0] == norm_hash('foo bar')
    finally:
        store.close()


def test_schedule_near_epoch_and_inside_uncommitted_write(tmp_path):
    from pimc import schedule_state as state
    policy = state.Policy({})
    slots = policy.schedule(0)
    assert 0 <= slots['verify'] <= 86400
    assert all(0 < policy.crons['verify'].next_due_after(t) - t <= 86400 for t in (0, 1, 3600, 86399))
    store = Store(tmp_path / 'clock.db')
    try:
        rows = state.seed(store, 'p', policy, slots, 0)
        db = store.db
        db.execute("INSERT INTO session_meta(scope_key,session_id,authorized_project) VALUES('s','s','p')")
        assert not state.seed(store, 'q', policy, slots, 0)
        assert state.claim(store, rows['verify'], policy.crons['verify'], slots['verify']) is None
        with state.adhoc(store, 'verify', 'p', 's') as acquired:
            assert not acquired
        assert db.in_transaction
        db.rollback()
        assert store.meta('s') is None
    finally:
        store.close()


def test_dreamer_resilient_request_handles_limit_format_and_repair(tmp_path, monkeypatch):
    from pimc import resilient_http
    engine = PiMagicContextEngine(tmp_path / 'dream.db', embedding={'enabled': False})
    try:
        engine.on_session_start('s')
        engine.dreamer.cfg = {'model': 'offline'}
        post = Mock(side_effect=[(429, None), (400, None), (200, 'bad'),
                                 (200, '<think>hidden</think>```json\n{"ok":true,}\n```')])
        monkeypatch.setattr(resilient_http, '_post', post)
        monkeypatch.setattr(resilient_http, 'time', NS(sleep=Mock()))
        assert engine.dreamer.ask('test', {}, False) == {'ok': True}
        assert post.call_count == 4
        assert 'response_format' not in post.call_args.args[1]
        assert 'Repair the previous response' in post.call_args.args[1]['messages'][0]['content']
    finally:
        engine.close()
