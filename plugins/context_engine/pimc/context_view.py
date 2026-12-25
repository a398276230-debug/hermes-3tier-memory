"""Build frozen slots and transient user-turn additions."""
import hashlib
import json
from datetime import datetime

from . import prompt, tools, usage_state, work_policy
from .store import dump, tokens
from .wire import clean_message, wire, _compute_reasoning_trim_set


def select_context(self, request_messages, *, conversation_messages=None, incoming_message=None,
                   budget_tokens=0, turn_actor=None, ephemeral_blocks=(), tool_schemas=(),
                   entity_directory='', system_invariants='', force=False):
    actor = self._prepare_turn(turn_actor, clear=True)
    if actor and self.scope not in (actor.scope_key, dump(['session', actor.scope_key, self.session_id])):
        raise PermissionError('scope mismatch')
    store, scope, sid = self.store, self.scope, self.session_id
    system, clean, blocks = [], [], list(ephemeral_blocks)
    for i, original in enumerate(request_messages):
        msg, transient = clean_message(original)
        if msg['role'] in ('system', 'developer'):
            system.append(msg.get('content', ''))
            continue
        if i == len(request_messages) - 1 and msg['role'] in ('user', 'tool'):
            blocks.extend(transient)
        if 'api_content' in msg:
            msg.pop('api_content')
        clean.append(msg)
    if conversation_messages:
        ref = [m for m in conversation_messages if m['role'] not in ('system', 'developer')]
        for msg, source in zip(clean, ref):
            if msg['role'] != source['role'] or msg.get('tool_call_id') != source.get('tool_call_id'):
                break
            for key in ('_db_id', '_row_id', '_created_at', 'timestamp', '_sender_account'):
                if key in source:
                    msg.setdefault(key, source[key])
    if actor and clean and clean[-1]['role'] == 'user':
        clean[-1]['_sender_account'] = actor.sender_account
    private = self._private
    preset = self.prompt_preset
    dreamer_on = bool(self.memory_enabled and self.config['dreamer']['enabled'])
    prompt_opts = self.config.get('prompt_options') or {}
    temporal_on = bool(prompt_opts.get('temporal_awareness', True))
    injection_on = bool(prompt_opts.get('injection_enabled', True))
    audience = dump([scope, private, getattr(actor, 'trusted_transport', None), self.project,
                     self.memory_enabled, preset, dreamer_on, temporal_on, injection_on,
                     prompt_opts.get('language'), prompt_opts.get('caveman_text_compression')])
    now = self.clock()
    window = self._effective_window(budget_tokens)
    with store.lock:
        with store.db:
            rows = store.index(scope, sid, clean, now)
            meta = store.meta(scope)
            used = sum(m['_cost'] for m in rows) + tokens(system) + tokens(tool_schemas) + tokens(meta['frozen_session_history'])
            used += tokens(meta['frozen_memory']) if meta['frozen_memory'] else 0
            pressure = max(used, self.last_prompt_tokens) / window
            existing_system = '\n'.join(str(x) for x in system if x)
            cold = meta['last_served_at'] is None or now - meta['last_served_at'] >= self.cache_ttl
            refresh = (
                cold
                or force
                or pressure >= self.threshold_percent
                or meta['audience'] != audience
                or meta['frozen_system'] is None
                or len(existing_system) > len(meta['frozen_system'])
            )
            self.last_pass = 'emergency' if pressure >= self.thresholds['emergency'] else 'busting' if refresh else 'stable'
            if refresh:
                # The greedy budget may skip a large row but retain an earlier small one.
                # Freeze the exact set, not just a high-water mark, across request clones.
                trim = _compute_reasoning_trim_set(rows, self._keep_reasoning_tokens)
                store.db.execute('UPDATE session_meta SET frozen_reasoning_trim=? WHERE scope_key=?',
                                 (dump(sorted(trim)), scope))
                if actor and self._authority:
                    entity_directory, system_invariants = self._authority.render_context_blocks(actor)
                elif actor and self.registry:
                    entity_directory = self.registry.render_directory(actor)
                    system_invariants = self.registry.render_invariants(actor)
                entity_hash = hashlib.sha256(entity_directory.encode()).hexdigest()
                tools_json = dump(tool_schemas)
                memory = tools.project_block(store, self.project, self.config['memory']['budget_tokens']) if self.memory_enabled else ''
                upgraded = self.historian.consume_upgraded(scope)
                guidance = prompt.build_magic_context_block(
                    existing_system=existing_system,
                    include_guidance=injection_on,
                    memory_enabled=self.memory_enabled,
                    dreamer_enabled=dreamer_on,
                    temporal_awareness_enabled=temporal_on,
                    preset=preset,
                    language=prompt_opts.get('language'),
                    caveman_text_compression=bool(prompt_opts.get('caveman_text_compression', False)),
                    guidance_override_text=self._load_guidance_override(),
                    skip_signatures=prompt_opts.get('skip_signatures', ()),
                )
                fresh_date = datetime.fromtimestamp(now).date().isoformat()
                # GAP-18: If refresh fired solely due to cache_ttl expiry and no underlying
                # component changed, preserve the frozen date string so provider prefix cache can still hit.
                only_cold = (
                    cold
                    and not force
                    and pressure < self.threshold_percent
                    and meta['audience'] == audience
                    and meta['frozen_system'] is not None
                    and len(existing_system) <= len(meta['frozen_system'])
                    and meta['frozen_date_str'] is not None
                    and not upgraded
                    and meta['frozen_session_history'] is not None
                    and entity_hash == meta['frozen_entity_hash']
                    and tools_json == meta['frozen_tools']
                    and memory == (meta['frozen_memory'] or '')
                )
                date = meta['frozen_date_str'] if only_cold else fresh_date
                text = '\n'.join(
                    str(x) for x in [*system, guidance, date, system_invariants, f'[{scope}]', entity_directory] if x
                )
                if not (only_cold and text == meta['frozen_system']):
                    date = fresh_date
                    text = '\n'.join(
                        str(x) for x in [*system, guidance, date, system_invariants, f'[{scope}]', entity_directory] if x
                    )
                    store.db.execute(
                        '''UPDATE session_meta SET frozen_date_str=?,frozen_system=?,frozen_tools=?,
                           frozen_entity_hash=?,audience=?,frozen_memory=? WHERE scope_key=?''',
                        (date, text, tools_json, entity_hash, audience, memory, scope),
                    )
                if meta['frozen_session_history'] is None or upgraded:
                    store.db.execute(
                        'UPDATE session_meta SET frozen_session_history=? WHERE scope_key=?',
                        (self._render_history(scope, pressure=pressure), scope),
                    )
            store.db.execute('UPDATE session_meta SET last_served_at=? WHERE scope_key=?', (now, scope))
        meta = store.meta(scope)
        self.frozen_tools = json.loads(meta['frozen_tools'])
        memory = meta['frozen_memory'] if self.memory_enabled else ''
        history = (memory + '\n' if memory else '') + meta['frozen_session_history']
        if rows and rows[-1]['role'] == 'user':
            if self.memory_enabled:
                from .notes import workspace_for
                if note_block := tools.maybe_note_nudge(store, scope, self.note_scope, rows, now,
                                                       workspace=workspace_for(self)):
                    blocks.append(note_block)
            if preset != 'off':
                if reminder := tools.reduce_nudge(
                    store, scope, rows, tail_budget_tokens=self._tail_tokens, state=self._usage.nudge_state,
                ):
                    blocks.append(reminder)
        elif rows and rows[-1]['role'] == 'tool' and preset != 'off':
            if reminder := tools.reduce_nudge(
                store, scope, rows, tail_budget_tokens=self._tail_tokens, state=self._usage.nudge_state,
            ):
                blocks.append(reminder)
        trimmed_reasoning_tags = set(json.loads(meta['frozen_reasoning_trim'] or '[]'))
        usage_state.save(self)
    if (rows and rows[-1]['role'] == 'user' and self.config['search_hint']['enabled']
            and preset != 'off' and injection_on):
        from .search import hint
        body = rows[-1].get('content')
        if isinstance(body, str) and body.strip():
            suggestion = hint(store, scope, self.project if self.memory_enabled else None,
                              body, memory, meta['frozen_session_history'])
            if suggestion:
                blocks.append(suggestion)
    result = [dict(role='system', content=meta['frozen_system']),
              dict(role='user', content=history), dict(role='assistant', content='History indexed.')]
    previous = rows[0]['_created_at'] if rows else now
    for row in rows:
        attach = row is rows[-1] and row['role'] in ('user', 'tool')
        result.append(wire(row, previous, blocks if attach else (), temporal_enabled=temporal_on,
                           trim_reasoning=row['_tag'] in trimmed_reasoning_tags))
        previous = row['_created_at']
    work_policy.prepare_during_tools(self, rows)
    return result
