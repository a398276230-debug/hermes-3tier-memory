import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hermes_3tier import CURRENT_TURN_ACTOR, Hermes3TierMemoryProvider, register
from hermes_3tier.turn_actor import from_api_headers, from_cli, from_cron, from_gateway_source
from pimc import PiMagicContextEngine


SECRET = 'orchard-private-75'
GROUP = from_gateway_source('s', dict(platform='telegram', chat_type='group', chat_id=-6, user_id=3, user_name='Jane'))


@pytest.fixture
def provider(tmp_path, monkeypatch):
    root = tmp_path/'memory'/'entity_registry'
    root.mkdir(parents=True)
    (root/'objects.json').write_text(json.dumps({
        'owner_person_id': 'person:owner', 'trusted_owner_scopes':['cli:local', 'tg:private:3'],
        'entities': {'person:owner': {'canonical_name':'Jane', 'accounts':['cli:local', 'tg:3', 'qq:3'],
                     'private_only': {'note': SECRET}, 'scope_overlays':{'tg:group:-6':{'pinned':True}}}}}), encoding='utf8')
    ctx = SimpleNamespace(register_memory_provider=Mock(), register_middleware=Mock(), register_hook=Mock())
    register(ctx)
    p = ctx.register_memory_provider.call_args.args[0]
    assert p.is_available() and not p.registry
    assert {call.args[0] for call in ctx.register_middleware.call_args_list} == {'llm_request','llm_execution'}
    assert ctx.register_hook.call_args.args[0] == 'pre_gateway_dispatch'
    p.client = Mock()
    p.client.recall.return_value = [{'text':'remembered task', 'id':'record'}]
    p.client.reflect.return_value = 'reasoning'
    p.client.health.return_value = p.client.retain.return_value = p.client.forget.return_value = True
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    p.initialize('s', hermes_home=tmp_path)
    token = CURRENT_TURN_ACTOR.set(GROUP)
    try:
        yield p
    finally:
        CURRENT_TURN_ACTOR.reset(token)
        p.shutdown()


def test_actual_tool_routes_and_correction(provider):
    p = provider
    def call(name, **kwargs):
        return json.loads(p.handle_tool_call(name, kwargs))
    assert len(p.get_tool_schemas()) == 5
    assert call('entity_admin', action='list')['error'] == 'forbidden'
    assert SECRET not in str(call('entity_lookup',query='Jane'))
    proposal = call('entity_propose',person_id='person:owner',patch={'aliases':['J']})
    assert call('memory_remember',fact='event',category='env')['bank'] == 'tg_group_-6'
    assert call('memory_search',query='who',domain='env',deep_reflect=True) == {'tg_group_-6':'reasoning'}
    assert call('memory_forget',target_query='event',correction='today')['corrected']
    p.client.forget.assert_called_once_with('tg_group_-6','record')
    assert p.client.retain.call_args.args == ('tg_group_-6','[SUPERSEDED] today')
    p.client.forget.return_value = False
    assert not call('memory_forget',target_query='old',correction='bad')['ok']
    assert p.client.retain.call_count == 2
    CURRENT_TURN_ACTOR.set(from_cli('s'))
    assert len(p.get_tool_schemas()) == 6
    assert call('entity_admin', action='approve',person_id=proposal['proposal_id'])['aliases'] == ['J']
    assert call('memory_remember',fact='config',category='env')['bank'] == 'hermes_env'
    assert call('memory_remember',fact='meeting')['bank'] == 'owner_private'
    assert set(call('memory_search',query='who')) == {'owner_private','hermes_env','tg_group_-6'}
    assert p.handle_entity_api('GET',{'path':'/api/memory/health'}) == {'status':200,'data':{'hindsight':True}}
    p.on_session_switch('next')
    assert call('memory_search',query='who')['error'] == 'forbidden'
    assert p.prefetch('who',session_id='s') == ''


@pytest.mark.parametrize('actor',[GROUP, from_cron('s','tg:group:-6'),from_api_headers('s',{},False),None])
def test_canary_short_circuits_execution_even_on_request_middleware_bypass(provider, actor, caplog):
    CURRENT_TURN_ACTOR.set(actor)
    send = Mock(return_value='sent')
    req = {'messages':[{'role':'assistant','content':SECRET}]}
    replacement = provider.request_guard(req,session_id='s')
    assert SECRET not in str(replacement) and SECRET not in caplog.text
    for payload in (replacement['request'],req):
        assert provider.execution_guard(payload,send,session_id='s') is None
    send.assert_not_called()
    assert provider.execution_guard({'messages':[]},send,session_id='s') == 'sent'
    assert provider.handle_entity_api('GET', {})['status'] == 403
    CURRENT_TURN_ACTOR.set(from_cli('s'))
    assert provider.execution_guard(req,send,session_id='s') == 'sent'


def test_registered_provider_to_pimc_and_passive_to_sync(provider):
    source = dict(platform='tg',chat_id=-6,scope_key='tg:group:-6',sender_id=3, text='question',
                  event_id='tg:msg:-6:77',timestamp=1500000000)
    events = [source,source,dict(source,scope_key='tg:private:3'),dict(source,chat_id=12)]
    assert provider.ingest_passive_events(events) == {'accepted':1,'skipped':3}
    block = provider.prefetch('question',session_id='s')
    assert '<hindsight-memories>' in block
    e = PiMagicContextEngine(session_id='s')
    raw = [dict(role='user',content='question',message_id=77)]
    out = e.select_context(raw,ephemeral_blocks=[block])
    assert 'Jane' in out[0]['content'] and 'remembered task' in out[-1]['content']
    assert SECRET not in str(out) and 'remembered task' not in e.handle_tool_call('ctx_expand',{'tag':1})
    e.close()
    for _ in range(2):
        provider.sync_turn('question','answer',messages=raw)
    provider.spool.flush()
    bank, text = provider.client.retain.call_args.args
    assert bank == 'tg_group_-6'
    assert text.count('question') == text.count('answer') == 1
    assert 'remembered task' not in text


def test_external_provider_namespace(monkeypatch, provider):
    import sys
    module = sys.modules['hermes_3tier']
    monkeypatch.setitem(sys.modules, 'user_plugins.hermes_3tier__source_1234', module)
    monkeypatch.delitem(sys.modules, 'hermes_3tier')
    e = PiMagicContextEngine(session_id='s')
    try:
        out = e.select_context([{'role':'user','content':'hi'}])
        assert e._authority is provider and e.scope == GROUP.scope_key
        assert 'Jane' in out[0]['content'] and SECRET not in str(out)
    finally:
        e.close()


def test_nonprimary_does_not_persist(tmp_path):
    p = Hermes3TierMemoryProvider(client=Mock())
    p.initialize('sub', hermes_home=tmp_path,agent_context='subagent')
    assert {s['name'] for s in p.get_tool_schemas()} == {'memory_search','entity_lookup'}
    assert not (tmp_path/'memory'/'hindsight_spool').exists()
    p.shutdown()
