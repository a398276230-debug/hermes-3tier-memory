"""Crash boundaries and background delivery, using only isolated local WALs."""
import json
import multiprocessing
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import Mock

import pytest

from hermes_3tier.spooler import HindsightIngestSpooler
from hermes_3tier.turn_actor import TurnActorMeta, from_cli, from_cron


GROUP = TurnActorMeta('s', 'tg:group:-77', 'tg', 'group', '-77', '2', sender_name='昵称',
                      sender_card='蓝色风筝', trusted_transport=True)
DM = TurnActorMeta('s', 'qq:private:2', 'qq', 'private', '2', '2', trusted_transport=True)
CLI = from_cli('s')
STAMP = '2026-12-15T12:26:45+08:00'


def event(number, **changes):
    return dict(dict(event_id=f'e:{number}', text=f'消息{number}', timestamp=STAMP,
                     triggered_bot_reply=False), **changes)


@pytest.fixture
def registry():
    registry = Mock()
    registry.allow_owner_secrets.side_effect = lambda a: a.platform == 'cli'
    registry.canonical_name.side_effect = lambda a: 'Alice' if a in ('qq:2', 'tg:2') else a
    registry.resolve_person.side_effect = lambda a: 'person:alice' if a in ('qq:2', 'tg:2') else None
    return registry


@pytest.fixture
def client():
    return Mock(retain=Mock(return_value=True))


@pytest.fixture
def now():
    return [1234567890.0]


@pytest.fixture
def restart(tmp_path, registry, client, now):
    return lambda: HindsightIngestSpooler(tmp_path, registry, client, clock=lambda: now[0],
                                          poll_interval=0.03)


def test_untrusted_invalid_and_ephemeral_only_not_persisted(restart, tmp_path, registry, client):
    spool = restart()
    for actor in (replace(GROUP, trusted_transport=False, is_owner_private=True),
                  replace(CLI, trusted_transport=False), None):
        assert not spool.enqueue(actor, event(1))
    registry.canonical_name.assert_not_called()
    for change in [dict(timestamp=None), dict(timestamp='invalid'), dict(event_id=''),
                   dict(text=None), dict(text='<ephemeral-turn-context>hidden</ephemeral-turn-context>')]:
        assert not spool.enqueue(GROUP, event(1, **change))
    spool.close()
    assert (tmp_path / 'pending.jsonl').read_bytes() == b''
    client.retain.assert_not_called()


def test_unsealed_wal_restart_torn_tail_and_receipt_dedup(restart, tmp_path, client, registry):
    spool = restart()
    item = event(1, text='<ephemeral-turn-context>secret</ephemeral-turn-context>今天下雨',
                 assistant_content='无回复')
    assert spool.enqueue(GROUP, item)
    assert not spool.enqueue(GROUP, item)
    assert spool.flush(force=False) == 0
    client.retain.assert_not_called()
    path = tmp_path / 'pending.jsonl'
    line = path.read_text(encoding='utf-8')
    assert json.loads(line)['event_id'] == 'e:1' and 'secret' not in line
    with path.open('ab') as f:
        f.write(b'{"event_id":"torn\xe4')
    registry.canonical_name.side_effect = lambda a: '新名字'
    recovered = restart()  # no close(), simulating an abrupt stop
    assert not recovered.enqueue(GROUP, item)
    assert recovered.enqueue(GROUP, event(2, triggered_bot_reply=True, assistant_content='下雨了'))
    assert recovered.flush() == 1
    bank, body = client.retain.call_args.args
    assert bank == 'tg_group_-77'
    assert body.splitlines() == [f'Alice [person:alice | tg:2 | 名片:蓝色风筝] ({STAMP}): 今天下雨',
                                 f'新名字 [person:alice | tg:2 | 名片:蓝色风筝] ({STAMP}): 消息2',
                                 f'助手 ({STAMP}): 下雨了']
    kwargs = client.retain.call_args.kwargs
    assert kwargs['async_'] is True and kwargs['timestamp'] == STAMP and kwargs['document_id']
    assert not path.read_bytes()
    recovered = restart()
    assert not recovered.enqueue(GROUP, item)
    assert recovered.flush() == 0
    assert client.retain.call_count == 1


def test_assistant_only_never_repeats_user_or_empty_reply(restart, client, registry):
    spool = restart()
    item = event(1, assistant_only=True, triggered_bot_reply=True, assistant_content='答复')
    assert not spool.enqueue(GROUP, dict(item, assistant_content=''))
    assert not spool.enqueue(GROUP, dict(item, triggered_bot_reply=False))
    assert spool.enqueue(GROUP, item)
    assert not spool.enqueue(GROUP, item)
    registry.canonical_name.assert_not_called()
    assert spool.flush() == 1
    assert client.retain.call_args.args[1] == f'助手 ({STAMP}): 答复'


@pytest.mark.parametrize('ack_passive', [True, False])
def test_passive_then_formal_adds_one_reply_across_restarts(restart, client, ack_passive):
    spool = restart()
    assert spool.enqueue(GROUP, event(1))
    if ack_passive:
        assert spool.flush() == 1
    formal = event(1, text='重复的用户正文', triggered_bot_reply=True, assistant_content='好的')
    spool = restart()
    assert not spool.enqueue(DM, formal)
    assert not spool.enqueue(GROUP, dict(formal, assistant_content=''))
    assert spool.enqueue(GROUP, formal)
    assert not restart().enqueue(GROUP, formal)
    assert not restart().enqueue(GROUP, event(1))
    assert restart().flush() == 1
    calls = client.retain.call_args_list
    assert '\n'.join(call.args[1] for call in calls).splitlines() == [
        f'Alice [person:alice | tg:2 | 名片:蓝色风筝] ({STAMP}): 消息1', f'助手 ({STAMP}): 好的']
    assert len({call.kwargs['document_id'] for call in calls}) == 1 + ack_passive
    assert not restart().enqueue(GROUP, formal)


def test_failed_passive_batch_replays_before_its_late_reply(restart, now, client):
    client.retain.side_effect = [False, True, True]
    spool = restart()
    assert spool.enqueue(GROUP, event(1))
    assert spool.flush() == 0
    formal = event(1, triggered_bot_reply=True, assistant_content='迟到的回复')
    assert spool.enqueue(GROUP, formal)
    spool = restart()
    assert not spool.enqueue(GROUP, formal)
    assert spool.flush(force=False) == 0
    now[0] += 1
    assert spool.flush(force=False) == 1
    assert spool.flush() == 1
    failed, replay, reply = client.retain.call_args_list
    assert failed == replay
    assert reply.kwargs['document_id'] != replay.kwargs['document_id']
    assert reply.args[1] == f'助手 ({STAMP}): 迟到的回复'
    assert not restart().enqueue(GROUP, formal)


def test_formal_first_deduplicates_all_later_copies(restart, client):
    formal = event(1, triggered_bot_reply=True, assistant_content='一次')
    assert restart().enqueue(GROUP, formal)
    assert not restart().enqueue(GROUP, event(1))
    assert not restart().enqueue(GROUP, formal)
    assert restart().flush() == 1
    assert not restart().enqueue(GROUP, dict(formal, assistant_only=True))
    assert not restart().enqueue(GROUP, formal)
    assert restart().flush() == 0
    assert client.retain.call_args.args[1].count('一次') == 1


def test_concurrent_formal_duplicates_during_passive_delivery(restart, client):
    first, second = restart(), restart()
    assert first.enqueue(GROUP, event(1))
    formal = event(1, triggered_bot_reply=True, assistant_content='仅一次')
    accepted = []

    def retain(bank, text, **kwargs):
        if '消息1' in text:
            with ThreadPoolExecutor(max_workers=2) as pool:
                accepted.extend(pool.map(lambda spool: spool.enqueue(GROUP, formal), [first, second]))
        return True

    client.retain.side_effect = retain
    assert first.flush() == 2
    assert sorted(accepted) == [False, True]
    assert client.retain.call_args.args[1] == f'助手 ({STAMP}): 仅一次'
    assert not restart().enqueue(GROUP, formal)


def test_complete_fsynced_line_recovered_after_index_crash(restart, monkeypatch, client):
    spool = restart()
    monkeypatch.setattr(spool, '_index_event', Mock(side_effect=SystemExit))
    with pytest.raises(SystemExit):
        spool.enqueue(DM, event(1))
    spool = restart()
    assert not spool.enqueue(DM, event(1))
    assert spool.flush() == 1
    assert client.retain.call_args.args == ('dm_qq_2', f'Alice [person:alice | qq:2] ({STAMP}): 消息1')


def test_crash_after_remote_accept_before_ack_reuses_document(restart, client):
    spool = restart()
    assert spool.enqueue(GROUP, event(1))
    client.retain.side_effect = [SystemExit, True, True]
    with pytest.raises(SystemExit):
        spool.flush()
    spool = restart()
    assert spool.enqueue(GROUP, event(2))
    assert spool.flush() == 2
    first, replay, following = client.retain.call_args_list
    assert first == replay
    assert first.kwargs['document_id'] != following.kwargs['document_id']
    assert '消息1' not in following.args[1]


@pytest.mark.parametrize('actor, limit, age', [(GROUP, 25, 900), (DM, 6, 300), (CLI, 6, 300)])
def test_count_and_age_cutoffs_and_restart(restart, now, client, actor, limit, age):
    spool = restart()
    for i in range(limit - 1):
        assert spool.enqueue(actor, event(i))
    assert spool.flush(force=False) == 0
    assert spool.enqueue(actor, event(limit))
    assert spool.enqueue(actor, event(limit + 1))
    assert spool.flush(force=False) == 1
    assert len(client.retain.call_args.args[1].splitlines()) == limit
    now[0] += age - 1
    spool = restart()
    assert spool.flush(force=False) == 0
    now[0] += 1
    assert spool.flush(force=False) == 1
    assert client.retain.call_args.args[1].endswith(f'消息{limit + 1}')


def test_mixed_banks_and_epoch_timestamps(restart, client):
    spool = restart()
    for number, actor in enumerate([GROUP, DM, CLI, from_cron('s', 'qq:group:8')]):
        assert spool.enqueue(actor, event(number, timestamp=[0, 1700000000, 1700000000000, STAMP][number]))
    assert spool.flush() == 4
    by_bank = {c.args[0]: c for c in client.retain.call_args_list}
    assert set(by_bank) == {'tg_group_-77', 'dm_qq_2', 'owner_private', 'qq_group_8'}
    assert '1970-01-01T00:00:00+00:00' in by_bank['tg_group_-77'].args[1]
    for bank in ('dm_qq_2', 'owner_private'):
        assert by_bank[bank].kwargs['timestamp'] == '2023-11-14T22:13:20+00:00'
    assert 'cron:system' in by_bank['qq_group_8'].args[1]
    assert all(c.args[1].count('消息') == 1 for c in by_bank.values())


def test_failed_batch_backoff_survives_restart_and_does_not_block_another_bank(restart, client, now):
    spool = restart()
    client.retain.side_effect = [False, TimeoutError(), True, True, True]
    assert spool.enqueue(DM, event(1))
    assert spool.flush() == 0
    spool = restart()
    assert spool.enqueue(DM, event(2))
    assert spool.flush(force=False) == 0
    assert client.retain.call_count == 1
    now[0] += 1
    assert spool.flush(force=False) == 0
    assert client.retain.call_count == 2
    assert spool.enqueue(CLI, event(3))
    now[0] += 1
    assert spool.flush(force=False) == 0
    assert client.retain.call_count == 2
    now[0] += 1
    assert spool.flush(force=False) == 1
    assert client.retain.call_args_list[0] == client.retain.call_args_list[1] == client.retain.call_args_list[2]
    assert spool.flush() == 2
    assert not restart().enqueue(CLI, event(3))


def test_failed_bank_does_not_hold_successful_receipts(restart, client):
    spool = restart()
    client.retain.side_effect = lambda bank, *a, **kw: bank != 'dm_qq_2'
    assert spool.enqueue(DM, event(1)) and spool.enqueue(GROUP, event(2))
    assert spool.flush() == 1
    client.retain.side_effect = None
    assert restart().flush() == 1
    assert [c.args[0] for c in client.retain.call_args_list].count('tg_group_-77') == 1


def test_timer_and_background_delivery_do_not_hold_producer_lock(restart, client, now):
    spool = restart()
    started, release = threading.Event(), threading.Event()

    def hold(*args, **kwargs):
        started.set()
        return release.wait(3)

    client.retain.side_effect = hold
    assert spool.enqueue(GROUP, event(1))
    spool.start()
    spool.start()
    try:
        assert not started.wait(0.1)
        now[0] += 900  # no new enqueue to wake the worker
        assert started.wait(2)
        other = restart()
        assert other.enqueue(GROUP, event(2))
        now[0] += 3600  # a stalled request must not lose ownership to a timer
        assert other.flush() == 0
        client.retain.assert_called_once()
    finally:
        release.set()
        spool.close()
    spool.close()
    assert not spool.enqueue(GROUP, event(3))
    assert client.retain.call_count == 2
    assert client.retain.call_args.args[1].endswith('消息2')


def _second_process(root):
    client = Mock()
    registry = Mock()
    registry.canonical_name.return_value = 'Alice'
    registry.resolve_person.return_value = 'person:alice'
    other = HindsightIngestSpooler(root, registry, client)
    assert not other.enqueue(GROUP, event(1))
    assert other.enqueue(GROUP, event(2))
    assert other.flush() == 0
    other.close()
    client.retain.assert_not_called()


def test_separate_process_can_append_but_not_redeliver_inflight(tmp_path, restart, client):
    child = multiprocessing.get_context('spawn').Process(target=_second_process, args=(tmp_path,))

    def retain(*args, **kwargs):
        if not child.pid:
            child.start()
            child.join(timeout=10)
        return True

    client.retain.side_effect = retain
    spool = restart()
    assert spool.enqueue(GROUP, event(1))
    assert spool.flush() == 2
    assert child.exitcode == 0
    assert [call.args[1].split(': ')[-1] for call in client.retain.call_args_list] == ['消息1', '消息2']
    assert not restart().enqueue(GROUP, event(2))


def test_wal_index_mismatch_never_delivers_to_wrong_bank(restart, tmp_path, client):
    spool = restart()
    assert spool.enqueue(GROUP, event(1))
    path = tmp_path / 'pending.jsonl'
    path.write_bytes(path.read_bytes().replace(b'tg_group_-77', b'tg_group_-88'))
    with pytest.raises(OSError, match='index mismatch'):
        spool.flush()
    client.retain.assert_not_called()


def test_concurrent_producers_and_flushers_share_receipts(restart, client):
    spools = [restart(), restart()]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda n: spools[n % 2].enqueue(DM, event(n // 2)), range(28)))
        assert sum(results) == 14
        assert sum(pool.map(lambda spool: spool.flush(), spools)) == 3
    assert client.retain.call_count == 3
    texts = [line.split(': ')[-1] for c in client.retain.call_args_list for line in c.args[1].splitlines()]
    assert len(texts) == len(set(texts)) == 14
