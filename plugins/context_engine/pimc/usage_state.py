"""Persist only pressure and reminder damping, never borrowed worker handles."""
from dataclasses import asdict
import json

from .prompt import Channel1NudgeState


def save(engine):
    payload = json.dumps(asdict(engine._usage.nudge_state), default=sorted, separators=(',', ':'))
    with engine.store.lock, engine.store.db:
        engine.store.db.execute('''UPDATE session_meta SET persisted_prompt_tokens=?,nudge_state_json=?
            WHERE scope_key=? AND (persisted_prompt_tokens IS NOT ? OR nudge_state_json IS NOT ?)''',
            (engine.last_prompt_tokens, payload, engine.scope, engine.last_prompt_tokens, payload))


def load(engine):
    with engine.store.lock:
        meta = engine.store.meta(engine.scope)
    engine.last_prompt_tokens = engine.last_prompt_tokens or meta['persisted_prompt_tokens'] or 0
    if meta['nudge_state_json']:
        try:
            fields = json.loads(meta['nudge_state_json'])
            for key in ('last_decision_queued', 'last_queued_tags'):
                fields[key] = frozenset(fields.get(key, ()))
            fields['last_costs'] = {int(k): v for k, v in fields.get('last_costs', {}).items()}
            engine._usage.nudge_state = Channel1NudgeState(**fields)
        except (TypeError, ValueError, AttributeError):
            engine._usage.nudge_state = Channel1NudgeState()
