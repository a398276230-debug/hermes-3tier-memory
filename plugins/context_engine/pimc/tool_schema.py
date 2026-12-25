"""Provider-facing schemas independent of the storage and dispatch layers."""
import copy
from .store import MARK
from .note_conditions import WHEN_SCHEMA


def schema(name, description, fields, required=()):
    return {'name': name, 'description': description, 'parameters': {'type': 'object',
            'properties': {k: {'type': v} if isinstance(v, str) else v for k, v in fields.items()},
            'required': list(required), 'additionalProperties': False}}


SCHEMAS = [
    schema(
        'ctx_expand',
        (
            f'Recover original archived messages or reduced tool outputs that are no longer on your live desk. '
            f'Pass `tag=N` alone to inspect a single `{MARK}N{MARK}` turn or `[reduced {MARK}N{MARK}; ...]` stub '
            f'(single-tag calls restore full unreduced raw tool output automatically), '
            f'or pass `start` and `end` (inclusive tag range from a `<session-history>` `{MARK}start{MARK}-{MARK}end{MARK}` '
            f'chapter entry or around a `ctx_search` hit, bounded to a 15k-token window with cursor continuation) '
            f'to open a stretch. Set `verbose=true` on a range to preview reduced raw tool outputs.'
        ),
        dict(
            chapter_id={'type': 'integer', 'description': 'Unique chapter_id from ctx_search, instead of tag or range.'},
            matched_scope={'type': 'string', 'description': 'Use the exact scope_key of a different session hit from ctx_search.'},
            start={'type': 'integer', 'description': 'First tag number of an inclusive range ( >= 1 ).'},
            end={'type': 'integer', 'description': 'Last tag number of an inclusive range ( >= start ).'},
            tag={'type': 'integer', 'description': f'Single tag number N from {MARK}N{MARK} or [reduced {MARK}N{MARK}; ...]. Use alone.'},
            verbose={'type': 'boolean', 'description': 'When true, restores raw tool output for reduced tool stubs (default true for single tag, false for ranges).'},
        ),
    ),
    schema(
        'ctx_search',
        (
            'Search the archive across compacted `<session-history>` chapters, original messages, active '
            'session notes, and `<project-memory>` facts (when project memory is enabled) using hybrid lexical + '
            'semantic ranking. Phrase `query` as a natural-language question carrying exact identifiers (paths, '
            'symbols, names, config keys, error text); check `ctx_search` before asking the user something that '
            'may already be recorded. Use returned `tag` or `start_tag`/`end_tag` coordinates with `ctx_expand`.'
        ),
        dict(
            query={'type': 'string', 'description': 'Natural-language search query including exact terms expected in the match.'},
            limit={'type': 'integer', 'description': 'Maximum ranked hits to return (default 5, max 100).'},
            sources={
                'type': 'array',
                'items': {'type': 'string', 'enum': ['chapter', 'chapter_chunk', 'message', 'memory', 'note']},
                'description': 'Optional subset of sources to search (chapter, message, memory, note).',
            },
            since={'type': 'string', 'description': 'Inclusive local YYYY-MM-DD start.'},
            until={'type': 'string', 'description': 'Inclusive local YYYY-MM-DD end.'},
            from_tag={'type': 'integer', 'description': 'Optional inclusive lower tag bound for chapter/message hits.'},
            to_tag={'type': 'integer', 'description': 'Optional inclusive upper tag bound for chapter/message hits.'},
            include_visible={'type': 'boolean', 'description': 'Include items already visible in live context or frozen project memory.'},
        ),
        ['query'],
    ),
    schema(
        'ctx_reduce',
        (
            f'Stamp consumed tool outputs on your desk as no longer needed for the work ahead. '
            f'Stamping is not a deletion: it queues tags for cache-safe reduction so the outputs stay readable '
            f'until the next refresh replaces them with `[reduced {MARK}N{MARK}; ctx_expand(tag=N, verbose=true)]`, '
            f'and `ctx_expand(tag=N, verbose=true)` restores the full raw output anytime. '
            f'Stamp file reads, search/grep dumps, build or test logs after acting on them, and redundant status '
            f'dumps as soon as consumed. Keep outputs still actively needed, unresolved errors, and never pass '
            f'user or assistant message tags (only `role="tool"` tags are reducible).'
        ),
        dict(
            drop_tags={
                'type': 'array',
                'items': {'type': 'integer'},
                'description': f'Integer tag numbers of consumed tool outputs to stamp, e.g. [3, 5]. Never pass "{MARK}3{MARK}" strings.',
            },
            reason={'type': 'string', 'description': 'Short reason why these tool outputs are no longer needed on the desk.'},
        ),
        ['drop_tags', 'reason'],
    ),
]

PROJECT_SCHEMAS = [
    schema(
        'ctx_memory',
        (
            'Manage durable project facts pinned in `<project-memory>` (`#id: fact`) across sessions. '
            'Write standalone architectural facts, rules, constraints, config values, or findings that cost '
            'turns to discover so they never have to be found again; update, get, archive, list, or delete facts '
            'by id. Use `ctx_note` instead for pending follow-up intentions.'
        ),
        dict(
            action={
                'type': 'string',
                'enum': ['write', 'update', 'get', 'archive', 'delete', 'list'],
                'description': 'Operation: write, update, get, archive, list, or delete a durable fact.',
            },
            id={'type': 'integer', 'description': 'Memory id (#id from <project-memory> or list; required for update/get/archive/delete).'},
            content={'type': 'string', 'description': 'Standalone durable fact text (1–4096 chars; required for write).'},
            category={'type': 'string', 'description': 'Short category label such as fact, constraint, config, or convention.'},
            importance={'type': 'number', 'description': 'Priority between 0 and 1 inclusive (default 0.5; higher pins first).'},
        ),
        ['action'],
    ),
    schema(
        'ctx_note',
        (
            'Manage the session tray of pending intentions — work you intend to return to in this session, with its '
            'findings attached (surfaced via `<note-nudge>`). Use when deferring follow-up work with evidence, or '
            'when the user says "take a note"; dismiss notes once completed or abandoned. Durable facts belong in `ctx_memory`.'
        ),
        dict(
            action={
                'type': 'string',
                'enum': ['read', 'write', 'update', 'dismiss'],
                'description': 'Tray action: write a new note, read active notes, update a note by id, or dismiss by id/note_ids.',
            },
            when=WHEN_SCHEMA,
            id={'type': 'integer', 'description': 'Note id (#id from <note-nudge> or read; used by read/update/dismiss).'},
            note_ids={
                'type': 'array',
                'items': {'type': 'integer'},
                'description': 'Optional batch note ids for read or dismiss.',
            },
            content={'type': 'string', 'description': 'Pending intention with attached findings (1–4096 chars; required for write/update).'},
        ),
        ['action'],
    ),
]

LIGHT_TOOL_DESCRIPTIONS = {
    'ctx_expand': f'Restore archived turns (`start`, `end`) or a single `{MARK}N{MARK}` / reduced stub (`tag=N`). 15k-token cap per call.',
    'ctx_search': 'Hybrid lexical+semantic search across archived chapters, messages, notes, and project memories.',
    'ctx_reduce': f'Queue consumed `role="tool"` tags (`drop_tags`) for cache-safe stubbing; recoverable via `ctx_expand(tag=N)`.',
    'ctx_memory': 'Pin, update, inspect, or retire durable `<project-memory>` facts shared across sessions.',
    'ctx_note': 'Read, write, update, or dismiss session-scoped pending follow-up notes.',
}

LIGHT_PARAM_DESCRIPTIONS = {
    'ctx_expand': {
        'chapter_id': 'Expand a chapter returned by ctx_search.',
        'matched_scope': 'Use the exact scope_key returned by ctx_search for a different session.',
        'start': 'Range start tag (>=1).',
        'end': 'Range end tag (>=start).',
        'tag': 'Single tag N to restore.',
        'verbose': 'Include raw tool blobs.',
    },
    'ctx_search': {
        'query': 'Search question with exact identifiers.',
        'limit': 'Max hits (default 5).',
        'sources': 'Filter sources.',
        'since': 'Start date YYYY-MM-DD.',
        'until': 'End date YYYY-MM-DD.',
        'from_tag': 'Min tag.',
        'to_tag': 'Max tag.',
        'include_visible': 'Include live-visible items.',
    },
    'ctx_reduce': {
        'drop_tags': 'Consumed tool tag integers.',
        'reason': 'Short reason.',
    },
    'ctx_memory': {
        'action': 'write|update|get|archive|delete|list.',
        'id': 'Fact id.',
        'content': 'Fact text.',
        'category': 'Category label.',
        'importance': 'Priority 0..1.',
    },
    'ctx_note': {
        'action': 'read|write|update|dismiss.',
        'id': 'Note id.',
        'note_ids': 'Batch note ids.',
        'content': 'Note text.',
    },
}


def build_schemas(*, memory_enabled=True, preset='full', tool_descriptions=None):
    base = list(SCHEMAS)
    if preset == 'off':
        base = [s for s in base if s['name'] != 'ctx_reduce']
    if memory_enabled:
        base.extend(PROJECT_SCHEMAS)
    out = copy.deepcopy(base)
    overrides = tool_descriptions or {}
    for item in out:
        tname = item['name']
        if preset == 'light':
            if tname in LIGHT_TOOL_DESCRIPTIONS:
                item['description'] = LIGHT_TOOL_DESCRIPTIONS[tname]
            p_map = LIGHT_PARAM_DESCRIPTIONS.get(tname, {})
            props = item.get('parameters', {}).get('properties', {})
            for pname, pdesc in p_map.items():
                if pname in props:
                    props[pname]['description'] = pdesc
        if tname in overrides and isinstance(overrides[tname], str) and overrides[tname].strip():
            item['description'] = overrides[tname].strip()
    return out
