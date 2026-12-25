"""Regression suite for Wave-1 PiMC Gap Audit fixes (GAP-01..26 & HOST-01..08)."""
import asyncio
import hashlib
import json
import logging
import sqlite3
from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import pytest

import pimc
from pimc import PiMagicContextEngine, config, strip_imitated_tags
from pimc.commands import dispatch
from pimc.store import MARK, dump, tokens
from gateway.api_actor import direct_api_actor_scope


def _put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def test_gap01_06_shared_magic_context_jsonc_and_model_ttl(tmp_path, monkeypatch):
    home = tmp_path / 'user'
    hermes_home = tmp_path / 'hermes'
    for name in tuple(__import__('os').environ):
        if name.startswith('PIMC_') or name == 'HERMES_HOME':
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'isolated_localappdata'))
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('USERPROFILE', str(home))
    monkeypatch.setenv('PI_CODING_AGENT_DIR', str(home / '.pi' / 'agent'))

    _put(home / '.config' / 'cortexkit' / 'magic-context.jsonc', '''
    {
        // Upstream pi-magic-context 0.49.125 shared configuration fields
        "cache_ttl": {"default": "5m", "openai/*": "30m", "anthropic/claude-*": "never"},
        "embedding": {
            "provider": "synapse",
            "endpoint": "https://synapse.invalid/v1/",
            "model": "synapse-embed-v1",
            "dimensions": 256
        },
        "dreamer": {"disable": true},
        "historian": {"pi": {"disable": true, "model": "fast-hist"}}
    }
    ''')
    cfg = config.load_config(home=home, hermes_home=hermes_home)
    assert cfg['cache_ttl'] == {'default': 300, 'openai/*': 1800, 'anthropic/claude-*': 315360000}
    assert cfg['embedding']['provider'] == 'openai-compatible'
    assert cfg['embedding']['base_url'] == 'https://synapse.invalid/v1'
    assert cfg['embedding']['dimensions'] == 256
    assert cfg['dreamer']['enabled'] is False
    assert cfg['historian']['enabled'] is False

    # provider: "off" disables embeddings cleanly without ConfigError
    _put(home / '.config' / 'cortexkit' / 'magic-context.jsonc', '{"cache_ttl": "5m", "embedding": {"provider": "off"}}')
    cfg_off = config.load_config(home=home, hermes_home=hermes_home)
    assert cfg_off['cache_ttl'] == 300
    assert cfg_off['embedding']['enabled'] is False

    engine = PiMagicContextEngine(tmp_path / 'ttl.db', config={'cache_ttl': cfg['cache_ttl']})
    try:
        assert engine.cache_ttl == 300
        engine.update_model('gpt-5.4', 128000, provider='openai')
        assert engine.cache_ttl == 1800
        engine.update_model('claude-4-sonnet', 200000, provider='anthropic')
        assert engine.cache_ttl == 315360000
    finally:
        engine.close()

    # Implicit default cache_ttl automatically upgrades to 30m (1800s) on gpt-5.6* / gpt-6*
    (home / '.config' / 'cortexkit' / 'magic-context.jsonc').unlink()
    auto_ttl_engine = PiMagicContextEngine(tmp_path / 'auto_ttl.db')
    try:
        auto_ttl_engine.update_model('gpt-5.6-pro', 256000, provider='openai')
        assert auto_ttl_engine.cache_ttl == 1800
        auto_ttl_engine.update_model('claude-sonnet', 200000, provider='anthropic')
        assert auto_ttl_engine.cache_ttl == 300
    finally:
        auto_ttl_engine.close()

    # Windows %LOCALAPPDATA%\hermes fallback when HERMES_HOME is unset
    win_hermes = tmp_path / 'isolated_localappdata' / 'hermes'
    _put(win_hermes / 'config.yaml', 'pimc:\n  cache_ttl: 12m\n')
    assert config.load_config()['cache_ttl'] == 720


def test_gap03_04_05_prompt_surface_light_schemas_overrides_and_options(tmp_path):
    custom_md = tmp_path / 'custom_guidance.md'
    custom_md.write_text('Custom project guidance body.', encoding='utf-8')

    full_eng = PiMagicContextEngine(tmp_path / 'full.db')
    light_eng = PiMagicContextEngine(
        tmp_path / 'light.db',
        config={
            'prompt_surface': {
                'default': 'light',
                'tool_descriptions': {'ctx_search': 'Custom search override description.'},
            },
            'temporal_awareness': False,
            'language': 'zh',
            'caveman_text_compression': True,
        },
    )
    off_eng = PiMagicContextEngine(tmp_path / 'off.db', prompt_surface='off')
    override_eng = PiMagicContextEngine(
        tmp_path / 'override.db',
        config={
            'prompt_surface': {'default': 'full', 'guidance_override_path': str(custom_md)},
            'system_prompt_injection': {'skip_signatures': ['<!-- NO_MAGIC_CTX -->']},
        },
    )
    try:
        full_eng.on_session_start('s1', scope_key='p1')
        light_eng.on_session_start('s2', scope_key='p1')
        off_eng.on_session_start('s3', scope_key='p1')

        full_schemas = {s['name']: s for s in full_eng.get_tool_schemas()}
        light_schemas = {s['name']: s for s in light_eng.get_tool_schemas()}
        off_schemas = {s['name']: s for s in off_eng.get_tool_schemas()}

        assert len(light_schemas['ctx_expand']['description']) < len(full_schemas['ctx_expand']['description'])
        assert light_schemas['ctx_search']['description'] == 'Custom search override description.'
        assert 'ctx_reduce' not in off_schemas
        assert {'ctx_expand', 'ctx_search', 'ctx_memory', 'ctx_note'}.issubset(off_schemas)

        out_light = light_eng.select_context([
            {'role': 'user', 'content': 'first', '_created_at': 100},
            {'role': 'user', 'content': 'second', '_created_at': 5000},
        ])
        sys_light = out_light[0]['content']
        assert '`zh`' in sys_light
        assert 'exact identifiers, paths, versions, or numbers' in sys_light
        assert '[+' not in dump(out_light[3:])  # temporal_awareness=False suppresses gap markers

        # guidance_override_path + skip_signatures
        out_override = override_eng.select_context([{'role': 'user', 'content': 'hi'}])
        assert 'Custom project guidance body.' in out_override[0]['content']

        skipped_eng = PiMagicContextEngine(
            tmp_path / 'skip.db',
            config={'system_prompt_injection': {'skip_signatures': ['<!-- NO_MAGIC_CTX -->']}},
        )
        out_skipped = skipped_eng.select_context([
            {'role': 'system', 'content': 'Base <!-- NO_MAGIC_CTX -->'},
            {'role': 'user', 'content': 'hi'},
        ])
        assert '## Magic Context' not in out_skipped[0]['content']
        skipped_eng.close()
    finally:
        full_eng.close()
        light_eng.close()
        off_eng.close()
        override_eng.close()


def test_gap07_ctx_expand_15k_budget_cursor_single_tag_unreduced_and_live_guard(tmp_path):
    e = PiMagicContextEngine(
        tmp_path / 'expand.db',
        compaction={'protect_last_n': 2, 'max_tail_messages': 6, 'tail_tokens': 200, 'stage_tokens': 500},
    )
    try:
        big_tool_output = 'TOOL_PAYLOAD_' + ('A' * 30000)
        msgs = [
            {'role': 'user', 'content': 'start'},
            {'role': 'assistant', 'tool_calls': [{'id': 'c1', 'function': {'name': 'cat', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 'c1', 'content': big_tool_output},
            {'role': 'assistant', 'content': 'read it'},
        ]
        for i in range(30):
            msgs.append({'role': 'user', 'content': f'archived turn {i} ' + ('B' * 3600)})
            msgs.append({'role': 'assistant', 'content': f'archived reply {i} ' + ('C' * 3600)})

        e.select_context(msgs)
        assert json.loads(e.handle_tool_call('ctx_reduce', {'drop_tags': [3], 'reason': 'done'})) == {'queued': [3]}

        # Live range before compress -> intercepted by live_guard
        live_tail_tag = len(msgs)
        live_resp = json.loads(e.handle_tool_call('ctx_expand', {'start': live_tail_tag - 1, 'end': live_tail_tag}))
        assert live_resp[0].get('already_visible') is True

        e.request_flush()
        kept = e.compress(msgs)
        e.select_context(kept)

        # 1) Single-tag call without verbose=True automatically restores full raw output
        single_default, = json.loads(e.handle_tool_call('ctx_expand', {'tag': 3}))
        assert single_default['content'] == big_tool_output
        assert single_default['reduced'] is True

        # Explicit verbose=False still returns the short stub
        single_stub, = json.loads(e.handle_tool_call('ctx_expand', {'tag': 3, 'verbose': False}))
        assert single_stub['content'].startswith('[reduced ')

        # 2) Large range expansion enforces 15k token budget and emits continuation cursor
        page1 = json.loads(e.handle_tool_call('ctx_expand', {'start': 1, 'end': 50, 'verbose': True}))
        assert page1[-1].get('truncated') is True
        next_start = page1[-1]['next_start']
        assert 4 <= next_start <= 50
        # In range mode verbose=True, 30KB tool output at tag 3 is previewed rather than dumped raw
        tag3_in_range = next(item for item in page1 if item.get('tag') == 3)
        assert 'preview — call ctx_expand(tag=3)' in tag3_in_range['content']
        assert len(tag3_in_range['content']) < 10000
        assert tokens(page1[:-1]) <= 15000

        # Resume from cursor
        page2 = json.loads(e.handle_tool_call('ctx_expand', {'start': next_start, 'end': next_start + 2}))
        assert page2[0]['tag'] == next_start
    finally:
        e.close()


def test_gap08_12_15_ctx_reduce_range_unwrap_and_mid_loop_protection(tmp_path):
    e = PiMagicContextEngine(tmp_path / 'reduce.db')
    try:
        rows = [{'role': 'user', 'content': 'run 5 tools'}]
        for idx in range(1, 6):
            cid = f'c{idx}'
            rows.extend([
                {'role': 'assistant', 'tool_calls': [{'id': cid, 'function': {'name': 'grep', 'arguments': '{}'}}]},
                {'role': 'tool', 'tool_call_id': cid, 'content': f'out-{idx}-' + ('Z' * 9000)},
            ])
        # Tail is role='tool' (active tool loop): tags are 1(user), 2(asst), 3(tool1), 4, 5(tool2), 6, 7(tool3), 8, 9(tool4), 10, 11(tool5)
        e.select_context(rows)

        # Compact string range + imitated §N§ + nested wrapper + omitted reason
        res = json.loads(e.handle_tool_call('ctx_reduce', {
            'arguments': {'drop': f'3-5, {MARK}7{MARK}, 9'},
        }))
        assert res == {'queued': [3, 5, 7, 9]}

        # Invalid/non-tool-only request returns clear skipped diagnostic
        bad = json.loads(e.handle_tool_call('ctx_reduce', {'drop_tags': ['§1§', 999], 'reason': 'bad'}))
        assert bad['queued'] == [] and bad['skipped'] == {'1': 'non_tool:user', '999': 'unknown'}

        # Mid-loop compress (without flush_requested): newest tools in active loop stay protected!
        kept_mid = e.compress(rows)
        # Tag 3 (oldest tool, outside newest-3 + token protection window) is stubbed, while tag 9 (recent) stays intact & queued
        assert kept_mid[2]['content'].startswith('[reduced ')
        assert kept_mid[8]['content'].startswith('out-4-')
        remaining_ops = e.store.db.execute(
            'SELECT target_tags_json FROM pending_ops WHERE executed_at IS NULL'
        ).fetchall()
        assert remaining_ops

        # Once explicit flush runs after turn finishes, deferred pending_ops execute
        rows.append({'role': 'assistant', 'content': 'all done'})
        e.request_flush()
        kept_after = e.compress(rows)
        assert kept_after[8]['content'].startswith('[reduced ')
        assert e.store.db.execute('SELECT count(*) FROM pending_ops WHERE executed_at IS NULL').fetchone()[0] == 0
    finally:
        e.close()


@direct_api_actor_scope({'x-hermes-session-key': 'qq:group:100000007'})
def test_gap09_notes_session_and_reset_isolation_with_shared_project_memory_and_cooldown(tmp_path):
    clock = [10_000.0]
    template = PiMagicContextEngine(tmp_path / 'qq_bridge.db', clock=lambda: clock[0])
    sess1 = deepcopy(template)
    sess2 = deepcopy(template)
    try:
        # Simulate API bridge passing stable X-Hermes-Session-Key / conversation_id
        conv_id = 'qq:group:100000007'
        sess1.on_session_start('uuid-day1', conversation_id=conv_id, platform='api_server')
        sess2.on_session_start('uuid-other', conversation_id=conv_id, platform='api_server')

        # 1) Project memory is shared via stable project key
        mem_id = json.loads(sess1.handle_tool_call('ctx_memory', {
            'action': 'write', 'content': 'Group 100000007 rule: speak Chinese', 'importance': 0.9,
        }))['id']
        assert any(m['id'] == mem_id for m in json.loads(sess2.handle_tool_call('ctx_memory', {'action': 'list'})))

        # 2) Notes are strictly isolated per session (no cross-session bleed)
        n1 = json.loads(sess1.handle_tool_call('ctx_note', {'action': 'write', 'content': 'sess1 secret todo 1'}))['id']
        n2 = json.loads(sess1.handle_tool_call('ctx_note', {'action': 'write', 'content': 'sess1 secret todo 2'}))['id']
        assert json.loads(sess2.handle_tool_call('ctx_note', {'action': 'read'})) == []
        s2_ctx = sess2.select_context([{'role': 'user', 'content': 'hi from sess2'}])
        assert '<note-nudge>' not in dump(s2_ctx)
        assert 'Group 100000007 rule: speak Chinese' in s2_ctx[1]['content']

        # Batch read by note_ids
        batch = json.loads(sess1.handle_tool_call('ctx_note', {'action': 'read', 'note_ids': [n1, n2]}))
        assert {b['id'] for b in batch} == {n1, n2}

        # 3) 15-minute (900s) <note-nudge> cooldown on sess1
        # An actual work boundary, not the mere existence of notes, arms the first nudge.
        with sess1.store.db:
            sess1.store.db.execute('UPDATE session_meta SET note_trigger_pending=1 WHERE scope_key=?', (sess1.scope,))
        msgs = [{'role': 'user', 'content': 'turn 1'}]
        out1 = sess1.select_context(msgs)
        assert '<note-nudge>' in out1[-1]['content']

        clock[0] += 120  # +2m (< 15m): new user turn must NOT re-inject <note-nudge>
        msgs.extend([{'role': 'assistant', 'content': 'ok 1'}, {'role': 'user', 'content': 'turn 2'}])
        out2 = sess1.select_context(msgs)
        assert '<note-nudge>' not in dump(out2)

        clock[0] += 800  # cooldown expires, but consecutive ordinary chat is not a work boundary
        msgs.extend([{'role': 'assistant', 'content': 'ok 2'}, {'role': 'user', 'content': 'turn 3'}])
        out3 = sess1.select_context(msgs)
        assert '<note-nudge>' not in dump(out3)

        # Batch dismiss one note, keep the other before /new
        assert json.loads(sess1.handle_tool_call('ctx_note', {'action': 'dismiss', 'note_ids': [n1]})) == {'changed': 1}
        assert len(json.loads(sess1.handle_tool_call('ctx_note', {'action': 'read'}))) == 1

        # 4) In-place /new (fold & hard): project memory stays, but notes and live desk tags are isolated!
        clock[0] += 1000
        sess1.on_session_reset('uuid-day1', mode='fold')
        assert json.loads(sess1.handle_tool_call('ctx_note', {'action': 'read'})) == []
        post_fold = sess1.select_context([{'role': 'user', 'content': 'fresh after /new'}])
        assert 'Group 100000007 rule: speak Chinese' in post_fold[1]['content']
        assert '<note-nudge>' not in dump(post_fold)
        # Channel-scoped numbering stays monotonic across /new so archived hits remain unambiguous.
        assert post_fold[-1]['content'].startswith(f'{MARK}7{MARK} ')
        assert len(post_fold) == 4  # system + history user/asst + 1 fresh user row
    finally:
        template.close()


def test_gap10_11_ctx_search_dedup_notes_filters_and_ctx_memory_update_get_archive(tmp_path):
    e = PiMagicContextEngine(
        tmp_path / 'search.db',
        memory={'budget_tokens': 35},
        compaction={'protect_last_n': 2, 'max_tail_messages': 4, 'tail_tokens': 50, 'stage_tokens': 50},
    )
    try:
        e.on_session_start('sid-s', scope_key='proj-s')
        # High-importance memory fits in frozen_memory; low-importance overflow memory does not
        m_pinned = json.loads(e.handle_tool_call('ctx_memory', {
            'action': 'write', 'content': 'nebula pinned fact', 'importance': 0.95,
        }))['id']
        # Whitespace-normalized duplicate detection
        dup = json.loads(e.handle_tool_call('ctx_memory', {
            'action': 'write', 'content': '  nebula   pinned\nfact ', 'importance': 0.8,
        }))
        assert dup == {'id': m_pinned, 'duplicate': True}

        m_unfrozen = json.loads(e.handle_tool_call('ctx_memory', {
            'action': 'write', 'content': 'nebula overflow archived fact ' + ('w' * 80), 'importance': 0.1,
        }))['id']
        note_id = json.loads(e.handle_tool_call('ctx_note', {
            'action': 'write', 'content': 'nebula pending migration checklist',
        }))['id']

        rows = [
            {'role': 'user', 'content': 'nebula archived question 1'},
            {'role': 'assistant', 'content': 'nebula archived answer 1'},
            {'role': 'user', 'content': 'nebula live question 2'},
            {'role': 'assistant', 'content': 'nebula live answer 2'},
            {'role': 'user', 'content': 'nebula live question 3'},
        ]
        e._usage.keep = 2
        e.request_flush()
        kept = e.compress(rows)
        ctx = e.select_context(kept)
        assert f'#{m_pinned}:' in ctx[1]['content']
        assert f'#{m_unfrozen}:' not in ctx[1]['content']

        # Default search excludes frozen m_pinned and live tags >=4, returning archived message/chapter + unfrozen memory + note
        hits = json.loads(e.handle_tool_call('ctx_search', {'query': 'nebula', 'limit': '20'}))
        mem_hit_ids = {h['id'] for h in hits if h['source'] == 'memory'}
        msg_hit_tags = {h['tag'] for h in hits if h['source'] == 'message'}
        assert m_unfrozen in mem_hit_ids and m_pinned not in mem_hit_ids
        assert all(t <= 2 for t in msg_hit_tags)
        assert any(h['source'] == 'note' and h['id'] == note_id for h in hits)

        # Explicit sources=['note']
        note_only = json.loads(e.handle_tool_call('ctx_search', {'query': 'nebula', 'sources': ['note']}))
        assert [h['source'] for h in note_only] == ['note']

        # ctx_memory update / get / archive
        assert json.loads(e.handle_tool_call('ctx_memory', {
            'action': 'update', 'id': m_unfrozen, 'content': 'nebula updated fact', 'importance': 0.7,
        })) == {'id': m_unfrozen, 'updated': 1}
        got = json.loads(e.handle_tool_call('ctx_memory', {'action': 'get', 'id': m_unfrozen}))
        assert got['content'] == 'nebula updated fact' and got['importance'] == 0.7
        assert json.loads(e.handle_tool_call('ctx_memory', {'action': 'archive', 'id': m_unfrozen})) == {'archived': 1}
    finally:
        e.close()


def test_gap13_14_15_channel1_damping_sticky_grace_and_mid_tool_loop_nudge(tmp_path):
    clock = [1000.0]
    e = PiMagicContextEngine(tmp_path / 'ch1.db', clock=lambda: clock[0], context_length=2_000_000)
    try:
        # 1) Mid-tool-loop (tail role == 'tool'): build 5 tool steps; newest 3 stay protected,
        # older 2 cross firm threshold (>=40% of live tail & >=25k reclaimable) -> reminder fires mid-loop!
        loop_msgs = [{'role': 'user', 'content': 'deep repo audit ' + ('u' * 30000)}]
        for idx in range(1, 6):
            cid = f'tc_{idx}'
            chars = 90000 if idx <= 2 else 6000
            loop_msgs.extend([
                {'role': 'assistant', 'tool_calls': [{'id': cid, 'function': {'name': 'read_file', 'arguments': '{}'}}]},
                {'role': 'tool', 'tool_call_id': cid, 'content': f'file_{idx}:' + ('X' * chars)},
            ])
        mid_out = e.select_context(loop_msgs)
        assert mid_out[-1]['role'] == 'tool'
        reminder_block = mid_out[-1]['content'].split('</system-reminder>')[0]
        assert '<system-reminder>' in reminder_block
        assert f'{MARK}3{MARK} read_file · {MARK}5{MARK} read_file' in reminder_block
        # Protected recent tools (tags 7, 9, 11) must NOT appear in oldest reclaimable
        for ptag in (7, 9, 11):
            assert f'{MARK}{ptag}{MARK}' not in reminder_block

        # In-turn ctx_reduce call immediately silences mid-loop reminders for the rest of the turn
        loop_msgs.extend([
            {'role': 'assistant', 'tool_calls': [{'id': 'tc_red', 'function': {'name': 'ctx_reduce', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 'tc_red', 'name': 'ctx_reduce', 'content': '{"queued":[3]}'},
        ])
        e.handle_tool_call('ctx_reduce', {'drop_tags': [3], 'reason': 'used'})
        after_in_turn_reduce = e.select_context(loop_msgs)
        assert '<system-reminder>' not in dump(after_in_turn_reduce[1:])

        # 2) User-turn damping + 5-turn Sticky "Still unstamped:"
        # tag 5 (~30k reclaimable out of ~105k tail -> gentle band) remains unstamped
        loop_msgs.append({'role': 'assistant', 'content': 'finished audit'})
        # First 4 user turns stay quiet (postReduceGrace / same-band damping)
        for turn_i in range(1, 5):
            clock[0] += 15
            loop_msgs.append({'role': 'user', 'content': f'follow-up {turn_i}'})
            turn_out = e.select_context(loop_msgs)
            assert '<system-reminder>' not in dump(turn_out[1:]), f'unexpected nag on turn {turn_i}'
            loop_msgs.append({'role': 'assistant', 'content': f'reply {turn_i}'})

        # 5th user turn triggers compact Sticky "Still unstamped:" reminder
        clock[0] += 15
        loop_msgs.append({'role': 'user', 'content': 'follow-up 5'})
        sticky_out = e.select_context(loop_msgs)
        assert '<system-reminder>\nStill unstamped:' in sticky_out[-1]['content']
        assert f'{MARK}5{MARK} read_file' in sticky_out[-1]['content']
    finally:
        e.close()


def test_gap16_host06_strip_imitated_tags_in_engine_and_host_seams(tmp_path):
    assert strip_imitated_tags(f'{MARK}42{MARK} Hello world') == 'Hello world'
    assert strip_imitated_tags(f'{MARK}43{MARK} {MARK}42{MARK}   Nested echo') == 'Nested echo'
    assert strip_imitated_tags(f'Normal reply mentioning {MARK}12{MARK} mid-line') == f'Normal reply mentioning {MARK}12{MARK} mid-line'

    e = PiMagicContextEngine(tmp_path / 'strip.db')
    try:
        out = e.select_context([
            {'role': 'user', 'content': 'hi'},
            {'role': 'assistant', 'content': f'{MARK}99{MARK} Imitated reply'},
            {'role': 'user', 'content': 'next'},
        ])
        # Tag 2 must have exactly one §2§ prefix, never §2§ §99§
        assert out[4]['content'] == f'{MARK}2{MARK} Imitated reply'

        # Verify host _assistant_content_for_storage seam in hermes-agent-sync
        from agent.chat_completion_helpers import _assistant_content_for_storage
        fake_agent = NS(
            context_compressor=e,
            _strip_think_blocks=lambda s: s,
        )
        cleaned = _assistant_content_for_storage(fake_agent, NS(content=f'{MARK}301{MARK} 群聊回复正文'))
        assert cleaned == '群聊回复正文'
    finally:
        e.close()


def test_gap17_18_19_20_21_22_decay_escape_cold_stability_reasoning_and_commands(tmp_path):
    clock = [1_700_000_000.0]
    e = PiMagicContextEngine(
        tmp_path / 'features.db',
        clock=lambda: clock[0],
        context_length=100_000,
        config={
            'keep_reasoning_tokens': 100,
            'output_reserve': 20_000,
            'compaction': {'protect_last_n': 2, 'max_tail_messages': 6, 'tail_tokens': 100, 'stage_tokens': 100},
        },
    )
    try:
        # GAP-17: Seed 25 materialized chapters with contrasting importance & raw XML chars
        e._open()
        with e.store.lock, e.store.db:
            for idx in range(1, 26):
                imp = 0.98 if idx == 5 else (0.02 if idx == 4 else 0.5)
                e.store.db.execute(
                    '''INSERT INTO compartments(scope_key,start_tag,end_tag,start_db_id,end_db_id,
                       title,p1,p2,p3,p4,importance,facts,is_fallback,status,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'materialized',?)''',
                    (e.scope, idx * 2 - 1, idx * 2, idx * 2 - 1, idx * 2,
                     f'Title<{idx}>&Co', f'Detailed<P1>&{idx}', f'Recap<P2>&{idx}',
                     f'Gist<P3>&{idx}', f'Idx<P4>&{idx}', imp, '[]', 0, clock[0]),
                )
            e.store.db.execute(
                'UPDATE session_meta SET materialized_up_to_tag=50, view_floor_tag=51 WHERE scope_key=?',
                (e.scope,),
            )

        rendered = e.historian.render(e.scope)
        # Raw <P1> & must be XML-escaped
        assert '&lt;' in rendered and '&amp;' in rendered
        assert '<P1>' not in rendered
        # Under the upstream 0.1 pressure floor, chapter 4 retains P2 and chapter 5 P1.
        assert 'archived chapter(s)' not in rendered
        assert f'{MARK}7{MARK}-{MARK}8{MARK}' in rendered and 'Recap&lt;P2&gt;&amp;4' in rendered
        assert f'{MARK}9{MARK}-{MARK}10{MARK}' in rendered and 'Detailed&lt;P1&gt;&amp;5' in rendered
        tight = e.historian.render(e.scope, budget=600)
        assert 'archived chapter(s)' in tight and 'omitted' in tight

        # GAP-18 & GAP-19 & GAP-20: cold TTL across midnight keeps frozen_system byte-identical when unchanged,
        # user 6-min gap formats as [+6m] and 2h15m gap formats as [+2h 15m], old reasoning_content is trimmed
        live = [
            {'role': 'user', 'content': 'u1', '_created_at': 1000},
            {'role': 'assistant', 'content': 'a1', 'reasoning_content': 'R' * 1200,
             'tool_calls': [{'id': 'c1', 'function': {'name': 'ping', 'arguments': '{}'}}], '_created_at': 1010},
            {'role': 'tool', 'tool_call_id': 'c1', 'content': 'pong', '_created_at': 1015},
            {'role': 'assistant', 'content': 'a2', 'reasoning_content': 'S' * 150, '_created_at': 1020},
            {'role': 'user', 'content': 'u2', '_created_at': 1380},        # +6m (>=300s user threshold)
            {'role': 'user', 'content': 'u3', '_created_at': 1380 + 8100}, # +2h 15m
        ]
        first = e.select_context(live, tool_schemas=['t'])
        first_prefix = hashlib.sha256(dump([first[:3], e.frozen_tools]).encode()).hexdigest()
        # Old tool-call assistant reasoning trimmed to ' ' pad; newest reasoning preserved
        assert first[4]['reasoning_content'] == ' '
        assert first[6]['reasoning_content'] == 'S' * 150
        assert '[+6m] u2' in first[7]['content']
        assert '[+2h 15m] u3' in first[8]['content']

        # Advance 26 hours across midnight with zero changes -> frozen_system stays byte-identical!
        clock[0] += 93600
        second = e.select_context(live, tool_schemas=['t'])
        assert hashlib.sha256(dump([second[:3], e.frozen_tools]).encode()).hexdigest() == first_prefix

        # GAP-21: output_reserve=20,000 reduces 100k window to 80k -> 65% threshold triggers at 52,000 tokens
        assert not e.should_compress(51_900)
        assert e.should_compress(52_100)

        # GAP-22: /ctx-wrapup defaults to 20 messages
        assert 'queued' in dispatch(e, 'ctx-wrapup', '')
        assert e._usage.keep == 20
    finally:
        e.close()


def test_gap23_24_25_26_auto_dreamer_and_historian_fallback_async_upgrade(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('PIMC_WAVE1_KEY', 'wave1-secret')
    _put(tmp_path / 'config.yaml', '''pimc:
  compaction:
    protect_last_n: 2
    max_tail_messages: 4
    tail_tokens: 30
    stage_tokens: 60
  historian:
    model: hist-llm
    base_url: https://llm.invalid/v1
    api_key_env: PIMC_WAVE1_KEY
    timeout_s: 3
  dreamer:
    auto_min_chapters: 3
    auto_cooldown_s: 10
    pi:
      model: dream-llm
    base_url: https://llm.invalid/v1
    api_key_env: PIMC_WAVE1_KEY
    timeout_s: 3
''')
    hist_calls = []
    dream_batches = []

    def fake_post(url, **kw):
        data = kw['json']
        model = data['model']
        user_payload = json.loads(data['messages'][1]['content'])
        if model == 'hist-llm':
            hist_calls.append(user_payload)
            n = len(hist_calls)
            body = dump(dict(
                title=f'Upgraded-{n}',
                p1=f'LLM upgraded chapter #{n}',
                p2=f'Recap #{n}',
                p3=f'Gist #{n}',
                p4=f'Idx #{n}',
                importance=0.85,
                facts=[f'auto-fact-{n}'],
            ))
        else:
            chaps = user_payload['chapters']
            dream_batches.append([c['id'] for c in chaps])
            cid = chaps[-1]['id']
            body = dump({'operations': [dict(
                action='add',
                content=f'dreamed-fact-batch-{len(dream_batches)}',
                category='architecture',
                importance=0.9,
                chapter_ids=[cid],
            )]})
        return httpx.Response(200, request=httpx.Request('POST', url), json={'choices': [{'message': {'content': body}}]})

    monkeypatch.setattr(httpx, 'post', fake_post)
    clock = [5000.0]
    engine = PiMagicContextEngine(tmp_path / 'conv.db', clock=lambda: clock[0], context_length=500_000)
    try:
        engine.on_session_start('sid-auto', hermes_home=str(tmp_path), scope_key='proj-auto')
        # Build enough turns for >=3 chapters and call compress() directly BEFORE historian.stage()
        # so fill() creates synchronous extractive fallback chapters (is_fallback=1)!
        rows = []
        for i in range(10):
            rows.append({'role': 'user', 'content': f'user ask {i} ' + ('Q' * 120)})
            rows.append({'role': 'assistant', 'content': f'assistant ans {i} ' + ('A' * 120)})

        kept = engine.compress(rows)
        hot_ctx = engine.select_context(kept)
        hot_prefix = hashlib.sha256(dump([hot_ctx[:3], engine.frozen_tools]).encode()).hexdigest()

        # Upgrade callbacks submit work to an independent consolidation queue.
        engine.historian.pool.submit(lambda: None).result(timeout=10)
        engine.dreamer.pool.submit(lambda: None).result(timeout=10)

        # 1) Fallback chapters were asynchronously upgraded to LLM summaries (is_fallback == 0)
        fb_remaining = engine.store.db.execute(
            "SELECT count(*) FROM compartments WHERE status='materialized' AND coalesce(is_fallback,0)=1"
        ).fetchone()[0]
        assert fb_remaining == 0
        assert any('LLM upgraded chapter' in r[0] for r in engine.store.db.execute('SELECT p1 FROM compartments'))
        # GAP-25: Later chapter upgrades received prior_chapters context!
        assert any('prior_chapters' in payload for payload in hist_calls)

        # 2) Hot cache prefix remained 100% invariant despite background upgrade + Dreamer writes!
        clock[0] += 10
        still_hot = engine.select_context(kept)
        assert hashlib.sha256(dump([still_hot[:3], engine.frozen_tools]).encode()).hexdigest() == hot_prefix

        # 3) Dreamer ran AUTOMATICALLY without /ctx-dream and advanced last_dreamed_tag!
        assert len(dream_batches) >= 1
        meta = engine.store.meta(engine.scope)
        assert meta['last_dreamed_tag'] > 0 and meta['last_dreamed_at'] is not None

        # 4) Next cold refresh publishes both the upgraded LLM chapter summaries AND auto-dreamed project memory!
        clock[0] += 400
        cold_ctx = engine.select_context(kept)
        assert 'LLM upgraded chapter' in cold_ctx[1]['content']
        assert 'dreamed-fact-batch-1' in cold_ctx[1]['content']
    finally:
        engine.close()


def test_host01_02_03_04_05_host_integration_and_concurrency(tmp_path, monkeypatch, caplog):
    # HOST-01 & HOST-02: Profile B has memory.enabled=false in config.yaml and its own .env key overriding os.environ
    profile_b = tmp_path / 'profiles' / 'artist'
    _put(profile_b / 'config.yaml', '''context:
  engine: pimc
pimc:
  memory:
    enabled: false
  historian:
    model: artist-hist
    base_url: https://artist.invalid/v1
    api_key_env: SHARED_API_KEY
''')
    # Arm monkeypatch undo even if host imports mutate os.environ from .env later in the test
    monkeypatch.setenv('PIMC_CACHE_TTL', '300')
    monkeypatch.delenv('PIMC_CACHE_TTL')
    _put(profile_b / '.env', 'SHARED_API_KEY=artist-profile-secret\nPIMC_CACHE_TTL=7m\n')
    monkeypatch.setenv('SHARED_API_KEY', 'default-profile-leaked-secret')
    monkeypatch.setenv('HERMES_HOME', str(profile_b))

    # Verify HOST-02: profile .env wins over os.environ for both PIMC_* and runtime API bearer token!
    cfg_b = config.load_config(hermes_home=profile_b)
    assert cfg_b['cache_ttl'] == 420
    seen_auth = []

    def fake_post(url, **kw):
        seen_auth.append(kw['headers'].get('Authorization'))
        return httpx.Response(200, request=httpx.Request('POST', url), json={'choices': [{'message': {'content': '{}'}}]})

    monkeypatch.setattr(httpx, 'post', fake_post)
    config.chat_json(cfg_b['historian'], 'sys', {'x': 1})
    assert seen_auth == ['Bearer artist-profile-secret']

    # Verify HOST-01: agent_init._inject_context_engine_tools runs on_session_start BEFORE get_tool_schemas!
    from agent.agent_init import _inject_context_engine_tools
    from plugins.context_engine import _EngineCollector

    collector = _EngineCollector('pimc')
    pimc.register(collector)
    cloned = deepcopy(collector.engine)
    # Template started with default memory.enabled=True; profile_b sets memory.enabled=false!
    agent = NS(
        session_id='artist-s1',
        context_compressor=cloned,
        tools=[],
        valid_tool_names=set(),
        enabled_toolsets=None,
        _session_db=None,
        platform='telegram',
        model='artist-model',
    )
    _inject_context_engine_tools(agent)
    assert agent._context_engine_tool_names == {'ctx_expand', 'ctx_search', 'ctx_reduce'}
    assert 'ctx_memory' not in agent._context_engine_tool_names
    assert 'ctx_note' not in agent._context_engine_tool_names

    # Verify HOST-05: closing a clone never shuts down shared template resources
    sibling = deepcopy(collector.engine)
    sibling.on_session_start('artist-s2', hermes_home=str(profile_b))
    cloned.close()  # Clone close must be a safe detach!
    out = sibling.select_context([{'role': 'user', 'content': 'still alive'}])
    assert out[-1]['content'].endswith('still alive')

    # Verify HOST-03: closed per-request SessionDB (both writable and read_only) never logs reopen warnings or raises
    import hermes_state
    import persistence_assembly

    raw_store = persistence_assembly.open_persistence(
        persistence_assembly.profile_scope(home=profile_b), eager=True,
    )
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession
    raw_store.sessions.create(NewSession(session_id='api-ephemeral', source='api_server'))
    append_res = raw_store.messages.append_batch('api-ephemeral', [
        NewMessage.from_live({'role': 'user', 'content': 'ephemeral request body'}),
        NewMessage.from_live({'role': 'assistant', 'content': 'ephemeral reply body'}),
    ])
    row_id_1 = append_res.outcomes[0].as_row_annotation()['_row_id']
    raw_store.close()

    for ro_flag in (False, True):
        short_lived_db = hermes_state._engine_session_db(
            sibling, profile_b / 'state.db', read_only=ro_flag,
        )
        req_engine = deepcopy(collector.engine)
        req_engine.on_session_start('api-ephemeral', hermes_home=str(profile_b), session_db=short_lived_db)
        # Simulate api_server AIAgent.close() closing plugin_db while background thread still reads store.body()
        short_lived_db.close()
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            fetched = req_engine.store.body('api-ephemeral', row_id_1)
            assert fetched['content'] == 'ephemeral request body'
            assert 'was used after close()' not in caplog.text

    # Verify HOST-04: non-resident Telegram /ctx-status succeeds via run_inbound_hooks fallback
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent, MessageType
    from gateway.run_inbound import GatewayInboundMixin
    from gateway.session import SessionSource
    from hermes_cli import plugins as cli_plugins

    cmd_map = {}
    cmd_ctx = _EngineCollector('pimc')
    monkeypatch.setattr(cli_plugins, 'get_plugin_manager', lambda: NS(_plugin_commands=cmd_map))
    monkeypatch.setattr(cli_plugins, '_ensure_plugins_discovered', lambda: NS(_plugin_commands=cmd_map))
    pimc.register(cmd_ctx)
    monkeypatch.setattr('gateway.run._load_gateway_config', lambda: {'context': {'engine': 'pimc'}})
    monkeypatch.setattr('agent.agent_init._select_context_engine', lambda _cfg: deepcopy(cmd_ctx.engine))

    runner = GatewayInboundMixin()
    runner._draining = False
    runner.config = NS(multiplex_profiles=False)
    runner._session_key_for_source = lambda s: 'tg:dm:999'
    runner._resident_agent_for = lambda _k: None  # Evicted / non-resident!
    runner.session_store = NS(_persistence_for_key=lambda _k: None, _db_for_key=lambda _k: None)
    runner.async_session_store = NS(lookup_by_session_key=AsyncMock(return_value=NS(session_id='artist-s2')))
    runner._check_slash_access = lambda *a: None

    src = SessionSource(platform=Platform.TELEGRAM, chat_type='dm', chat_id='999', user_id='999')
    ev = MessageEvent(text='/ctx_status', source=src, message_type=MessageType.TEXT)
    handled, text, _ = asyncio.run(runner._hm_dispatch_plugin_command(ev, src, 'ctx_status'))
    assert handled is True
    parsed_status = json.loads(text)
    assert parsed_status['session_id'] == 'artist-s2'
    assert parsed_status['memory_enabled'] is False

    cmd_ctx.engine.close(force=True)
    collector.engine.close(force=True)
