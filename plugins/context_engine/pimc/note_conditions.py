"""Bounded, declarative note predicates. Nothing here evaluates code or runs Git."""
import math
import re
from datetime import datetime
from pathlib import Path

from .message_parts import text_parts

WHEN_SCHEMA = {
    'type': 'object', 'additionalProperties': False,
    'description': 'All specified conditions must match a future user turn. CLI only for workspace checks.',
    'properties': {
        'after': {'type': 'string', 'description': 'ISO timestamp or relative +30m, +2h, +1d.'},
        'mentions': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1, 'maxItems': 16,
                     'description': 'Any case-insensitive literal in the incoming user message.'},
        'file_contains': {'type': 'object', 'additionalProperties': False, 'required': ['path', 'text'],
                          'properties': {'path': {'type': 'string'}, 'text': {'type': 'string'}}},
        'git_commit_after': {'type': 'string', 'description': 'HEAD committed after ISO time or full ancestor ID.'},
    },
}


def _timestamp(value, now):
    if isinstance(value, str) and len(value) <= 64:
        match = re.fullmatch(r'\+([1-9][0-9]{0,5})([smhdw])', value)
        if match:
            return now + int(match[1]) * dict(s=1, m=60, h=3600, d=86400, w=604800)[match[2]]
        try:
            result = datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
            if math.isfinite(result):
                return result
        except (OSError, ValueError, OverflowError):
            pass
    raise ValueError('expected an ISO time or a positive duration such as +2h')


def _literal(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 256 or '\x00' in value:
        raise ValueError('expected a non-empty literal up to 256 characters')
    return value


def compile_when(raw, now, workspace):
    if not isinstance(raw, dict) or not raw or raw.keys() - WHEN_SCHEMA['properties'].keys():
        raise ValueError('invalid note condition')
    out = {}
    if 'after' in raw:
        out['after'] = _timestamp(raw['after'], now)
    if 'mentions' in raw:
        words = raw['mentions']
        if not isinstance(words, list) or not 1 <= len(words) <= 16:
            raise ValueError('expected 1 to 16 keywords')
        out['mentions'] = [_literal(word) for word in words]
    if 'file_contains' in raw or 'git_commit_after' in raw:
        if not workspace:
            raise ValueError('workspace conditions require a local CLI project')
        out['root'] = str(workspace)
    if 'file_contains' in raw:
        from .dream_workspace import _resolve
        spec = raw['file_contains']
        if (not isinstance(spec, dict) or set(spec) != {'path', 'text'}
                or not _resolve(Path(workspace), spec['path'])):
            raise ValueError('expected a safe project-relative path and text')
        out['file_contains'] = dict(path=spec['path'], text=_literal(spec['text']))
    if 'git_commit_after' in raw:
        value = _literal(raw['git_commit_after'])
        out['git_commit_after'] = (value.lower() if re.fullmatch('[0-9a-fA-F]{40}|[0-9a-fA-F]{64}', value)
                                   else _timestamp(value, now))
    return out


def _git_matches(root, after):
    from .dream_workspace import _resolve
    from .dream_workspace_evidence import GitEvidence
    repo = GitEvidence(root, _resolve)
    oid = repo.head
    if not oid:
        return False
    if isinstance(after, str):
        for _ in range(32):
            _, oid, _ = repo.commit(oid)
            if not oid or oid == after:
                return oid == after
        return False
    body = repo._object(oid, 'commit') or b''
    match = re.search(rb'^committer .* (\d+) [+-]\d{4}$', body.partition(b'\n\n')[0], re.M)
    return bool(match and int(match[1]) > after)


def matches(condition, now, content, workspace):
    if condition.get('after', now) > now:
        return False
    if words := condition.get('mentions'):
        from .search_text import clean
        text = clean('\n'.join(text_parts(content))).casefold()
        if not any(word.casefold() in text for word in words):
            return False
    if 'root' in condition:
        if not workspace or str(workspace) != condition['root']:
            return False
        root = Path(workspace)
        if spec := condition.get('file_contains'):
            from .dream_workspace import _resolve
            from .dream_workspace_evidence import snapshot
            source = snapshot(root, spec['path'], _resolve)
            if source.status != 'current' or spec['text'] not in (source.content or ''):
                return False
        if 'git_commit_after' in condition and not _git_matches(root, condition['git_commit_after']):
            return False
    return True
