"""Tool result protection used by reclaim planning and nudges."""
PROTECTED_MID_LOOP_RECENT_TOOLS = 3


def compute_protected_tool_tags(rows, *, tail_budget_tokens=16000) -> frozenset[int]:
    """Compute tool tags protected from mid-turn reclaim/nudge (in-flight + active loop window)."""
    if not rows:
        return frozenset()
    last_assistant_idx = max((i for i, r in enumerate(rows) if r['role'] == 'assistant'), default=-1)
    protected = set()
    # Any tool row after last_assistant_idx is unconsumed by the model.
    for row in rows[max(0, last_assistant_idx + 1):]:
        if row['role'] == 'tool' and '_tag' in row:
            protected.add(row['_tag'])
    # A new user message doesn't make the latest tool results disposable.
    token_window = max(4000, min(64000, int((tail_budget_tokens or 16000) * 0.25)))
    count = acc = 0
    for row in reversed(rows):
        if row['role'] != 'tool':
            continue
        if count >= PROTECTED_MID_LOOP_RECENT_TOOLS and acc >= token_window:
            break
        protected.add(row['_tag'])
        count += 1
        acc += int(row.get('_cost', 0))
    return frozenset(protected)
