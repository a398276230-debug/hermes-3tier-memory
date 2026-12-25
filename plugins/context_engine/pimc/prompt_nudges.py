from dataclasses import dataclass, field

from .store import MARK


def _approx_tokens_label(token_count: int) -> str:
    total = max(0, int(token_count))
    if total >= 1000:
        return f'~{max(1, round(total / 1000))}k tokens'
    return f'~{total} tokens'


def format_reclaimable_summary(count: int, token_count: int) -> str:
    output_count = max(0, int(count))
    if output_count == 0:
        label = 'spent tool outputs'
    elif output_count == 1:
        label = '1 spent tool output'
    else:
        label = f'{output_count} spent tool outputs'
    return f'{label} ({_approx_tokens_label(token_count)})'


def format_oldest_reclaimable_hint(items) -> str:
    if not items:
        return ''
    rendered = ' · '.join(
        f'{MARK}{tag}{MARK} {tool_name or "tool"}'
        for tag, tool_name, *_ in tuple(items)[:4]
    )
    return f'\noldest reclaimable: {rendered}.' if rendered else ''

CHANNEL1_MIN_TAIL_TOKENS = 60000
CHANNEL1_MIN_RECLAIMABLE_TOKENS = 25000
CHANNEL1_SAME_BAND_MIN_GROWTH_TOKENS = 25000
CHANNEL1_SAME_BAND_TAIL_RATIO = 0.08
CHANNEL1_STICKY_USER_TURN_GAP = 5
CHANNEL2_MIN_RECLAIMABLE_TOKENS = 50000
CHANNEL2_SEVERITY_THRESHOLD = 0.75
CHANNEL1_GENTLE_SEVERITY = 0.20
CHANNEL1_FIRM_SEVERITY = 0.40
CHANNEL1_URGENT_SEVERITY = 0.60

BAND_RANK = {'gentle': 1, 'firm': 2, 'urgent': 3, 'channel2': 4}


@dataclass
class Channel1NudgeState:
    last_nudge_band: str | None = None
    last_nudge_reclaimable: int = 0
    last_costs: dict[int, int] = field(default_factory=dict)
    last_queued_tags: frozenset[int] = field(default_factory=frozenset)
    post_reduce_baseline: int | None = None
    user_turns_since_nudge: int = 0
    seen_user_tag: int | None = None
    last_decision_tag: int | None = None
    last_decision_queued: frozenset[int] = field(default_factory=frozenset)
    last_decision_text: str = ''


def decide_reduce_nudge_level(
    reclaimable_tokens: int,
    *,
    tail_tokens: int | None = None,
    tail_budget_tokens: int = 16000,
) -> str | None:
    """Classify unstamped consumed tool output volume using upstream band thresholds.

    Upstream keeps both channels quiet below 60k live-tail tokens or 25k reclaimable
    tokens, then bands by the reclaimable/tail ratio (gentle/firm/urgent, with the
    channel-2 escalation at >=50k reclaimable and severity >=0.75).
    """
    total = max(0, int(reclaimable_tokens))
    tail = max(0, int(tail_tokens if tail_tokens is not None else (tail_budget_tokens or 16000)))
    if tail < CHANNEL1_MIN_TAIL_TOKENS or total < CHANNEL1_MIN_RECLAIMABLE_TOKENS:
        return None
    severity = min(1.0, total / max(tail, 1))
    if severity >= CHANNEL1_URGENT_SEVERITY:
        if total >= CHANNEL2_MIN_RECLAIMABLE_TOKENS and severity >= CHANNEL2_SEVERITY_THRESHOLD:
            return 'channel2'
        return 'urgent'
    if severity >= CHANNEL1_FIRM_SEVERITY:
        return 'firm'
    if severity >= CHANNEL1_GENTLE_SEVERITY:
        return 'gentle'
    return None


def build_sticky_reduce_reminder(reclaimable_items) -> str:
    """Build the compact 5-turn sticky ``Still unstamped:`` reminder."""
    items = tuple(reclaimable_items or ())
    if not items:
        return ''
    total_tokens = sum(int(cost) for _, _, cost in items)
    summary = format_reclaimable_summary(len(items), total_tokens)
    hint = format_oldest_reclaimable_hint(items)
    call = 'ctx_reduce(drop_tags=[...], reason="...")'
    body = f"Still unstamped: {summary}. Call {call} on the outputs you've already used."
    return f'<system-reminder>\n{body}{hint}\n</system-reminder>'


def build_reduce_reminder(
    reclaimable_items,
    *,
    tail_tokens: int | None = None,
    tail_budget_tokens: int = 16000,
) -> str:
    """Build a transient ``<system-reminder>`` block for consumed unstamped tool outputs."""
    items = tuple(reclaimable_items or ())
    if not items:
        return ''
    total_tokens = sum(int(cost) for _, _, cost in items)
    level = decide_reduce_nudge_level(
        total_tokens, tail_tokens=tail_tokens, tail_budget_tokens=tail_budget_tokens,
    )
    if level is None:
        return ''
    summary = format_reclaimable_summary(len(items), total_tokens)
    hint = format_oldest_reclaimable_hint(items)
    verb = 'is' if len(items) == 1 else 'are'
    call = 'ctx_reduce(drop_tags=[...], reason="...")'
    if level == 'channel2':
        body = (
            f'Your next step: call {call} on the outputs '
            f"you've already used ({summary}). Then continue your task."
        )
    elif level == 'urgent':
        body = (
            f'{summary} {verb} still unstamped. Call {call} now, before your next tool call, '
            f"on every output you've already used."
        )
    elif level == 'firm':
        body = (
            f'{summary} {verb} reclaimable. Make a {call} pass now over the outputs '
            f"you've already used, then continue."
        )
    else:
        body = (
            f'Housekeeping: {summary} {verb} reclaimable. Stamp each output with '
            f'{call} as soon as you\'ve taken what you need from it; don\'t wait for the task to finish.'
        )
    return f'<system-reminder>\n{body}{hint}\n</system-reminder>'


def decide_channel1_reminder(
    state: Channel1NudgeState | None,
    reclaimable_items,
    *,
    tail_tokens: int,
    tail_budget_tokens: int = 16000,
    tail_role: str = 'user',
    tail_tag: int | None = None,
    queued_tags: frozenset[int] = frozenset(),
    has_in_turn_reduce: bool = False,
) -> str:
    """Stateful Channel 1 damping, hysteresis, post-reduce grace, and 5-turn sticky reminder."""
    items = tuple(reclaimable_items or ())
    if state is None:
        if tail_role == 'tool':
            total = sum(int(c) for _, _, c in items)
            lvl = decide_reduce_nudge_level(total, tail_tokens=tail_tokens, tail_budget_tokens=tail_budget_tokens)
            if has_in_turn_reduce or lvl not in ('firm', 'urgent', 'channel2'):
                return ''
        return build_reduce_reminder(items, tail_tokens=tail_tokens, tail_budget_tokens=tail_budget_tokens)

    q_frozen = frozenset(queued_tags or ())
    if tail_tag is not None and state.last_decision_tag == tail_tag and state.last_decision_queued == q_frozen:
        return state.last_decision_text

    def _finish(text: str) -> str:
        if text:
            state.last_costs = {tag: cost for tag, _, cost in items}
        state.last_decision_tag = tail_tag
        state.last_decision_queued = q_frozen
        state.last_decision_text = text
        return text

    # Mute this turn only. The next user turn must still measure actual reclamation.
    if has_in_turn_reduce:
        return _finish('')

    if tail_role == 'user' and tail_tag is not None and tail_tag != state.seen_user_tag:
        state.seen_user_tag = tail_tag
        if state.last_nudge_band is not None:
            state.user_turns_since_nudge += 1

    total = sum(int(cost) for _, _, cost in items)
    level = decide_reduce_nudge_level(total, tail_tokens=tail_tokens, tail_budget_tokens=tail_budget_tokens)
    if level is None:
        state.last_nudge_band = None
        state.last_costs.clear()
        state.last_nudge_reclaimable = 0
        state.post_reduce_baseline = None
        state.user_turns_since_nudge = 0
        state.last_queued_tags = q_frozen
        return _finish('')

    if tail_role == 'tool' and level not in ('firm', 'urgent', 'channel2'):
        return _finish('')

    newly_queued = bool(q_frozen - state.last_queued_tags)
    if newly_queued:
        # A new tool call moves the protection window. Measure the actual tags
        # stamped from the last reminder, not a total inflated by newly eligible rows.
        prev_rec = sum(state.last_costs.values())
        removed = sum(state.last_costs.get(t, 0) for t in q_frozen - state.last_queued_tags)
        state.last_queued_tags = q_frozen
        if prev_rec > 0 and (removed * 2 >= prev_rec or level == 'gentle'):
            state.last_costs = {tag: cost for tag, _, cost in items}
            state.post_reduce_baseline = total
            state.last_nudge_band = level
            state.last_nudge_reclaimable = total
            state.user_turns_since_nudge = int(tail_role == 'user')
            return _finish('')
        state.post_reduce_baseline = None
        state.last_nudge_band = level
        state.last_nudge_reclaimable = total
        state.user_turns_since_nudge = 0
        return _finish(build_reduce_reminder(items, tail_tokens=tail_tokens, tail_budget_tokens=tail_budget_tokens))

    state.last_queued_tags = q_frozen
    growth_step = max(
        CHANNEL1_SAME_BAND_MIN_GROWTH_TOKENS,
        int(CHANNEL1_SAME_BAND_TAIL_RATIO * max(int(tail_tokens), 1)),
    )

    if state.post_reduce_baseline is not None:
        prev_rank = BAND_RANK.get(state.last_nudge_band or '', 0)
        if total >= state.post_reduce_baseline + growth_step or BAND_RANK[level] > prev_rank:
            state.post_reduce_baseline = None
        elif tail_role == 'user' and state.user_turns_since_nudge >= CHANNEL1_STICKY_USER_TURN_GAP:
            state.post_reduce_baseline = None
            state.last_nudge_band = level
            state.last_nudge_reclaimable = total
            state.user_turns_since_nudge = 0
            return _finish(build_sticky_reduce_reminder(items))
        else:
            return _finish('')

    prev_band = state.last_nudge_band
    if prev_band is None or BAND_RANK[level] > BAND_RANK[prev_band]:
        state.last_nudge_band = level
        state.last_nudge_reclaimable = total
        state.user_turns_since_nudge = 0
        return _finish(build_reduce_reminder(items, tail_tokens=tail_tokens, tail_budget_tokens=tail_budget_tokens))

    if BAND_RANK[level] < BAND_RANK[prev_band]:
        # Band fell without a new ctx_reduce (e.g. live tail denominator grew): quiet hysteresis.
        state.last_nudge_band = level
        state.last_nudge_reclaimable = total
        return _finish('')

    # Same band: fire full reminder only on significant new reclaimable growth, or compact sticky after 5 user turns.
    if total >= state.last_nudge_reclaimable + growth_step:
        state.last_nudge_reclaimable = total
        state.user_turns_since_nudge = 0
        return _finish(build_reduce_reminder(items, tail_tokens=tail_tokens, tail_budget_tokens=tail_budget_tokens))

    if tail_role == 'user' and state.user_turns_since_nudge >= CHANNEL1_STICKY_USER_TURN_GAP:
        state.last_nudge_reclaimable = total
        state.user_turns_since_nudge = 0
        return _finish(build_sticky_reduce_reminder(items))

    return _finish('')
