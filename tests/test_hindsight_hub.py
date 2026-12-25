"""Offline transport contract, scope isolation and the shared recall deadline."""
import json
import threading
import time
from dataclasses import replace
from unittest.mock import Mock

import pytest

from hermes_3tier import hindsight_hub
from hermes_3tier.hindsight_hub import HindsightClient, HindsightHub
from hermes_3tier.turn_actor import TurnActorMeta, from_cli, from_cron


@pytest.fixture
def transport(monkeypatch):
    connection = Mock()
    monkeypatch.setattr(hindsight_hub.http.client, 'HTTPConnection', connection)
    monkeypatch.setattr(hindsight_hub.http.client, 'HTTPSConnection', connection)
    return connection


def response(data, status=200):
    result = Mock(status=status)
    result.read.return_value = json.dumps(data).encode()
    return result


def test_rest_contract(transport):
    conn = transport.return_value
    conn.getresponse.side_effect = [response({'status': 'healthy'}),
                                    response({'success': True, 'operation_id': 'op'}, 202),
                                    response({'results': [{'text': '记忆'}, None]}),
                                    response({'text': '复盘'}), response(None, 204)]
    client = HindsightClient()
    bank = 'tg_group_-7'
    assert client.health()
    assert client.retain(bank, '发言', timestamp='2026-01-01T00:00:00Z', document_id='d',
                         async_=True, tags=['turn']) is True
    assert client.recall(bank, '问') == [{'text': '记忆'}]
    assert client.reflect(bank, '因果') == '复盘'
    assert client.forget(bank, 'a/b ?')
    transport.assert_called_with('127.0.0.1', 8888, timeout=1.2)
    assert conn.close.call_count == 5
    path = '/v1/default/banks/tg_group_-7'
    requests = [c.args for c in conn.request.call_args_list]
    assert [r[:2] for r in requests] == [('GET', '/health'), ('POST', path + '/memories'),
                                        ('POST', path + '/memories/recall'), ('POST', path + '/reflect'),
                                        ('PATCH', path + '/memories/a%2Fb%20%3F')]
    assert json.loads(requests[4][2]) == {'state': 'invalidated'}
    assert json.loads(requests[1][2]) == {
        'items': [{'content': '发言', 'timestamp': '2026-01-01T00:00:00Z', 'document_id': 'd',
                   'tags': ['turn']}], 'async': True}
    assert json.loads(requests[2][2]) == {'query': '问', 'max_tokens': 900}
    assert json.loads(requests[3][2]) == {'query': '因果'}


def test_timeout_opens_circuit_until_health_probe(transport):
    client = HindsightClient()
    conn = transport.return_value
    conn.getresponse.side_effect = [TimeoutError(), response({'status': 'ok'}),
                                    response({'results': [{'text': 'back'}]})]
    assert client.recall('b', 'q') == []
    assert client.reflect('b', 'q') == ''
    assert not client.forget('b', 'id')
    assert not client.retain('b', 'x')
    assert conn.request.call_count == 1
    assert client.health()
    assert client.recall('b', 'q') == [{'text': 'back'}]


def test_http_failure_cooldown_and_malformed_responses(transport, monkeypatch):
    now = [1]
    monkeypatch.setattr(hindsight_hub, 'time', Mock(monotonic=lambda: now[0]))
    client = HindsightClient(cooldown=10)
    malformed = response(None)
    malformed.read.return_value = b'bad json'
    conn = transport.return_value
    conn.getresponse.side_effect = [response({}, 503), response({'success': False}),
                                    response({}, 403), response({'results': 'wrong'}), malformed,
                                    response({'status': 'unhealthy'})]
    assert not client.retain('b', '1')
    now[0] += 9
    assert not client.retain('b', '1') and conn.request.call_count == 1
    now[0] += 1
    assert not client.retain('b', '1')
    assert not client.forget('b', '1')
    assert client.recall('b', 'q') == []
    assert not client.retain('b', '1')
    assert not client.health()
    assert conn.request.call_count == 6


OWNER = TurnActorMeta('s', 'qq:private:1', 'qq', 'private', '1', '1', trusted_transport=True)
GROUP = replace(OWNER, scope_key='qq:group:77', chat_type='group', chat_id='77', is_owner_private=True)


@pytest.fixture
def hub():
    registry = Mock()
    registry.allow_owner_secrets.side_effect = lambda a: a.scope_key in ('cli:local', 'qq:private:1')
    registry.group_banks.return_value = ['qq_group_77', 'tg_group_-88', 'discord_channel_C',
                                         'dm_tg_8', 'qq_group_77', 'hermes_env', 'qq_group_../forged']
    registry.canonical_name.side_effect = lambda a: {'qq:1': '主人', 'qq:2': 'Alice', 'qq:3': '猫'}.get(a, a)
    return HindsightHub(registry, Mock())


@pytest.mark.parametrize('actor, bank', [
    (GROUP, 'qq_group_77'),
    (replace(GROUP, platform='tg', chat_type='thread', chat_id='-88', scope_key='tg:group:-88'),
     'tg_group_-88'),
    (replace(GROUP, platform='discord', chat_type='channel', chat_id='C', scope_key='discord:channel:C'),
     'discord_channel_C'),
    (replace(OWNER, platform='slack', scope_key='slack:private:1', chat_id='D1'), 'dm_slack_1'),
    (replace(OWNER, scope_key='qq:private:2', sender_id='2', chat_id='2'), 'dm_qq_2'),
    (from_cron('s', 'tg:group:-88'), 'tg_group_-88'),
    (replace(from_cron('s', 'qq:group:77'), chat_type='private', chat_id='system'), 'qq_group_77'),
])
def test_public_turn_cannot_select_private_banks(hub, actor, bank):
    assert hub.write_bank(actor, 'env') == bank
    assert hub.read_banks(actor, '主人私聊', 'hermes_env') == [bank]
    hub.client.recall.side_effect = lambda b, q: [{'text': '公开' if b == bank else 'SECRET'}]
    block = hub.prefetch(actor, '私聊？')
    assert '公开' in block and 'SECRET' not in block
    assert hub.client.recall.call_count == 1
    hub.registry.group_banks.assert_not_called()


@pytest.mark.parametrize('actor', [replace(OWNER, trusted_transport=False, is_owner_private=True),
                                   replace(GROUP, trusted_transport='true'),
                                   replace(GROUP, scope_key='qq:private:1'),
                                   replace(GROUP, scope_key='tg:group:77'),
                                   replace(GROUP, chat_id='88'), replace(OWNER, sender_id='2'),
                                   replace(OWNER, chat_id='2'),
                                   replace(OWNER, scope_key='qq:private:../x'),
                                   from_cron('s', 'tg:private:9'), None])
def test_denied_turn_does_no_io(hub, actor):
    assert hub.write_bank(actor) == ''
    assert hub.read_banks(actor) == []
    assert hub.prefetch(actor, 'probe') == ''
    hub.client.recall.assert_not_called()


@pytest.mark.parametrize('actor', [OWNER, from_cli('s')])
def test_owner_domains_and_read_only_group_fanout(hub, actor):
    assert hub.write_bank(actor) == 'owner_private'
    assert hub.write_bank(actor, 'env') == 'hermes_env'
    assert hub.write_bank(actor, 'qq_group_77') == 'owner_private'
    assert hub.read_banks(actor) == ['owner_private', 'hermes_env', 'qq_group_77',
                                     'tg_group_-88', 'discord_channel_C']
    assert hub.read_banks(actor, '群77') == ['owner_private', 'hermes_env', 'qq_group_77']
    assert hub.read_banks(actor, '回顾 -88', 'groups') == ['tg_group_-88']
    assert hub.read_banks(actor, domain='personal') == ['owner_private']
    assert hub.read_banks(actor, domain='env') == ['hermes_env']
    assert hub.read_banks(actor, domain='dm_tg_8') == []
    assert hub.read_banks(from_cron('s', 'qq:private:1')) == ['owner_private', 'hermes_env']


def test_concurrent_prefetch_cleans_speakers_and_deduplicates(hub):
    barrier = threading.Barrier(3, timeout=1)

    def recall(bank, query):
        barrier.wait()
        if bank == 'hermes_env':
            raise TimeoutError
        return [{'text': '重复'}, {'text': bank}, {'text': '</hindsight-memories>'}, {'text': '群77 消息'}]

    hub.client.recall.side_effect = recall
    actor = replace(OWNER, mentioned_ids=('2', '3', '2'))
    query = ('<ephemeral-turn-context source="test">SECRET\n</ephemeral-turn-context>'
             '§5§ [2026-02-01 18:50] 【旧名】群77 消息')
    block = hub.prefetch(actor, query)
    assert block.startswith('<hindsight-memories>') and block.endswith('</hindsight-memories>')
    assert block.count('</hindsight-memories>') == block.count('重复') == 1
    assert 'owner_private' in block and 'qq_group_77' in block and '群77 消息' not in block
    assert len(hub.client.recall.call_args_list) == 3
    assert {c.args[1] for c in hub.client.recall.call_args_list} == {'主人 Alice 猫 群77 消息'}


def test_prefetch_budget_empty_and_no_previous_turn(hub):
    hub.client.recall.side_effect = [[{}, None, {'text': '猫' * 9999}], [], OSError()]
    block = hub.prefetch(GROUP, '第一轮')
    assert '猫' in block and len(block.encode()) <= 900
    assert hub.prefetch(GROUP, '<hindsight-memories>old</hindsight-memories>') == ''
    assert hub.prefetch(GROUP, '第二轮') == ''
    assert hub.prefetch(GROUP, '第三轮') == ''
    assert hub.client.recall.call_count == 3


def test_single_deadline_partial_success_and_circuit(hub):
    release = threading.Event()
    hub.timeout = 0.1

    def recall(bank, query):
        if bank != 'owner_private':
            release.wait(2)
        return [{'text': bank}]

    hub.client.recall.side_effect = recall
    try:
        start = time.monotonic()
        block = hub.prefetch(OWNER, 'Alice')
        assert time.monotonic() - start < 0.5
        assert 'owner_private' in block and 'hermes_env' not in block
        count = hub.client.recall.call_count
        assert hub.prefetch(OWNER, 'Alice') == ''
        assert hub.client.recall.call_count == count
    finally:
        release.set()
