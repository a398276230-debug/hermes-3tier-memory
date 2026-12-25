"""Small, dependency-free helpers shared by the PiMC store modules."""
from collections import Counter
from collections.abc import Mapping
import hashlib
import json
import math
import re


MARK = chr(167)
IMAGE_TOKEN_ESTIMATE = 1200
_DATA_URI_B64_RE = re.compile(r'data:[a-zA-Z0-9.+/-]+;base64,[A-Za-z0-9+/=\s]{256,}')
_IMAGE_BLOCK_KINDS = frozenset({'image', 'image_url', 'input_image'})


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True)


def _strip_media(value):
    """Replace inline base64 data URIs and multimodal image blocks with a fixed token budget."""
    if isinstance(value, str):
        if ';base64,' in value:
            found = 0

            def _repl(_match):
                nonlocal found
                found += 1
                return '<binary>'

            cleaned = _DATA_URI_B64_RE.sub(_repl, value)
            if found:
                return cleaned, found * IMAGE_TOKEN_ESTIMATE
        return value, 0
    if isinstance(value, (list, tuple)):
        extra = 0
        changed = False
        items = []
        for item in value:
            c_item, c_tok = _strip_media(item)
            if c_tok or c_item is not item:
                changed = True
                extra += c_tok
            items.append(c_item)
        return (items if changed else value), extra
    if isinstance(value, Mapping):
        kind = value.get('type') or value.get('kind')
        if kind in _IMAGE_BLOCK_KINDS:
            return {'type': str(kind)}, IMAGE_TOKEN_ESTIMATE
        if kind == 'base64' and isinstance(value.get('data'), str) and len(value['data']) >= 256:
            return {'type': 'base64'}, IMAGE_TOKEN_ESTIMATE
        extra = 0
        changed = False
        out = {}
        for k, v in value.items():
            c_v, c_tok = _strip_media(v)
            if c_tok or c_v is not v:
                changed = True
                extra += c_tok
            out[k] = c_v
        return (out if changed else value), extra
    return value, 0


def tokens(value):
    sanitized, media_tokens = _strip_media(value)
    text = sanitized if isinstance(sanitized, str) else dump(sanitized)
    return max(1, (len(text.encode()) + 2) // 3 + media_tokens)


def words(text):
    parts = re.findall(r'[a-z0-9_]+|[\u3400-\u9fff]', text.casefold())
    return parts + [a + b for a, b in zip(parts, parts[1:]) if not a.isascii() and not b.isascii()]


def embedding(text):
    """Offline normalized feature hashing; no network dependency or model downloads."""
    vector = [0.] * 512
    for term, count in Counter(words(text)).items():
        key = int.from_bytes(hashlib.blake2s(term.encode(), digest_size=4).digest(), 'little')
        vector[key % len(vector)] += (1 + math.log(count)) * (1 if key & 512 else -1)
    norm = math.hypot(*vector) or 1
    return [x / norm for x in vector]


def fingerprint(msg):
    """Keep enough identity to reconcile a retry after scratch was lost, never its body."""
    role = msg['role']
    if role == 'tool' and msg.get('tool_call_id'):
        key = ('tool', msg['tool_call_id'])
    elif role == 'assistant' and msg.get('tool_calls'):
        calls = msg['tool_calls']
        if isinstance(calls, str):
            calls = json.loads(calls)
        ids = [call.get('id') for call in calls]
        key = ('calls', ids if all(ids) else calls)
    else:
        key = (role, msg.get('content') or '')
    return hashlib.sha256(dump(key).encode()).digest()


def stub(tag):
    return f'[reduced {MARK}{tag}{MARK}; ctx_expand(tag={tag}, verbose=true)]'


def decode(row):
    msg = {k: row[k] for k in ('role', 'content', 'tool_calls', 'tool_call_id', 'tool_name', 'timestamp',
                                'reasoning_content', 'reasoning_details') if k in row.keys() and row[k] is not None}
    for key in ('tool_calls', 'reasoning_details'):
        if isinstance(msg.get(key), str) and msg[key]:
            msg[key] = json.loads(msg[key])
    if isinstance(msg.get('content'), str) and msg['content'].startswith('\x00json:'):
        msg['content'] = json.loads(msg['content'][6:])
    msg['_db_id'] = int(row['id'] if 'id' in row.keys() else row['_row_id'])
    return msg
