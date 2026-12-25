import hashlib
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from pimc import PiMagicContextEngine, clean_message, register
from pimc.store import MARK, dump


def test_host_contract_and_registration(tmp_path):
    engines, commands = [], {}
    register(SimpleNamespace(register_context_engine=engines.append,
                             register_command=lambda n, f, d: commands.update({n:f})))
    e, = engines
    assert e.name == 'pimc' and e.supports_in_place_reset
    assert {s['name'] for s in e.get_tool_schemas()} == {'ctx_expand','ctx_search','ctx_reduce'}
    e.on_session_start('sid', hermes_home=tmp_path)
    e.update_model('m', 10000)
    e.update_from_response(dict(prompt_tokens=6500, completion_tokens=12))
    assert e.should_compress() and not e.should_compress(6499)
    assert e.last_total_tokens == 6512
    commands['ctx-flush']()
    assert e.flush_requested
    assert not (tmp_path / 'state.db').exists()
    e.on_session_end('sid', [])


def test_ten_hot_turns_staging_and_refresh(tmp_path):
    clock = [86390.0]
    e = PiMagicContextEngine(tmp_path/'index.db', clock=lambda:clock[0], context_length=500000)
    messages = [dict(role='user' if i%2==0 else 'assistant', content=f'chapter fox {i}'+'。'*500) for i in range(100)]
    messages = e.compress(messages)
    first = e.select_context(messages, entity_directory='initial', tool_schemas=['first'])
    messages = messages[-40:]
    messages += [dict(role='user' if i%2==0 else 'assistant', content='夜班'+str(i)+'。'*500) for i in range(60)]
    e.on_turn_complete(messages)
    e.historian.future.result()
    assert e.store.db.execute("SELECT count(*) FROM compartments WHERE status='staged'").fetchone()[0]
    hashes = set()
    for i in range(10):
        clock[0] += 20
        messages.append(dict(role='user', content=str(i)))
        current = e.select_context(messages, entity_directory='changed', tool_schemas=['different',i])
        assert e.last_pass == 'stable'
        assert current[:3] == first[:3] and e.frozen_tools == ['first']
        hashes.add(hashlib.sha256(dump([current[:3], e.frozen_tools]).encode()).hexdigest())
    assert len(hashes) == 1
    clock[0] += 300
    assert e.should_compress()
    messages = e.compress(messages)
    refreshed = e.select_context(messages, entity_directory='changed')
    assert refreshed[:3] != first[:3] and 'changed' in refreshed[0]['content']
    hits = json.loads(e.handle_tool_call('ctx_search', {'query':'夜班'}))
    assert hits and hits[0]['score'] > 1/61
    from sqlite_support import is_sqlite_wal_reset_vulnerable
    expected_mode = 'delete' if is_sqlite_wal_reset_vulnerable() else 'wal'
    assert e.store.db.execute('PRAGMA journal_mode').fetchone()[0] == expected_mode
    e.close()


def test_ephemeral_is_detached_multimodal_and_not_replayed():
    e = PiMagicContextEngine()
    msg = dict(role='user', _created_at=100, content=[dict(type='text', text='<ephemeral-turn-context source="qq">lore</ephemeral-turn-context>real'), dict(type='image_url', image_url={'url':'a'})])
    before = deepcopy(msg)
    clean, blocks = clean_message(msg)
    assert 'lore' not in dump(clean) and blocks == ['lore']
    out = e.select_context([msg], ephemeral_blocks=['<hindsight-memories>mem</hindsight-memories>'])
    assert msg == before and 'mem</' in dump(out[-1]) and dump(out).count('lore') == 1
    assert out[-1]['content'][-1] == msg['content'][-1]
    assert '_created_at' not in dump(out) and 'lore' not in e.handle_tool_call('ctx_expand', {'tag':1})
    again = e.select_context([msg, dict(role='assistant', content='ok', _created_at=1000)])
    assert 'lore' not in dump(again) and '[+15m]' in dump(again)
    e.close()


@pytest.mark.parametrize('pressure,expected', [(45000,'stable'), (64999,'stable'), (65000,'busting'), (94999,'busting'), (95000,'emergency')])
def test_pressure(pressure, expected):
    e = PiMagicContextEngine(context_length=100000)
    e.select_context([])
    e.update_from_response({'prompt_tokens':pressure})
    e.select_context([dict(role='user',content='ask')])
    assert e.last_pass == expected
    e.close()


def test_official_threshold_bands_and_model_overrides(tmp_path):
    e = PiMagicContextEngine(tmp_path / 'thresholds.db', context_length=400000)
    try:
        assert e.threshold_percent == .65
        assert e.threshold_tokens == 260000
        assert e.thresholds == dict(soft=.63, force_materialization=.85, emergency=.95)
        assert not e.should_compress(259999) and e.should_compress(260000)

        e.update_model('demo-chat', 400000, provider='example')
        e._configure()
        assert e.threshold_percent == .65 and e.thresholds['force_materialization'] == .85
        e._overrides['execute_threshold_percentage'] = {'default': 65, 'example/demo-chat': 70}
        e._configure()
        assert e.threshold_percent == .70 and e.threshold_tokens == 280000
        assert e.thresholds == dict(soft=.68, force_materialization=.85, emergency=.95)

        e._overrides['execute_threshold_tokens'] = {'demo-chat': 500000}
        e._configure()
        assert e.threshold_percent == .90 and e.threshold_tokens == 360000
        assert e.thresholds == dict(soft=.88, force_materialization=.92, emergency=.95)

        e.update_model('other', 400000, provider='example')
        e._configure()
        assert e.threshold_percent == .65 and e.threshold_tokens == 260000
    finally:
        e.close()


def test_dict_replay_preserves_tags_after_cut_and_new():
    e = PiMagicContextEngine()
    rows = [dict(role='user', content=f'item {i}') for i in range(100)]
    assert len(e.select_context(rows)) == 103
    first = e.select_context(e.compress(rows))
    assert len(first) == 43
    assert e.select_context(rows) == first
    assert e.select_context(rows[-40:]) == first
    e.on_session_reset(mode='fold')
    after = e.select_context([dict(role='user', content='fresh')])
    assert len(after) == 4 and ' P4 ' in after[1]['content']
    assert after[-1]['content'].startswith(f'{MARK}101{MARK}')
    e.on_session_reset(mode='hard')
    assert ' P4 ' not in e.select_context([])[1]['content']
    assert 'item 0' in e.handle_tool_call('ctx_expand', {'tag':1})
    e.close()


def test_magic_context_guidance_conditionals_and_tool_schemas(tmp_path):
    full_engine = PiMagicContextEngine(tmp_path / 'full.db', dreamer={'enabled': True})
    no_mem_engine = PiMagicContextEngine(tmp_path / 'nomem.db', memory={'enabled': False})
    light_engine = PiMagicContextEngine(
        tmp_path / 'light.db',
        prompt_surface={'default': 'full', 'models': {'example/demo-chat': 'light', 'off-vendor/*': 'off'}},
    )
    try:
        full_sys = full_engine.select_context([
            {'role': 'system', 'content': 'SOUL persona'},
            {'role': 'user', 'content': 'hello'},
        ])[0]['content']
        assert full_sys.startswith('SOUL persona\n## Magic Context\n')
        assert "long-term partner on this project" in full_sys
        assert '### Your desk' in full_sys
        assert 'ctx_reduce(drop_tags=[N, ...], reason="...")' in full_sys
        assert 'drop="3-5"' not in full_sys
        assert 'ctx_expand(tag=N, verbose=true)' in full_sys
        assert 'ctx_expand(start=A, end=B)' in full_sys
        assert 'ctx_search(query="...", limit=5)' in full_sys
        assert '<session-history>' in full_sys
        assert '<project-memory>' in full_sys
        assert 'ctx_memory' in full_sys and 'ctx_note' in full_sys
        assert 'Never reproduce any of these markings in a reply.' in full_sys
        assert f'Do NOT start your replies with `{MARK}N{MARK}`' in full_sys

        # Existing marker in system prompt must not be duplicated.
        dedup_engine = PiMagicContextEngine(tmp_path / 'dedup.db')
        dedup_sys = dedup_engine.select_context([
            {'role': 'system', 'content': 'Custom header\n## Magic Context\nAlready injected.'},
            {'role': 'user', 'content': 'hi'},
        ])[0]['content']
        assert dedup_sys.count('## Magic Context') == 1
        dedup_engine.close()

        no_mem_sys = no_mem_engine.select_context([{'role': 'user', 'content': 'hello'}])[0]['content']
        assert '## Magic Context' in no_mem_sys
        assert 'ctx_reduce(drop_tags=' in no_mem_sys
        assert 'ctx_memory' not in no_mem_sys
        assert 'ctx_note' not in no_mem_sys
        assert '<project-memory>' not in no_mem_sys
        assert '<note-nudge>' not in no_mem_sys

        light_engine.update_model('demo-chat', 128000, provider='example')
        light_sys = light_engine.select_context([{'role': 'user', 'content': 'hello'}])[0]['content']
        assert '## Magic Context' in light_sys
        assert len(light_sys) < len(full_sys)
        assert 'Never reproduce any internal marking in a reply.' in light_sys

        light_engine.update_model('m1', 128000, provider='off-vendor')
        off_sys = light_engine.select_context([{'role': 'user', 'content': 'hello'}])[0]['content']
        assert '## Magic Context' not in off_sys

        full_engine.on_session_start('sid-schemas', scope_key='proj')
        schemas = {s['name']: s for s in full_engine.get_tool_schemas()}
        assert set(schemas) == {'ctx_expand', 'ctx_search', 'ctx_reduce', 'ctx_memory', 'ctx_note'}
        assert schemas['ctx_reduce']['parameters']['required'] == ['drop_tags', 'reason']
        assert 'drop_tags' in schemas['ctx_reduce']['parameters']['properties']
        assert 'drop' not in schemas['ctx_reduce']['parameters']['properties']
        assert 'verbose' in schemas['ctx_expand']['parameters']['properties']
    finally:
        full_engine.close()
        no_mem_engine.close()
        light_engine.close()


def test_reduce_nudge_grades_hot_prefix_invariance_and_transient_isolation(tmp_path):
    clock = [1000.0]
    e = PiMagicContextEngine(
        tmp_path / 'nudge.db',
        clock=lambda: clock[0],
        context_length=10_000_000,
        compaction={'protect_last_n': 4, 'max_tail_messages': 40, 'tail_tokens': 1600, 'stage_tokens': 1200},
    )

    def finish_tool_turn(history, idx, tool_name, chars):
        cid = f'call_{idx}'
        history.extend([
            {'role': 'assistant', 'tool_calls': [{'id': cid, 'type': 'function',
                                                  'function': {'name': tool_name, 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': cid, 'content': f'{tool_name}:' + ('x' * chars)},
        ])

    def consume_recent_window(history, step):
        # Recent results stay protected across user boundaries. Move the graded
        # result outside both the three-call and 4k-token protection windows.
        for n in range(3):
            finish_tool_turn(history, f'{step}_guard_{n}', 'ctx_memory', 4200)

    try:
        history = [
            {'role': 'system', 'content': 'SOUL'},
            {'role': 'user', 'content': 'run grep_search 1 ' + 'p' * 180000},
        ]
        anchor_out = e.select_context(history, tool_schemas=['t1'])
        prefix_hash = lambda out: hashlib.sha256(dump([out[:3], e.frozen_tools]).encode()).hexdigest()
        anchor_hash = prefix_hash(anchor_out)
        assert '<system-reminder>' not in anchor_out[-1]['content']

        # In-flight tool output (last message is role='tool', not yet consumed by assistant) -> no reminder.
        finish_tool_turn(history, 1, 'grep_search', 90000)
        clock[0] += 10
        inflight_out = e.select_context(history, tool_schemas=['t1'])
        assert '<system-reminder>' not in dump(inflight_out[1:])
        assert prefix_hash(inflight_out) == anchor_hash

        # 1) Gentle ("Housekeeping:") once assistant consumes tag 3 and next user turn arrives.
        consume_recent_window(history, 1)
        history.extend([
            {'role': 'assistant', 'content': 'processed 1'},
            {'role': 'user', 'content': 'run read_file 2'},
        ])
        clock[0] += 10
        out_gentle = e.select_context(history, tool_schemas=['t1'])
        assert e.last_pass == 'stable' and prefix_hash(out_gentle) == anchor_hash
        assert '<system-reminder>' in out_gentle[-1]['content']
        assert 'Housekeeping:' in out_gentle[-1]['content']
        assert f'oldest reclaimable: {MARK}3{MARK} grep_search.' in out_gentle[-1]['content']
        assert '<system-reminder>' not in dump(out_gentle[1:-1])

        # 2) Firm (channel-1 band 0.40-0.60 of the live tail) once a second output is consumed.
        finish_tool_turn(history, 2, 'read_file', 165000)  # retain >40% after adding protected rows
        consume_recent_window(history, 2)
        history.extend([
            {'role': 'assistant', 'content': 'processed 2'},
            {'role': 'user', 'content': 'run bash_output 3'},
        ])
        clock[0] += 10
        out_firm = e.select_context(history, tool_schemas=['t1'])
        assert e.last_pass == 'stable' and prefix_hash(out_firm) == anchor_hash
        assert 'Make a ctx_reduce(drop_tags=[...], reason="...") pass now' in out_firm[-1]['content']
        assert f'{MARK}3{MARK} grep_search · {MARK}13{MARK} read_file' in out_firm[-1]['content']

        # 3) Urgent (channel-1 band >= 0.60, below channel-2's severity escalation).
        finish_tool_turn(history, 3, 'bash_output', 150000)
        consume_recent_window(history, 3)
        history.extend([
            {'role': 'assistant', 'content': 'processed 3'},
            {'role': 'user', 'content': 'step 4'},
        ])
        clock[0] += 10
        out_urgent = e.select_context(history, tool_schemas=['t1'])
        assert e.last_pass == 'stable' and prefix_hash(out_urgent) == anchor_hash
        assert 'still unstamped. Call ctx_reduce(drop_tags=[...], reason="...") now' in out_urgent[-1]['content']
        assert f'{MARK}23{MARK} bash_output' in out_urgent[-1]['content']

        # Stamping tag 23 during hot cache immediately downgrades Urgent -> Firm without prefix drift!
        assert json.loads(e.handle_tool_call('ctx_reduce', {'drop_tags': [23], 'reason': 'used'})) == {'queued': [23]}
        history.extend([{'role': 'assistant', 'content': 'ack 4'}, {'role': 'user', 'content': 'step 5'}])
        clock[0] += 10
        out_downgraded = e.select_context(history, tool_schemas=['t1'])
        assert e.last_pass == 'stable' and prefix_hash(out_downgraded) == anchor_hash
        assert 'Make a ctx_reduce(drop_tags=[...], reason="...") pass now' in out_downgraded[-1]['content']
        assert f'{MARK}23{MARK}' not in out_downgraded[-1]['content']

        # Stamping tag 13 drops the band below the 0.20 floor; no reminder remains.
        assert json.loads(e.handle_tool_call('ctx_reduce', {'drop_tags': [13], 'reason': 'used'})) == {'queued': [13]}
        history.extend([{'role': 'assistant', 'content': 'ack 5'}, {'role': 'user', 'content': 'step 6'}])
        clock[0] += 10
        out_quiet = e.select_context(history, tool_schemas=['t1'])
        assert e.last_pass == 'stable' and prefix_hash(out_quiet) == anchor_hash
        assert '<system-reminder>' not in dump(out_quiet[1:])

        assert json.loads(e.handle_tool_call('ctx_reduce', {'drop_tags': [3], 'reason': 'used'})) == {'queued': [3]}
        history.extend([{'role': 'assistant', 'content': 'ack 6'}, {'role': 'user', 'content': 'step 7'}])
        clock[0] += 10
        out_cleared = e.select_context(history, tool_schemas=['t1'])
        assert e.last_pass == 'stable' and prefix_hash(out_cleared) == anchor_hash
        assert '<system-reminder>' not in dump(out_cleared[1:])

        # Verify transient reminder was never persisted into message archive / ctx_expand.
        expanded = e.handle_tool_call('ctx_expand', {'start': 1, 'end': 36})
        assert '<system-reminder>' not in expanded

        # After compress(), stubbed/archived tool outputs never re-trigger the reminder.
        clock[0] += 300
        kept = e.compress(history)
        out_post_compress = e.select_context(kept, tool_schemas=['t1'])
        assert '<system-reminder>' not in dump(out_post_compress[1:])
    finally:
        e.close()


def test_hot_self_healing_for_null_or_degraded_frozen_system_without_false_refresh(tmp_path):
    clock = [10_000.0]
    e = PiMagicContextEngine(tmp_path / 'self_heal.db', clock=lambda: clock[0], context_length=500_000)
    try:
        short_ephemeral = 'Ephemeral QQ bridge context only.'
        full_core_prompt = 'SOUL_CORE_IDENTITY\n' + ('Core rule line.\n' * 600) + '\n' + short_ephemeral

        # Seed a poisoned/degraded initial freeze (missing core SOUL prompt, only short ephemeral text).
        degraded_out = e.select_context([
            {'role': 'system', 'content': short_ephemeral},
            {'role': 'user', 'content': 'turn 1'},
        ], tool_schemas=['t1'])
        degraded_frozen = degraded_out[0]['content']
        assert 'SOUL_CORE_IDENTITY' not in degraded_frozen
        assert len(full_core_prompt) > len(degraded_frozen)

        # 1) Hot turn with frozen_system=NULL in session_meta must auto-refresh immediately.
        with e.store.db:
            e.store.db.execute('UPDATE session_meta SET frozen_system=NULL WHERE scope_key=?', (e.scope,))
        clock[0] += 15  # well within cache_ttl (300s)
        null_healed = e.select_context([
            {'role': 'system', 'content': short_ephemeral},
            {'role': 'user', 'content': 'turn 2'},
        ], tool_schemas=['t1'])
        assert e.last_pass == 'busting'
        assert null_healed[0]['content'] and short_ephemeral in null_healed[0]['content']
        assert e.store.meta(e.scope)['frozen_system'] == null_healed[0]['content']
        assert e.store.meta(e.scope)['last_served_at'] == clock[0]

        # 2) Hot turn where incoming full system prompt exceeds degraded short frozen_system must auto-refresh.
        clock[0] += 15  # still within cache_ttl
        healed_out = e.select_context([
            {'role': 'system', 'content': full_core_prompt},
            {'role': 'user', 'content': 'turn 3'},
        ], tool_schemas=['t1'])
        assert e.last_pass == 'busting'
        healthy_frozen = healed_out[0]['content']
        assert healthy_frozen.startswith('SOUL_CORE_IDENTITY\n')
        assert '## Magic Context' in healthy_frozen
        assert len(healthy_frozen) > len(full_core_prompt)
        assert e.store.meta(e.scope)['frozen_system'] == healthy_frozen
        assert e.store.meta(e.scope)['last_served_at'] == clock[0]

        # 3) Normal hot turns (same prompt or slightly shorter ephemeral prompt) must NOT falsely refresh,
        # while still preserving frozen_system byte-for-byte and sliding last_served_at forward.
        clock[0] += 20
        stable_same = e.select_context([
            {'role': 'system', 'content': full_core_prompt},
            {'role': 'user', 'content': 'turn 4'},
        ], tool_schemas=['t1'])
        assert e.last_pass == 'stable'
        assert stable_same[0]['content'] == healthy_frozen
        assert e.store.meta(e.scope)['frozen_system'] == healthy_frozen
        assert e.store.meta(e.scope)['last_served_at'] == clock[0]

        clock[0] += 20
        shorter_inbound = 'SOUL_CORE_IDENTITY\n' + ('Core rule line.\n' * 600)
        stable_shorter = e.select_context([
            {'role': 'system', 'content': shorter_inbound},
            {'role': 'user', 'content': 'turn 5'},
        ], tool_schemas=['t1'])
        assert e.last_pass == 'stable'
        assert stable_shorter[0]['content'] == healthy_frozen
        assert e.store.meta(e.scope)['frozen_system'] == healthy_frozen
        assert e.store.meta(e.scope)['last_served_at'] == clock[0]
    finally:
        e.close()
