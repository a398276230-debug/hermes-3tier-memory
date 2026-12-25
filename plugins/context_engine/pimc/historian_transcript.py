"""Role-aware Historian input. Never slice the joined transcript or split a turn."""
import re

from .message_parts import decode as _decode, text_parts, tool_calls, tool_result_blocks
from .store import MARK, dump, tokens


_EPHEMERAL = re.compile(r'<ephemeral-turn-context\b[^>]*>.*?(?:</ephemeral-turn-context>|\Z)\s*', re.S | re.I)
_PREFIX = re.compile(rf'^\s*(?:{MARK}\d+{MARK}\s*)+')
_KEYS = ('path', 'file_path', 'filepath', 'targetfile', 'command', 'commandline', 'cmd',
         'query', 'pattern', 'url', 'cwd', 'status', 'exit_code')


def gap(previous, current, *, role=None, enabled=True):
    if not enabled or previous is None or current is None:
        return ''
    seconds = current - previous
    if seconds < (300 if role == 'user' else 900):
        return ''
    total_mins = int(seconds // 60)
    if total_mins < 60:
        return f'[+{total_mins}m] '
    total_hours, mins = divmod(total_mins, 60)
    if total_hours < 24:
        return f'[+{total_hours}h {mins}m] ' if mins else f'[+{total_hours}h] '
    days, hours = divmod(total_hours, 24)
    return f'[+{days}d {hours}h] ' if hours else f'[+{days}d] '


def _signatures(row, names):
    for call in tool_calls(row):
        name = str(call.get('name') or 'unknown')[:100]
        if isinstance(call.get('id'), str):
            names[call['id']] = name
        args = _decode(call.get('arguments'))
        parts = []
        if isinstance(args, dict):
            for key, value in args.items():
                if str(key).lower() in _KEYS and isinstance(value, (str, int, float, list)):
                    parts.append(f'{key}={str(value)[:140]}')
                elif key in ('content', 'text', 'code', 'patch', 'new_string') and isinstance(value, str):
                    parts.append(f'{key}=<{len(value)} chars>')
        yield f"{name}({', '.join(parts)[:300]})"


def _text(row):
    text = row.get('content') or ''
    if isinstance(text, (list, tuple)):
        text = '\n'.join(text_parts(text))
    elif not isinstance(text, str):
        text = dump(text) if row['role'] == 'tool' else ''
    text = _EPHEMERAL.sub('', text)
    if row['role'] in ('assistant', 'user'):
        return _PREFIX.sub('', text)
    if row['role'] == 'tool' and len(text) > 4000:
        return text[:2400] + f'\n...[tool output {len(text.encode())}B omitted]...\n' + text[-1200:]
    return text


def expand_tools(rows, *, unbound=None):
    previous = None
    names = {}
    for row in rows:
        role, when = row['role'], row.get('_created_at')
        text = _text(row)
        if role == 'assistant':
            names.clear()
            calls = ', '.join(_signatures(row, names))
            if calls:
                text += ' [calls: ' + _EPHEMERAL.sub('', calls) + ']'
        elif role == 'user':
            outputs = []
            for result in tool_result_blocks(row):
                label = names.get(str(result['id']), 'unknown')
                body = _text({'role': 'tool', 'content': result['content']})
                outputs.append(f'[{label}] {body}')
            text = '\n'.join(filter(None, (text, *outputs)))
            names.clear()
        if role == 'tool':
            name = row.get('tool_name') or row.get('name') or names.get(row.get('tool_call_id'))
            status = row.get('exit_code', row.get('status'))
            if name or status is not None:
                label = str(name or 'unknown')[:100]
                if status is not None:
                    label += f' status={status}'
                text = f'[{label}] {text}'
            elif unbound is not None and names and not row.get('tool_call_id'):
                # Detached legacy results have no call identity. Keep their full body as
                # separately tagged evidence, not as part of the preceding tool call.
                unbound[str(row['_tag'])] = text
                text = f'[unbound output: see unbound_outputs[{row["_tag"]}]]'
        yield gap(previous, when, role=role) + role + ': ' + text.encode('utf-8', 'replace').decode()
        previous = when


def prepare_historian_transcript(rows, *, unbound=None):
    rows = tuple(rows)
    return '\n'.join(f"{MARK}{row['_tag']}{MARK} {line}"
                     for row, line in zip(rows, expand_tools(rows, unbound=unbound)))


def _turns(rows, covered):
    turn = []
    for row in rows:
        if row['_tag'] <= covered:
            continue
        if turn and row['role'] == 'user':
            yield turn
            turn = []
        turn.append(row)
    if turn:
        yield turn


def _chunks(rows, covered, min_tokens=12000, max_tokens=28000):
    """Pack complete turns; an individual oversized turn wins over the soft cap."""
    target = max(1, int(min_tokens or 12000))
    chunk, cost, chars = [], 0, 0
    for turn in _turns(rows, covered):
        text = prepare_historian_transcript(turn)
        # Honor configured staging thresholds, not the cost of removed reasoning / blobs.
        size = max(tokens(text), sum(r.get('_cost', 0) or 0 for r in turn
                                     if r['role'] != 'tool' and not r.get('tool_calls')
                                     and not r.get('reasoning_content')))
        if chunk and (cost >= target or cost + size > max_tokens or chars + len(text) + 1 > 96000):
            yield chunk
            chunk, cost, chars = [], 0, 0
        chunk.extend(turn)
        cost += size
        chars += len(text) + 1
    if chunk:
        yield chunk


def _extract(chunk, lines):
    title = lines[0].split(': ', 1)[-1][:64] if lines else 'Archived chapter'

    def digest(n, size):
        if not lines:
            return title
        count = min(n, len(lines))
        return ' | '.join(lines[i * (len(lines) - 1) // max(1, count - 1)][:size] for i in range(count))

    return dict(title=title, p1=digest(16, 200), p2=digest(6, 120), p3=digest(2, 80), p4=title,
                importance=sum(row['role'] == 'user' for row in chunk) / max(1, len(chunk)), facts=[])
