"""Batch 2 policy tests. In-memory Store, no model or external backend."""
import json
from copy import deepcopy

import pytest

from pimc import reclaim, tools
from pimc.embeddings import Embeddings
from pimc.store import Store, dump, stub, tokens

SCOPE = 'scope-A'
SID = 'session-A'
WINDOW = 100_000


@pytest.fixture
def store():
    db = Store(embeddings=Embeddings({'provider': 'off'}))
    db.bind(SCOPE, SID)
    try:
        with db.lock:
            yield db
    finally:
        db.close()


def index(store, messages):
    with store.db:
        return store.index(SCOPE, SID, messages, 1)


def user(text='ask', **kwargs):
    return dict(role='user', content=text, **kwargs)


def call(name='terminal', body='log' * 1600, *, cid='c', **args):
    return [dict(role='assistant', tool_calls=[dict(id=cid, function=dict(name=name, arguments=dump(args)))]),
            dict(role='tool', tool_call_id=cid, content=body)]


def recent():
    return call(cid='a') + call(cid='b') + call(cid='c')


def stage(store, ranges, scope=SCOPE):
    with store.db:
        store.db.executemany("INSERT INTO compartments(scope_key,start_tag,end_tag,status) VALUES(?,?,?,'staged')",
                             [(scope, start, end) for start, end in ranges])


def test_twenty_tools_preview_rollback_publish_expand_and_replay(store):
    original = [{'type': 'text', 'text': '测试\n\t ' * 700 + '尾  '}, {'type': 'text', 'text': '  '}]
    messages = [user()] + call('terminal', original) + sum([call(cid=str(i)) for i in range(19)], [])
    rows = index(store, messages)
    snapshot, writes = deepcopy(rows), store.db.total_changes
    preview = reclaim.plan(store, SCOPE, rows, WINDOW)
    assert [d.tag for d in preview] == [r['_tag'] for i, r in enumerate(rows)
                                        if r['role'] == 'tool' and sum(x['_cost'] for x in rows[i+1:]) >= 25000]
    assert preview[0].text == f'[auto-reduced §3§ (terminal, ~{rows[2]["_cost"]} tok); ctx_expand(tag=3, verbose=true)]'
    assert preview.tokens == sum(rows[d.tag-1]['_cost'] - tokens(d.text) for d in preview)
    assert store.db.total_changes == writes and rows == snapshot
    with pytest.raises(RuntimeError, match='abort'), store.db:
        assert reclaim.apply(store, SCOPE, rows, WINDOW, 2)
        raise RuntimeError('abort')
    assert not store.db.execute('SELECT 1 FROM archived_tool_blobs').fetchone()
    assert reclaim.plan(store, SCOPE, rows, WINDOW) == preview
    with store.db:
        stubs = reclaim.apply(store, SCOPE, rows, WINDOW, 3)
        assert stubs == [(d.mid, d.text) for d in preview]
        store.db.execute('INSERT INTO outbox VALUES(?,?,?)', (SID, 0, dump(stubs)))
    store.replay(SID)
    assert rows == snapshot
    assert store.body(SID, rows[2]['_db_id'])['content'] == preview[0].text
    assert tools.expand(store, SCOPE, tag=3, verbose=True)[0]['content'] == original
    assert not reclaim.apply(store, SCOPE, rows, WINDOW, 4)
    assert not reclaim.plan(store, SCOPE, rows, WINDOW)
    assert store.db.execute('SELECT count(*) FROM archived_tool_blobs').fetchone()[0] == len(stubs)


def test_turn_distance_ignores_injected_empty_synthetic_and_counts_image_once(store):
    messages = [user()] + call() + recent() + [
        user('§8§ <system-reminder>Still unstamped: 3</system-reminder>'), user('  '),
        user('bot', synthetic=True), user('bot', ignored=True), user('summary', syntheticHead=True),
        user([{'type': 'text', 'text': 'bot', 'synthetic': True}]), user('actual'),
        user([{'type': 'image_url', 'image_url': {'url': 'x'}}, {'type': 'text', 'text': 'caption'}])]
    rows = index(store, messages)
    assert not reclaim.plan(store, SCOPE, rows, WINDOW)
    rows = index(store, messages + [user('third')])
    assert [d.tag for d in reclaim.plan(store, SCOPE, rows, WINDOW)] == [3]
    # Cold admission can pass tag metadata only for users; still distinguish real turns.
    for row in rows:
        if row['role'] == 'user':
            row.pop('content')
    assert not reclaim.plan(store, SCOPE, rows[:-1], WINDOW)
    assert [d.tag for d in reclaim.plan(store, SCOPE, rows, WINDOW)] == [3]


def test_distance_exact_thresholds_and_protection_floor(store):
    rows = index(store, [user()] + call() + recent())
    distance = sum(r['_cost'] for r in rows[3:])
    rows[2]['_cost'] = 500
    assert not reclaim.plan(store, SCOPE, rows, distance * 4 + 1)
    assert reclaim.plan(store, SCOPE, rows, distance * 4)[0].tag == 3
    assert not reclaim.plan(store, SCOPE, rows, distance * 4, tail_budget_tokens=32000)
    rows[2]['_cost'] = 499
    assert not reclaim.plan(store, SCOPE, rows, distance * 4)


def test_supersession_uses_full_path_not_basename_and_binds_reused_call_ids(store):
    old = 'x' * 1100
    first = call('fs_read_text_file', old, path=r'C:\Repo\tmp\..\foo.py')
    first[0]['tool_calls'] = dump(first[0]['tool_calls'])
    second = call('fs_edit_file', old, filePath='c:/repo/foo.py')
    second[0]['tool_calls'][0]['function']['arguments'] = {'filePath': 'c:/repo/foo.py'}
    messages = ([user()] + first + second + call('read_file', old, path='other/foo.py')
                + call('write_to_file', old, TargetFile='C:/repo/./FOO.py')
                + call('read_file', dump({'content': 'latest', 'truncated': False}), file_path='C:/repo/foo.py')
                + recent())
    rows = index(store, messages)
    preview = reclaim.plan(store, SCOPE, rows, WINDOW)
    assert [d.tag for d in preview] == [3, 5, 9]
    assert preview[0].text == '[superseded §3§ (fs_read_text_file foo.py); ctx_expand(tag=3, verbose=true)]'
    rows[2]['_cost'] = 300
    assert [d.tag for d in reclaim.plan(store, SCOPE, rows, WINDOW)] == [5, 9]
    with store.db:
        assert len(reclaim.apply(store, SCOPE, rows, WINDOW, 5)) == 2
    assert tools.expand(store, SCOPE, tag=5)[0]['content'] == old


@pytest.mark.parametrize('name,body,args', [
    ('read_file', 'partial', {'offset': 42}), ('read_file', 'partial', {'limit': 12}),
    ('read_file', '{"content":"only first page","truncated":true}', {}),
    ('read_file', '{"status":"unchanged","dedup":true,"content_returned":false}', {}),
    ('read_file', 'Error: missing', {}), ('read_file', '{"error":"missing"}', {}),
    ('write_file', '{"success":false}', {}), ('fs_write_file', '{"exit_code":1}', {}),
    ('read_file', [{'type': 'text', 'text': '{"error":"blocked"}'}], {}),
    ('read_file', '{"error":"incomplete', {}), ('write_file', 'Cannot write foo.py', {}),
    ('write_file', 'ok', {'append': True}), ('patch', '{"success":true}', {}),
    ('terminal', 'ok', {}), ('read_file', 'ok', {'path': 'elsewhere/foo.py'}),
])
def test_failed_partial_or_unrelated_call_cannot_supersede(store, name, body, args):
    messages = ([user()] + call('read_file', 'old' * 380, path='./foo.py')
                + call(name, body, **({'path': 'foo.py'} | args)) + recent())
    assert not reclaim.plan(store, SCOPE, index(store, messages), WINDOW)


def test_write_covers_only_successful_old_full_results_and_pending_does_not_cover(store):
    messages = ([user()] + call('read_file', 'x' * 1100, path='a', limit=10)
                + call('read_file', 'Error: ' + 'x' * 1100, path='a')
                + call('patch', dump({'success': True, 'diff': 'x' * 1100}), path='a')
                + call('write_file', dump({'bytes_written': 2000, 'details': 'ok ' * 100}), path='./a') + recent())
    rows = index(store, messages)
    assert [d.tag for d in reclaim.plan(store, SCOPE, rows, WINDOW)] == [7]
    tools.reduce(store, SCOPE, [9])
    assert [d.tag for d in reclaim.plan(store, SCOPE, rows, WINDOW)] == [9]
    with store.db:
        assert not reclaim.apply(store, SCOPE, rows, WINDOW, 1)


def test_pending_protected_and_management_do_not_collide(store):
    rows = index(store, [user()] + call() + call('ctx_note', cid='note') + call('ctx_memory', cid='memory')
                 + call() + recent() + [user('one'), user('two'), user('three')])
    tools.reduce(store, SCOPE, [3, 11])
    tools.reduce(store, SCOPE, [3])
    preview = reclaim.plan(store, SCOPE, rows, WINDOW)
    assert [(d.tag, d.reason) for d in preview] == [(3, 'pending'), (9, 'auto-reduced')]
    assert preview[0].tokens == rows[2]['_cost'] - tokens(stub(3))
    protected = tools.compute_protected_tool_tags(rows)
    with store.db:
        auto = reclaim.apply(store, SCOPE, rows, WINDOW, 2)
        assert auto == [(rows[8]['_db_id'], preview[1].text)]
        assert tools.prepare_stubs(store, SCOPE, 2, protected_tags=protected) == [(rows[2]['_db_id'], stub(3))]
        assert tools.auto_reclaim_housekeeping(store, SCOPE, rows, 2, protected_tags=protected) == [
            (rows[4]['_db_id'], stub(5))]
    remaining = store.db.execute('SELECT target_tags_json FROM pending_ops WHERE executed_at IS NULL').fetchall()
    assert [json.loads(r[0]) for r in remaining] == [[11]]
    assert not reclaim.plan(store, SCOPE, rows, WINDOW)


def test_scope_and_identity_and_unconsumed_parallel_outputs(store):
    messages = [user()] + call() + recent() + [user('one'), user('two'), user('three')]
    rows = index(store, messages)
    store.bind('other', 'sid-B')
    with store.db:
        store.index('other', 'sid-B', messages, 1)
        assert not reclaim.apply(store, 'other', rows, WINDOW, 2)
    assert reclaim.plan(store, SCOPE, rows, WINDOW)
    # All four tools still await consumption if owned by one assistant.
    assert not reclaim.plan(store, SCOPE, rows[:2] + [r for r in rows[2:] if r['role'] != 'assistant'], WINDOW)


def cut(store, rows, current, candidate=6, **kwargs):
    return reclaim.choose_cut(store, SCOPE, rows, candidate, WINDOW, current, .65, .90, **kwargs)


@pytest.mark.parametrize('pending', [False, True])
def test_official_post_drop_target_inclusive_and_force_override(store, pending):
    rows = index(store, [user()] + call('terminal', 'z' * 78000) + [user('next'), user('third'), user('fourth')]
                 + [user('tail')] + recent())
    if pending:
        tools.reduce(store, SCOPE, [3])
    stage(store, [(1, 3)])
    freed = reclaim.plan(store, SCOPE, rows, WINDOW).tokens
    assert 25900 <= freed <= 26100
    assert cut(store, rows, 68000) == 0
    assert cut(store, rows, 48750 + freed) == 0
    # .75 * .65 * 100k = 48,750; .78 would wrongly suppress this staged cut.
    assert cut(store, rows, 48751 + freed) == 3
    assert cut(store, rows, 68000, force=True) == 6
    assert cut(store, rows, None) == 6
    assert not store.db.execute('SELECT 1 FROM archived_tool_blobs').fetchone()


def test_automatic_cut_stays_on_complete_staged_prefix_or_waits(store):
    rows = index(store, [user('a' * 30000), user(), user(), user(), user(), user(), user(), user()])
    stage(store, [(1, 6)], scope='other')
    assert cut(store, rows, 68000) == 0
    stage(store, [(1, 2), (3, 4), (5, 7)])
    assert cut(store, rows, 68000) == 4
    assert cut(store, rows, 64000) == 6
    assert cut(store, rows, 88000) == 6
    assert cut(store, rows, 90000) == 6
    assert cut(store, rows, 68000, candidate=0) == 0


def test_complete_candidate_cannot_grow_by_waiting_for_stage(store):
    rows = index(store, [user() for _ in range(7)])
    assert cut(store, rows, 1000) == 6
    stage(store, [(1, 6)])
    assert cut(store, rows, 87000) == 6


def test_staged_end_inside_tool_arc_is_not_a_cut(store):
    rows = index(store, [user('a' * 30000), user()] + call() + [user(), user(), user()])
    stage(store, [(1, 1), (2, 3)])
    assert cut(store, rows, 68000) == 1
    assert cut(store, rows, 90000, candidate=3) == 1
    assert cut(store, rows, 5000, candidate=3, force=True) == 1


def test_head_savings_not_counted_again_and_tail_savings_applied(store):
    rows = index(store, [user()] + call('terminal', 'x' * 15000) + [user()] + call('terminal', 'y' * 15000)
                 + recent() + [user(), user(), user()])
    stage(store, [(1, 3)])
    drops = reclaim.plan(store, SCOPE, rows, WINDOW)
    assert [d.tag for d in drops] == [3, 6]
    exact = 59800 + sum(r['_cost'] for r in rows[:3]) + drops[1].tokens
    assert cut(store, rows, exact - 1, candidate=12) == 3
    assert cut(store, rows, exact, candidate=12) == 0
    assert cut(store, rows, exact + 1, candidate=12) == 0


def test_engine_hot_prefix_then_stub_only_pass_and_manual_cut():
    from pimc import PiMagicContextEngine

    engine = PiMagicContextEngine(':memory:', context_length=WINDOW, embedding={'provider': 'off'},
                                  historian={'enabled': False}, dreamer={'enabled': False},
                                  compaction={'protect_last_n': 2, 'max_tail_messages': 8})
    try:
        messages = [user()] + call('terminal', 'z' * 78000, cid='first')
        before = engine.select_context(messages)
        messages += [user('next'), user('third'), user('fourth')] + recent()
        hot = engine.select_context(messages)
        assert engine.last_pass == 'stable' and hot[:3] == before[:3]
        assert not engine.store.db.execute('SELECT 1 FROM archived_tool_blobs').fetchone()
        kept = engine.compress(messages, current_tokens=68000)
        assert len(kept) == len(messages) and kept[2]['content'].startswith('[auto-reduced §3§')
        assert not engine.store.db.execute('SELECT 1 FROM compartments').fetchone()
        assert tools.expand(engine.store, engine.scope, tag=3)[0]['content'] == messages[2]['content']
        # A direct low-pressure call must still respect the caller's max-row cut.
        manual = engine.compress(kept)
        assert manual == kept[4:] and manual[0]['role'] == 'user'
    finally:
        engine.close()
