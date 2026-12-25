"""Sanitize and format provider messages, preserving the raw archive."""
import re
from copy import deepcopy

from .historian import gap
from .store import MARK, tokens


EPHEMERAL = re.compile(r'<ephemeral-turn-context\b[^>]*>(.*?)</ephemeral-turn-context>\s*', re.S)
LEADING_TAG_RE = re.compile(rf'^\s*(?:{MARK}\d+{MARK}\s*)+')


def strip_imitated_tags(text):
    """Strip leading model-imitated ``§N§ `` prefixes without altering body references."""
    if not isinstance(text, str) or not text:
        return text
    return LEADING_TAG_RE.sub('', text)


class AssistantPrefixFilter:
    """Only withhold a possible prefix. Once prose starts every delta passes unchanged."""

    def __init__(self):
        self.pending = ''
        self.started = False
        self.stripped = False

    def feed(self, text):
        if self.started or not text:
            return text
        raw = self.pending + text
        cleaned = strip_imitated_tags(raw)
        self.stripped |= cleaned != raw
        if self.stripped:
            cleaned = cleaned.lstrip()
        self.pending = cleaned
        if len(cleaned) <= 128 and re.fullmatch(rf'\s*(?:{MARK}\d*)?', cleaned):
            return ''
        return self.flush()

    def flush(self):
        self.started = True
        text, self.pending = self.pending, ''
        return text


def clean_message(message):
    """Patch 4 ingress seam: returns a detached persistable dict and transient blocks."""
    msg = deepcopy(message)
    blocks = []
    is_assistant = msg.get('role') == 'assistant'

    def strip(text):
        def collect(match):
            blocks.append(match[1].strip())
            return ''
        cleaned = EPHEMERAL.sub(collect, text)
        return strip_imitated_tags(cleaned) if is_assistant else cleaned

    for key in ('content', 'api_content'):
        value = msg.get(key)
        if isinstance(value, str):
            msg[key] = strip(value)
        elif isinstance(value, list):
            first_text_seen = False
            for part in value:
                if isinstance(part, dict) and isinstance(part.get('text'), str):
                    part_text = EPHEMERAL.sub(lambda m: (blocks.append(m[1].strip()), '')[1], part['text'])
                    if is_assistant and not first_text_seen:
                        part_text = strip_imitated_tags(part_text)
                        first_text_seen = True
                    part['text'] = part_text
    return msg, blocks


def safe_cut_index(messages, candidate):
    """candidate = number of rows to archive. Never split a user turn."""
    cut = min(candidate, len(messages) - 1)
    while cut > 0 and messages[cut]['role'] != 'user':
        cut -= 1
    return max(0, cut)


def safe_cutoff_db_id(messages, candidate):
    cut = safe_cut_index(messages, candidate)
    return messages[cut - 1]['_db_id'] if cut else None


def tail_cut(rows, *, min_rows=12, max_rows=40, tail_tokens=16000):
    # Preserve at least min_rows; for very short turns cap the target at max_rows.
    total = 0
    for n, row in enumerate(reversed(rows), 1):
        total += row['_cost']
        if n >= max_rows or (n >= min_rows and total >= tail_tokens):
            return safe_cut_index(rows, len(rows) - n)
    return 0


def wire(row, previous, blocks=(), *, temporal_enabled=True, trim_reasoning=False):
    allowed = ('role', 'content', 'name', 'tool_calls', 'tool_call_id', 'reasoning_content', 'reasoning_details',
               'function_call', 'refusal', 'audio')
    msg = {k: deepcopy(row[k]) for k in allowed if k in row}
    if trim_reasoning:
        if 'reasoning_content' in msg:
            if msg.get('tool_calls'):
                msg['reasoning_content'] = ' '
            else:
                msg.pop('reasoning_content', None)
        msg.pop('reasoning_details', None)
    prefix = f"{MARK}{row['_tag']}{MARK} " + gap(
        previous, row['_created_at'], role=row.get('role'), enabled=temporal_enabled,
    )
    if blocks:
        prefix = '<ephemeral-turn-context>\n' + '\n'.join(dict.fromkeys(blocks)) + '\n</ephemeral-turn-context>\n' + prefix
    if isinstance(msg.get('content'), list):
        for part in msg['content']:
            if isinstance(part, dict) and isinstance(part.get('text'), str):
                if row['role'] == 'assistant':
                    part['text'] = strip_imitated_tags(part['text'])
                break
        msg['content'].insert(0, {'type': 'text', 'text': prefix})
    else:
        body_text = msg.get('content') or ''
        if row['role'] == 'assistant':
            body_text = strip_imitated_tags(body_text)
        msg['content'] = prefix + body_text
    return msg


def _compute_reasoning_trim_set(rows, keep_reasoning_tokens: int) -> set[int]:
    """Return tag numbers whose ``reasoning_content`` exceeds the rolling tail reasoning budget."""
    if keep_reasoning_tokens is None or keep_reasoning_tokens < 0:
        return set()
    budget = int(keep_reasoning_tokens)
    trimmed = set()
    acc = 0
    for row in reversed(rows):
        rc = row.get('reasoning_content')
        if not isinstance(rc, str) or not rc.strip():
            continue
        cost = tokens(rc)
        if budget == 0 or (acc > 0 and acc + cost > budget):
            trimmed.add(row['_tag'])
        else:
            acc += cost
    return trimmed
