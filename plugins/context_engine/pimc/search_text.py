"""Plain text shared by FTS (apply pimc_terms once), vectors and result snippets."""
import re

from .store import words
from .message_parts import decode as _decode, tool_calls, text_parts

_TRANSIENT = re.compile(r'<(ephemeral-turn-context|system-reminder|ctx-search-hint)\b[^>]*>.*?(?:</\1>|\Z)',
                        re.S | re.I)
_ARGUMENTS = {'path', 'file_path', 'filepath', 'targetfile', 'target_file', 'command', 'cmd',
              'commandline', 'command_line', 'query', 'pattern', 'url'}
_STOP = frozenset('''the a an is are was were be been being have has had do does did to of in for on
with at by from as into about what where when which who how why this that these those it its and or but
if then than so please can could would you your me my we us our tell show find look up again help just
now before earlier previously remember 这个 那个 什么 之前 一下 怎么 我们 你能 可以 能不能 还有 现在 请问
一下 帮我 的是 有没有 继续 好的 知道 记得 之前 再次'''.split())


def clean(value):
    if isinstance(value, list):
        value = '\n'.join(text_parts(value))
    if not isinstance(value, str):
        return ''
    text = _TRANSIENT.sub('', value)
    return re.sub(r'^(?:\s*§\d+§)+\s*', '', text).replace('\x00', '').strip()


def message_text(msg):
    """Raw index text, never arguments like write_file.content or reasoning fields."""
    msg = dict(msg)
    parts = [clean(msg.get('content'))[:24576]]
    for call in tool_calls(msg):
        fields = [clean(call.get('name'))]
        args = _decode(call.get('arguments'))
        if isinstance(args, dict):
            for key, value in args.items():
                if str(key).casefold() in _ARGUMENTS:
                    for arg in value if isinstance(value, list) else [value]:
                        if isinstance(arg, str):
                            fields.append(clean(arg)[:2048])
        parts.append(' '.join(fields))
    # JSON-escaped lone surrogates must not abort the caller's SQLite transaction.
    return '\n'.join(filter(None, parts)).encode('utf-8', 'replace').decode()


def chapter_text(row):
    """Raw title, detailed summary and fact bodies (not JSON keys or categories)."""
    row = dict(row)
    facts = _decode(row.get('facts'))
    texts = []
    if isinstance(facts, list):
        for fact in facts:
            texts.append(clean(fact.get('content') if isinstance(fact, dict) else fact))
    return '\n'.join([clean(row.get('title')), clean(row.get('p1')), ' '.join(filter(None, texts))
                      ]).strip().encode('utf-8', 'replace').decode()


def _text(store, row):
    if row['raw_content'] is not None:
        return message_text({'content': _decode(row['raw_content'])})
    try:
        return message_text(store.body(row['session_id'], row['db_message_id']))
    except LookupError:
        return ''


def query_terms(query, *, probe=False):
    raw = list(dict.fromkeys(words(query)))
    if probe or len(raw) > 6:
        filtered = [t for t in raw if t not in _STOP and (len(t) > 1 or not (probe or t.isascii()))]
        if filtered or probe:
            raw = filtered
    return raw[:24 if probe else 48]


def snippet(text, terms, size):
    """Keep a matched path or late detail in view rather than always taking the head."""
    text = ' '.join(text.split())
    if len(text) <= size:
        return text
    folded = text.casefold()
    for term in sorted(terms, key=len, reverse=True):
        pos = folded.find(term)
        if pos >= 0:
            start = max(0, min(pos - size // 4, len(text) - size))
            return text[start:start + size]
    return text[:size]
