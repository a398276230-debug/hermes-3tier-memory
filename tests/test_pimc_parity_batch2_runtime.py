import json

from pimc import PiMagicContextEngine


def test_usage_survives_eviction_and_restart(tmp_path):
    path = tmp_path/'p.db'
    e = PiMagicContextEngine(path, context_length=400000)
    try:
        e._open()
        assert e._max_tail_messages == 80
        e._usage.nudge_state.last_costs = {14: 55555}
        e._usage.nudge_state.last_queued_tags = frozenset({14})
        e.update_from_response({'prompt_tokens': 260001})
    finally:
        e.close()
    fresh = PiMagicContextEngine(path, context_length=400000, compaction={'max_tail_messages': 40})
    try:
        assert fresh.should_compress() and fresh._max_tail_messages == 40
        assert fresh.last_prompt_tokens == 260001
        assert fresh._usage.nudge_state.last_costs == {14: 55555}
        assert fresh._usage.nudge_state.last_queued_tags == frozenset({14})
    finally:
        fresh.close()


def test_cold_protected_pending_is_not_work(tmp_path):
    rows = [{'role':'user','content':'hi'}, {'role':'assistant','tool_calls':[{'id':'x'}]},
            {'role':'tool','content':'L'*16000,'tool_call_id':'x'}]
    now = [1.]
    e = PiMagicContextEngine(tmp_path/'p.db', clock=lambda:now[0])
    try:
        e.select_context(rows)
        assert json.loads(e.handle_tool_call('ctx_reduce',{'drop_tags':[3]})) == {'queued':[3]}
        now[0] += 600
        assert not e.should_compress()
        assert e.compress(rows, current_tokens=9000) == rows
        assert e.store.meta(e.scope)['last_served_at'] == 1.
    finally:
        e.close()
