"""Direct unit & state.db integration tests for PiMC prompt guidance and reduction nudges."""
import hashlib
import json
import sqlite3

from pimc import (
    MAGIC_CONTEXT_MARKER,
    PiMagicContextEngine,
    build_magic_context_block,
    build_magic_context_section,
    build_reduce_reminder,
)
from pimc.store import MARK, dump


def test_section_variants_and_block_guard():
    full = build_magic_context_section(
        memory_enabled=True,
        dreamer_enabled=True,
        ctx_reduce_callable=True,
        temporal_awareness_enabled=True,
        preset='full',
    )
    assert full.startswith(f'{MAGIC_CONTEXT_MARKER}\n\n### You are the user\'s long-term partner')
    assert 'ctx_reduce(drop_tags=[N, ...], reason="...")' in full
    assert 'drop="3-5"' not in full
    assert '<project-memory>' in full and 'ctx_note' in full
    assert '<note-nudge>' not in full and '<ephemeral-turn-context>' not in full
    assert 'Background memory consolidation' in full
    assert '`[+Xm]` elapsed-time markers' in full

    no_reduce_light = build_magic_context_section(
        memory_enabled=False,
        dreamer_enabled=True,
        ctx_reduce_callable=False,
        temporal_awareness_enabled=False,
        preset='light',
    )
    assert 'When `ctx_reduce` is unavailable' in no_reduce_light
    assert '<project-memory>' not in no_reduce_light
    assert 'ctx_memory' not in no_reduce_light and 'ctx_note' not in no_reduce_light
    assert '`[+Xm]`' not in no_reduce_light
    assert build_magic_context_section(preset='off') == ''
    assert build_magic_context_block(existing_system='prefix\n## Magic Context\ncustom') == ''
    assert build_magic_context_block(include_guidance=False) == ''


def test_reduce_reminder_excludes_tiny_and_ctx_reduce_self_outputs_and_persists_nothing(tmp_path):
    state_path = tmp_path / 'state.db'
    conn = sqlite3.connect(state_path)
    conn.execute('''CREATE TABLE messages(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        role TEXT NOT NULL,
        content TEXT,
        api_content TEXT,
        tool_call_id TEXT,
        tool_calls TEXT,
        tool_name TEXT,
        timestamp REAL,
        active INTEGER DEFAULT 1,
        compacted INTEGER DEFAULT 0
    )''')
    rows_to_seed = [
        ('sid', 'user', 'start check', None, None, None, 10.0),
        ('sid', 'assistant', '', None, json.dumps([
            {'id': 'c_tiny', 'function': {'name': 'ping'}},
            {'id': 'c_self', 'function': {'name': 'ctx_reduce'}},
            {'id': 'c_big', 'function': {'name': 'inspect_log'}},
            *[{'id': f'guard{i}', 'function': {'name': 'recent'}} for i in range(3)],
        ]), None, 11.0),
        ('sid', 'tool', 'ok', 'c_tiny', None, 'ping', 12.0),
        ('sid', 'tool', '{"queued":[1,2,3,4,5,6,7,8,9,10]}' * 8000, 'c_self', None, 'ctx_reduce', 13.0),
        ('sid', 'tool', 'LOG_LINE\n' * 12000, 'c_big', None, None, 14.0),
        # Leave the inspected output outside the newest three calls and 4k-token window.
        *[('sid', 'tool', 'x' * 4500, f'guard{i}', None, 'recent', 14.1 + i / 10) for i in range(3)],
        ('sid', 'assistant', 'summary ready', None, None, None, 15.0),
        ('sid', 'user', 'what next?', None, None, None, 16.0),
    ]
    with conn:
        conn.executemany(
            'INSERT INTO messages(session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp) '
            'VALUES (?,?,?,?,?,?,?)',
            rows_to_seed,
        )

    clock = [500.0]
    engine = PiMagicContextEngine(
        tmp_path / 'pimc.db',
        state_path=state_path,
        session_id='sid',
        clock=lambda: clock[0],
    )
    try:
        engine.on_session_start('sid')
        active = engine.store.backend.list_active('sid')
        first = engine.select_context(active, tool_schemas=['ctx_reduce'])
        prefix = hashlib.sha256(dump([first[:3], engine.frozen_tools]).encode()).hexdigest()

        tail_text = first[-1]['content']
        assert '<system-reminder>' in tail_text
        assert 'Housekeeping:' in tail_text
        assert '1 spent tool output' in tail_text
        assert f'oldest reclaimable: {MARK}5{MARK} inspect_log.' in tail_text
        assert f'{MARK}3{MARK} ping' not in tail_text and f'{MARK}3{MARK}' not in tail_text
        assert f'{MARK}4{MARK}' not in tail_text

        # state.db must never store <system-reminder> or <ephemeral-turn-context>.
        persisted = [r[0] for r in conn.execute("SELECT content FROM messages WHERE session_id='sid'")]
        assert all('<system-reminder>' not in (c or '') for c in persisted)

        # Stamp tag 5 -> reminder disappears on next hot turn while prefix hash stays byte-identical.
        assert json.loads(engine.handle_tool_call('ctx_reduce', {'drop_tags': [5], 'reason': 'extracted'})) == {
            'queued': [5],
        }
        clock[0] += 15
        second = engine.select_context(active, tool_schemas=['ctx_reduce'])
        assert hashlib.sha256(dump([second[:3], engine.frozen_tools]).encode()).hexdigest() == prefix
        assert '<system-reminder>' not in dump(second[1:])
    finally:
        engine.close()
        conn.close()


def test_direct_reminder_formatting_boundaries():
    assert build_reduce_reminder([]) == ''
    assert build_reduce_reminder([(3, 'read', 10)], tail_tokens=100000) == ''
    # Upstream channel-1 bands stay quiet below 60k live-tail or 25k reclaimable tokens.
    assert build_reduce_reminder([(3, 'read', 24000)], tail_tokens=100000) == ''
    gentle = build_reduce_reminder([(3, 'read', 25000)], tail_tokens=100000)
    assert 'Housekeeping: 1 spent tool output (~25k tokens) is reclaimable.' in gentle
    firm = build_reduce_reminder([(3, 'read', 20000), (6, 'grep', 20000)], tail_tokens=100000)
    assert '2 spent tool outputs (~40k tokens) are reclaimable. Make a ctx_reduce' in firm
    urgent = build_reduce_reminder(
        [(3, 'a', 20000), (5, 'b', 20000), (7, 'c', 20000)], tail_tokens=100000,
    )
    assert '3 spent tool outputs (~60k tokens) are still unstamped.' in urgent
    channel2 = build_reduce_reminder(
        [(3, 'a', 25000), (5, 'b', 25000), (7, 'c', 25000), (9, 'd', 25000), (11, 'e', 25000)],
        tail_tokens=160000,
    )
    assert 'Your next step: call ctx_reduce(drop_tags=[...], reason="...")' in channel2
    assert f'oldest reclaimable: {MARK}3{MARK} a · {MARK}5{MARK} b · {MARK}7{MARK} c · {MARK}9{MARK} d.' in channel2
    assert f'{MARK}11{MARK}' not in channel2
