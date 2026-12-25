"""Real Hermes command boundaries, with a profile-local engine and no L2 plugin."""
import asyncio
import json
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import pimc
from gateway.api_actor import direct_api_actor_scope
from gateway.session_context import bound_session_env
from pimc.store import dump


@pytest.fixture
def commands(tmp_path, monkeypatch):
    from hermes_cli import plugins
    handlers = {}
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(pimc, '_resume_maintenance', lambda _: None)
    monkeypatch.setattr(plugins, 'registered_plugin_command', lambda name: name.replace('_', '-'))
    monkeypatch.setattr(plugins, 'get_plugin_command_handler', handlers.get)
    monkeypatch.setattr('gateway.run._load_gateway_config', lambda: {'context': {'engine': 'pimc'}})
    monkeypatch.setattr('pimc.config.post_json', lambda cfg, path, payload: {'data': [
        {'index': i, 'embedding': [1., 0.]} for i, _ in enumerate(payload['input'])]})
    owner = pimc.PiMagicContextEngine(embedding={'provider': 'openai-compatible',
        'base_url': 'https://example.invalid/v1', 'model': 'stub', 'dimensions': 2})
    monkeypatch.setattr('agent.agent_init._select_context_engine', lambda cfg: deepcopy(owner))
    pimc.register(NS(register_context_engine=lambda _: None,
                     register_command=lambda name, fn, description: handlers.update({name: fn})))
    try:
        yield owner, handlers
    finally:
        owner.close(force=True)


@pytest.mark.parametrize('resident', [False, True])
@pytest.mark.parametrize('headers', [None, {'x-hermes-session-key': 'qq:private:42', 'x-hermes-sender-id': '99'}])
def test_downgrade_returns_controlled_refusal(commands, tmp_path, resident, headers, monkeypatch):
    from gateway.platforms.api_server import APIServerAdapter
    from gateway.platforms import api_server_store
    monkeypatch.setattr(api_server_store, 'adapter_persistence', lambda _: None)
    engine = deepcopy(commands[0])
    route = 'qq:private:42'
    with direct_api_actor_scope({'x-hermes-session-key': route}):
        engine.on_session_start('s', platform='api_server', conversation_id=route, hermes_home=tmp_path)
        engine.select_context([{'role': 'user', 'content': 'hello'}])
    agent = NS(session_id='s', context_compressor=engine) if resident else None
    api = NS(_profile_scope=lambda _: nullcontext(), _resident_session_agent=lambda _: (agent, None),
             _ensure_store=lambda: None)
    for cmd in ['/ctx-embed status', '/ctx-status', '/ctx-wrapup --now']:
        result, usage = asyncio.run(APIServerAdapter._run_agent(api, cmd, [], session_id='s',
                                    gateway_session_key=route, actor_headers=headers))
        assert json.loads(result['final_response']) == {'error': 'project authority unavailable'}
        assert usage['total_tokens'] == 0 and result['messages'] == []
        assert engine.store.meta(route)['authorized_project'] == dump([route, False, True])
        assert not engine.should_compress()


@pytest.mark.parametrize('platform', ['telegram', 'discord', 'slack', 'local'])
def test_cold_command_after_normal_conversation(commands, tmp_path, platform, monkeypatch):
    from gateway.config import GatewayConfig, Platform
    from gateway.run import GatewayRunner, _platform_config_key
    from gateway.session import build_session_context, build_session_key
    from gateway.session_local_recovery import local_source
    from gateway.platforms.event import MessageEvent, MessageType
    from gateway.session import SessionSource
    owner, handlers = commands
    sid, key = 'sid', f'agent:main:{platform}:dm:42'
    entry = NS(session_key=key, session_id=sid, created_at=None, updated_at=None)
    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig()
    runner._resident_agent_for = lambda _: None
    runner.session_store = NS(_persistence_for_key=lambda _: None)
    source = SessionSource(platform=Platform(platform), chat_type='dm', user_id='42', chat_id='42')
    if platform == 'local':
        source = local_source(NS(runner=runner), sid, 'web-client')
        key = entry.session_key = build_session_key(source)
    event = MessageEvent(text='/ctx_embed status', source=source, message_type=MessageType.TEXT)
    engine = deepcopy(owner)
    context = build_session_context(source, runner.config, entry, event)
    with runner._session_env_scope(context):
        assert bound_session_env('HERMES_SESSION_PLATFORM') == platform
        engine.on_session_start(sid, hermes_home=tmp_path,
                                platform=_platform_config_key(source.platform), conversation_id=key)
        engine.select_context([dict(role='user', content='hello')])
        engine.handle_tool_call('ctx_memory', dict(action='write', content='an example'))
        if platform == 'local':
            assert engine.project == key and not engine._private
    engine.runtime.index_pool.submit(lambda: None).result(timeout=5)
    with engine.store.lock, engine.store.db:
        engine.store.db.execute('UPDATE memories SET embedding=NULL, model_fingerprint=NULL')
    engine.close()

    runner._session_key_for_source = lambda _: key
    runner._check_slash_access = lambda *_: None
    monkeypatch.setattr(GatewayRunner, 'async_session_store', NS(lookup_by_session_key=AsyncMock(return_value=entry)))

    def send(args):
        if platform != 'local':
            event.text = f'/ctx_embed {args}'
            handled, text, _ = asyncio.run(runner._hm_dispatch_plugin_command(event, source, 'ctx_embed'))
            assert handled
            return json.loads(text)
        return json.loads(asyncio.run(runner._hm_run_plugin_handler(handlers['ctx-embed'], event,
                          source, session_entry=entry, args=args)))
    status = send('status')
    assert status['authorized'] and status['memories']['total'] == 1, status
    assert not bound_session_env('HERMES_SESSION_ID')
    runtime, = owner._resources.values()
    if platform != 'local':
        assert not runtime.store.db.execute('SELECT 1 FROM task_schedule_state WHERE project_key=?', (key,)).fetchone()
    assert status['memories']['null'] == 1
    assert send('drain')['queued']
    runtime.index_pool.submit(lambda: None).result(timeout=5)
    assert send('status')['memories']['compatible'] == 1
