"""OpenAI schemas and server-side authorization for all semantic tools."""
from copy import deepcopy
from datetime import datetime, timezone

from .hindsight_hub import clean_text


def _tool(name, description, required, **fields):
    properties = {k: {'type': v} if isinstance(v, str) else v for k, v in fields.items()}
    return {'name': name, 'description': description, 'parameters': {
        'type': 'object', 'properties': properties, 'required': required, 'additionalProperties': False}}


_TOOLS = [
    _tool('memory_remember', 'Save one durable fact in the current conversation domain.', ['fact'],
          fact='string', category={'type': 'string', 'enum': ['personal', 'env']}, subject='string',
          tags={'type': 'array', 'items': {'type': 'string'}}),
    _tool('memory_forget', 'Invalidate the best matching fact. Optionally record its correction.',
          ['target_query'], target_query='string', correction='string', category='string'),
    _tool('memory_search', 'Search accessible memory. deep_reflect synthesizes evidence.',
          ['query'], query='string', domain='string', deep_reflect='boolean'),
    _tool('entity_lookup', 'Find a person, account or alias.', ['query'], query='string'),
    _tool('entity_propose', 'Submit an identity update for review.', ['person_id', 'patch'],
          person_id='string', patch='object'),
    _tool('entity_admin', 'Manage people or approve/reject a proposal.', ['action', 'person_id'],
          action='string', person_id='string', patch='object'),
]


def schemas(owner):
    return deepcopy(_TOOLS if owner else _TOOLS[:-1])


def _text(args, key):
    value = args[key]
    if not isinstance(value, str) or not (value := clean_text(value)):
        raise ValueError('nonempty text required')
    return value


def dispatch(hub, actor, name, args):
    registry, client = hub.registry, hub.client
    if not actor or not hub.write_bank(actor):
        raise PermissionError('untrusted actor')
    if name == 'entity_lookup':
        return registry.lookup(actor, _text(args, 'query'))
    if name == 'entity_propose':
        return registry.propose(actor, args['person_id'], args['patch'])
    if name == 'entity_admin':
        if not registry.allow_owner_secrets(actor):
            raise PermissionError('owner only')
        return registry.admin(actor, args['action'], args['person_id'], args.get('patch', {}))
    if name == 'memory_search':
        query = _text(args, 'query')
        search = client.reflect if args.get('deep_reflect') is True else client.recall
        return {bank: search(bank, query) for bank in hub.read_banks(actor, query, args.get('domain', 'all'))}
    bank = hub.write_bank(actor, args.get('category', 'personal'))
    if not bank:
        raise PermissionError('no writable bank')
    timestamp = datetime.now(timezone.utc).isoformat()
    if name == 'memory_remember':
        fact = _text(args, 'fact')
        tags = args.get('tags', [])
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            raise ValueError('invalid tags')
        registry.assert_safe(actor, args)
        ok = client.retain(bank, fact, tags=tags, context=args.get('subject', ''), timestamp=timestamp)
        return {'ok': ok, 'bank': bank}
    if name == 'memory_forget':
        query = _text(args, 'target_query')
        correction = _text(args, 'correction') if args.get('correction') else ''
        registry.assert_safe(actor, args)
        candidates = client.recall(bank, query)
        if not candidates or not (mid := candidates[0].get('id')):
            return {'ok': False, 'error': 'no matching memory'}
        if not client.forget(bank, mid):
            return {'ok': False, 'error': 'invalidation failed'}
        ok = not correction or client.retain(bank, '[SUPERSEDED] ' + correction, timestamp=timestamp)
        return {'ok': ok, 'invalidated': mid, 'bank': bank, 'corrected': bool(correction and ok)}
    raise ValueError('unknown tool')
