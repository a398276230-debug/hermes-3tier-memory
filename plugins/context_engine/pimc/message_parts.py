"""Shared parsing for OpenAI-style tool calls and Anthropic content blocks."""
from __future__ import annotations

import json
from collections.abc import Mapping


def decode(value):
    """Decode provider JSON fields while treating malformed or deeply nested JSON as absent."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            return None
    return value


def content_blocks(value):
    """Return structured content blocks, or an empty tuple for scalar message content."""
    return tuple(value) if isinstance(value, (list, tuple)) else ()


def text_parts(value, *, types=(None, 'text', 'input_text', 'output_text')):
    """Extract textual blocks from either provider's content array."""
    if isinstance(value, str):
        return (value,)
    parts = []
    for block in content_blocks(value):
        if not isinstance(block, Mapping):
            continue
        kind = block.get('type') or block.get('kind')
        text = block.get('text')
        if kind in types and isinstance(text, str):
            parts.append(text)
    return tuple(parts)


def tool_calls(message):
    """Yield normalized call dictionaries from OpenAI fields or Anthropic tool_use blocks."""
    raw = decode(message.get('tool_calls')) if message.get('role') == 'assistant' else None
    if raw is None and message.get('role') == 'assistant':
        raw = [block for block in content_blocks(message.get('content'))
               if isinstance(block, Mapping) and block.get('type') == 'tool_use']
    if isinstance(raw, Mapping):
        raw = [raw]
    for call in raw if isinstance(raw, (list, tuple)) else ():
        if not isinstance(call, Mapping):
            continue
        fn = call.get('function')
        fn = fn if isinstance(fn, Mapping) else call
        name = fn.get('name')
        cid = call.get('id')
        if name is not None or cid is not None:
            yield {'id': cid, 'name': name, 'arguments': fn.get('arguments', fn.get('input')),
                   'raw': call}


def tool_result_blocks(message):
    """Yield every Anthropic result block, retaining its call id and error flag."""
    for block in content_blocks(message.get('content')):
        if isinstance(block, Mapping) and block.get('type') == 'tool_result':
            yield {'id': block.get('tool_use_id'), 'content': block.get('content'),
                   'is_error': bool(block.get('is_error')), 'raw': block}


def message_text(value, *, types=(None, 'text', 'input_text', 'output_text')):
    """Join provider text blocks using the established newline convention."""
    if isinstance(value, str):
        return value
    return '\n'.join(text_parts(value, types=types))
