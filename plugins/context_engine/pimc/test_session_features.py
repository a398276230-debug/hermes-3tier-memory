"""End-to-end plugin snapshots, scoped tools and both Hermes slash-command sinks."""
import asyncio
import hashlib
import json
import logging
import os
from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import pimc
from pimc.store import dump, tokens


def _tool(engine, name, **args):
    return json.loads(engine.handle_tool_call('ctx_' + name, args))


def _prefix(request):
    return hashlib.sha256(dump(request[:3]).encode()).hexdigest()


def _history():
    return [dict(role='user', content='quartz ledger'),
            dict(role='assistant', tool_calls=[dict(id='call')]),
            dict(role='tool', tool_call_id='call', content='quartz result' * 100),
            dict(role='assistant', content='done'),
            dict(role='user', content='tail'), dict(role='assistant', content='answer'),
            dict(role='user', content='now')]


def test_scoped_tools_frozen_memory_and_ephemeral_notes(tmp_path):
    template = pimc.PiMagicContextEngine(tmp_path / 'index.db', memory={'budget_tokens': 40})
    first, second, stranger = (deepcopy(template) for _ in range(3))
    try:
        for eng, sid, project in ((first, 'a', 'work'), (second, 'b', 'work'), (stranger, 'c', 'other')):
            eng.on_session_start(sid, scope_key=project)
        assert {s['name'] for s in first.get_tool_schemas()} == {
            'ctx_memory', 'ctx_note', 'ctx_expand', 'ctx_reduce', 'ctx_search'}
        messages = _history()
        frozen = _prefix(first.select_context(messages))
        mem = _tool(first, 'memory', action='write', content='quartz rules', importance=.99)['id']
        _tool(first, 'memory', action='write', content='low ' * 300, importance=.1)
        note = _tool(first, 'note', action='write', content='finish report')['id']
        # GAP-09: notes are strictly session-isolated even when sessions share project='work'.
        assert _tool(second, 'note', action='update', id=note, content='review report')['changed'] == 0
        assert _tool(second, 'note', action='read') == []
        assert _tool(first, 'note', action='update', id=note, content='review report')['changed'] == 1
        assert _tool(first, 'note', action='read')[0]['content'] == 'review report'
        assert _tool(stranger, 'note', action='dismiss', id=note)['changed'] == 0
        assert _tool(stranger, 'memory', action='delete', id=mem)['deleted'] == 0
        assert _tool(stranger, 'search', query='quartz') == []
        # Plain notes are silent until a work boundary or a resumed conversation.
        assert 'review report' not in dump(first.select_context(messages))
        with first.store.db:
            first.store.db.execute('UPDATE session_meta SET note_trigger_pending=1 WHERE scope_key=?', (first.scope,))
        resumed = [*messages, dict(role='assistant', content='ok'), dict(role='user', content='resumed')]
        for i in range(10):
            request = first.select_context(resumed)
            assert _prefix(request) == frozen
            assert 'review report' in request[-1]['content'] and '<note-nudge>' not in dump(request[:-1])
            assert 'review report' not in dump(_tool(first, 'expand', tag=7))
        assert _tool(second, 'note', action='dismiss', id=note)['changed'] == 0
        assert _tool(first, 'note', action='dismiss', id=note)['changed'] == 1
        assert _tool(first, 'note', action='read') == []
        assert 'note-nudge' not in dump(first.select_context(messages))
        assert _tool(first, 'reduce', drop_tags=[3], reason='consumed') == {'queued': [3]}
        first._usage.keep = 2
        kept = first.compress(messages)
        assert kept == messages[4:]
        assert _tool(first, 'expand', tag=3, verbose=True)[0]['content'] == messages[2]['content']
        hits = _tool(first, 'search', query='quartz', limit=20)
        assert {hit['source'] for hit in hits} == {'memory', 'chapter', 'message'}
        assert all(hit['score'] > 1/61 for hit in hits if hit['source'] == 'memory')
        assert _tool(second, 'expand', tag=1) == []
        # Same authorized channel/project can retrieve off-desk transcript history across /new.
        assert {h['source'] for h in _tool(second, 'search', query='quartz')} == {'memory', 'chapter', 'message'}
        body = second.select_context([{'role': 'user', 'content': 'start'}])[1]['content']
        assert 'quartz rules' in body and 'low ' not in body
        assert tokens(body.split('<session-history>')[0].strip()) <= 40
        assert 'quartz' not in dump(stranger.select_context(messages[-1:]))
        assert _tool(second, 'memory', action='delete', id=mem)['deleted'] == 1
        post_delete = _tool(second, 'search', query='quartz')
        assert {h['source'] for h in post_delete} == {'chapter', 'message'}
        assert all(h['source'] != 'memory' for h in post_delete)
        assert 'quartz rules' not in dump(second.select_context([], force=True))
    finally:
        template.close()


def test_remote_index_is_batched_coordinate_checked_and_retrievable(tmp_path, monkeypatch):
    requests = []

    def post(cfg, path, payload):
        requests.append(payload['input'])
        if isinstance(payload['input'], list):
            return {'data': [{'index': 1, 'embedding': [0, 1]}, {'index': 0, 'embedding': [1, 0]}]}
        return {'data': [{'embedding': [1, 0]}]}

    monkeypatch.setattr('pimc.config.post_json', post)
    e = pimc.PiMagicContextEngine(tmp_path / 'batch.db', embedding={'provider': 'openai-compatible',
                                 'model': 'demo', 'dimensions': 2})
    try:
        rows = [dict(role='user', content='one'), dict(role='user', content='two')]
        e.on_turn_complete(rows)
        e._usage.vector_job.result(timeout=5)
        hits = _tool(e, 'search', query='semantic')
        assert requests == [['two', 'one'], 'semantic'] and [hit['tag'] for hit in hits] == [2]
        with e.store.lock, e.store.db:
            e.store.db.execute('DELETE FROM messages_fts')  # pre-upgrade session
        assert {hit['tag'] for hit in _tool(e, 'search', query='one')} == {1, 2}
    finally:
        e.close()


def test_configured_policy_disabled_memory_and_embedding(tmp_path):
    e = pimc.PiMagicContextEngine(tmp_path/'policy.db', memory={'enabled': False}, embedding={'enabled': False},
                                 cache_ttl=19, context_length=10000,
                                 execute_threshold_percentage=70)
    try:
        e.select_context(_history())
        assert not e.should_compress(6999) and e.should_compress(7000)
        e.update_from_response({'prompt_tokens': 8000})
        e.select_context(_history())
        assert e.last_pass == 'busting' and e.cache_ttl == 19
        e.update_from_response({'prompt_tokens': 9500})
        e.select_context(_history())
        assert e.last_pass == 'emergency' and e.cache_ttl == 19
        assert 'error' in _tool(e, 'memory', action='write', content='blocked')
        assert 'error' in _tool(e, 'note', action='read')
        assert _tool(e, 'search', query='quartz')[0]['source'] == 'message'
        assert e.store.db.execute('SELECT count(*) FROM message_vectors').fetchone()[0] == 0
    finally:
        e.close()


def test_fingerprint_mismatch_skips_incompatible_vectors_but_keeps_fts(tmp_path, caplog, monkeypatch):
    path = tmp_path / 'cross.db'
    e = pimc.PiMagicContextEngine(path)
    e.select_context(_history())
    assert _tool(e, 'search', query='quartz')[0]['score'] > 1/61
    e.close()
    with caplog.at_level(logging.WARNING):
        monkeypatch.setattr('pimc.config.post_json', lambda *args: {'data': [{'embedding': [1, 0]}]})
        other = pimc.PiMagicContextEngine(path, embedding={'provider': 'openai-compatible', 'model': 'different'})
        try:
            hits = _tool(other, 'search', query='quartz')
            assert hits and hits[0]['score'] == 1/61 and 'mismatch' in caplog.text
        finally:
            other.close()


@pytest.mark.parametrize('channel', ['cli', 'gateway'])
def test_all_registered_commands_in_two_live_agents(tmp_path, monkeypatch, channel):
    if os.environ.get('PIMC_HOST_ROOT'):
        monkeypatch.syspath_prepend(os.environ['PIMC_HOST_ROOT'])
    import cli
    from gateway.run_inbound import GatewayInboundMixin
    from hermes_cli import plugins
    from agent.agent_init import _inject_context_engine_tools

    from plugins.context_engine import _EngineCollector
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent, MessageType
    from gateway.session import SessionSource

    commands, out = {}, []
    ctx = _EngineCollector('pimc')
    manager = NS(_plugin_commands=commands)
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(plugins, 'get_plugin_manager', lambda: manager)
    monkeypatch.setattr(plugins, '_ensure_plugins_discovered', lambda: manager)
    monkeypatch.setattr(cli, '_ensure_skill_commands', lambda: {})
    monkeypatch.setattr(cli, 'get_skill_bundles', lambda: {})
    monkeypatch.setattr(cli, '_cprint', out.append)
    pimc.register(ctx)
    assert set(commands) == {'ctx-status', 'ctx-flush', 'ctx-wrapup', 'ctx-recomp', 'ctx-dream', 'ctx-embed'}
    agents = {}
    for sid in ('target', 'other'):
        engine = deepcopy(ctx.engine)
        agent = agents[sid] = NS(session_id=sid, context_compressor=engine, tools=[], valid_tool_names=set(),
                                enabled_toolsets=None, _session_db=None, platform='gateway', model='mock')
        _inject_context_engine_tools(agent)
        assert len(agent._context_engine_tool_names) == 5 and engine.session_id == sid
    runner = GatewayInboundMixin()
    runner._draining = False
    runner._hm_quick_commands = runner._gateway_plain_command_handlers = runner._gateway_idle_command_handlers = dict
    runner._session_key_for_source = lambda source: source.chat_id
    runner._cached_agent_for = agents.get
    runner.async_session_store = NS(lookup_by_session_key=AsyncMock(side_effect=lambda key: NS(session_id=key)))
    runner._check_slash_access = lambda *args: None
    runner._hm_command_hooks = AsyncMock(return_value=(False, None, None))

    def send(cmd, args='', sid='target'):
        if channel == 'cli':
            shell = object.__new__(cli.HermesCLI)
            shell.agent, shell.session_id, shell.config = agents[sid], sid, {}
            assert shell.process_command(f'/{cmd} {args}')
            return out.pop()
        source = SessionSource(platform=Platform.TELEGRAM, chat_type='dm', chat_id=sid, user_id=sid)
        event = MessageEvent(text='/' + cmd.replace('-', '_') + ' ' + args, source=source, message_type=MessageType.TEXT)
        handled, result = asyncio.run(runner._hm_dispatch_idle_commands(event, source, sid))
        assert handled
        return result

    e = agents['target'].context_compressor
    try:
        messages = _history()
        e.select_context(messages)
        status = json.loads(send('ctx-status'))
        assert status['session_id'] == 'target' and status['cache'] == 'hot' and status['tokens'] > 0
        assert status['embedding']['backend'] == 'local-hash-fallback'
        coverage = json.loads(send('ctx-embed', 'status'))
        assert 'memories' in dump(coverage) and 'chapter_chunks' in dump(coverage)
        assert 'Usage' in send('ctx-embed', 'unknown') and not e.should_compress()
        assert 'Usage' in send('ctx-wrapup', '-1') and not e.should_compress()
        assert 'queued' in send('ctx-wrapup', '2') and e.should_compress()
        assert not agents['other'].context_compressor.should_compress()
        kept = e.compress(messages)
        assert kept == messages[4:] and kept[0]['role'] == 'user'
        assert 'queued' in send('ctx-flush') and e.should_compress()
        e.compress(kept)
        with e.store.lock, e.store.db:
            e.store.db.execute("UPDATE compartments SET p1='wrong'")
        assert 'rebuilt 4' in send('ctx-recomp')
        assert 'quartz ledger' in e.select_context(kept)[1]['content']
        assert 'queued' in send('ctx-dream')
        e.dreamer.pool.submit(lambda: None).result(timeout=5)
        assert json.loads(send('ctx-status'))['dreamer']['state'] == 'skipped'
        other = json.loads(send('ctx-status', sid='other'))
        assert other['dreamer']['state'] == 'idle' and other['chapters'] == 0 and not other['flush_requested']
    finally:
        ctx.engine.close()


def test_multimodal_base64_tokens_and_midturn_noop_deferral(tmp_path):
    from .store_helpers import IMAGE_TOKEN_ESTIMATE, tokens

    b64_blob = 'A' * 240_000  # ~80k raw text tokens if miscounted as ASCII text
    mm_msg = {
        'role': 'tool',
        'tool_call_id': 'call_img_1',
        'content': [
            {'type': 'text', 'text': 'Image loaded into your context'},
            {'type': 'image_url', 'image_url': {'url': f'data:image/png;base64,{b64_blob}'}},
        ],
    }
    inline_msg = {
        'role': 'tool',
        'tool_call_id': 'call_img_2',
        'content': f'Loaded inline data:image/jpeg;base64,{b64_blob} ok',
    }
    assert IMAGE_TOKEN_ESTIMATE <= tokens(mm_msg) < IMAGE_TOKEN_ESTIMATE + 200
    assert IMAGE_TOKEN_ESTIMATE <= tokens(inline_msg) < IMAGE_TOKEN_ESTIMATE + 200

    # Engine with 400k window and 150k threshold: 4 base64 images + 84,775 real prompt tokens
    # must NOT falsely exceed 150,000 threshold or report overflow in should_compress_info.
    e = pimc.PiMagicContextEngine(
        tmp_path / 'mm.db',
        memory={'enabled': False},
        embedding={'enabled': False},
        context_length=400_000,
        execute_threshold_tokens=150_000,
    )
    try:
        msgs = [
            {'role': 'user', 'content': 'check these four screenshots'},
            {'role': 'assistant', 'content': '', 'tool_calls': [{'id': f'c{i}', 'function': {'name': 'vision', 'arguments': '{}'}} for i in range(4)]},
            *[
                {
                    'role': 'tool',
                    'tool_call_id': f'c{i}',
                    'content': [
                        {'type': 'text', 'text': 'Image loaded'},
                        {'type': 'image_url', 'image_url': {'url': f'data:image/png;base64,{b64_blob}'}},
                    ],
                }
                for i in range(4)
            ],
        ]
        e.select_context(msgs)
        assert not e.should_compress(84_775)
        assert e.should_compress_info(84_775) == (False, None)

        # Simulate mid-turn over-threshold pressure (< 0.88 emergency) where auto compress()
        # defers (cut=0, stubs={}) waiting on background staging: it must return input identity
        # and suppress repeated empty spins until turn completion or emergency pressure.
        long_msgs = [{'role': 'user' if i % 2 == 0 else 'assistant', 'content': f'turn {i} ' + ('x' * 600)} for i in range(20)]
        e.select_context(long_msgs)
        assert e.should_compress(160_000)
        out = e.compress(long_msgs, current_tokens=160_000)
        assert out is long_msgs
        assert not e.should_compress(160_000)
        assert e.should_compress_info(160_000) == (False, None)
        # Emergency pressure (>= 0.88 of 400k = 352k) still overrides the deferral immediately.
        assert e.should_compress(360_000)
        # Completing the turn clears the mid-turn deferral cleanly.
        e.on_turn_complete(long_msgs, usage={'prompt_tokens': 160_000})
        assert e.should_compress(160_000)
    finally:
        e.close()

