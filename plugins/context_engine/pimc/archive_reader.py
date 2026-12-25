"""Read and bound tag/range expansions without changing the underlying blobs."""
import json
from .store import MARK, dump, tokens

CTX_EXPAND_TOKEN_BUDGET = 15000
CTX_EXPAND_RANGE_VERBOSE_PREVIEW_CHARS = 8000


def _bounded_preview(item, budget):
    # Count the actual JSON representation (escaping and non-ASCII included).
    text = item.get('content')
    if not isinstance(text, str) or not text:
        text = dump(item)
    preview = dict(tag=item['tag'], role=item['role'], content_truncated=True,
                   original_bytes=len(text.encode('utf-8')))
    low, high = 0, min(len(text) // 2, budget * 3 // 2)
    while low < high:
        n = (low + high + 1) // 2
        preview['content'] = text[:n] + '\n...[omitted]...\n' + text[-n:]
        if tokens([preview]) <= budget:
            low = n
        else:
            high = n - 1
    preview['content'] = text[:low] + '\n...[omitted]...\n' + (text[-low:] if low else '')
    return preview


def expand(store, scope, start=None, end=None, tag=None, verbose=None, *,
           live_guard=False, token_budget=CTX_EXPAND_TOKEN_BUDGET, single_budget=30000):
    single_mode = tag is not None
    if single_mode:
        start = end = tag
    if not isinstance(start, int) or not isinstance(end, int) or isinstance(start, bool) or isinstance(end, bool) or not 1 <= start <= end:
        raise ValueError('provide tag or start/end')
    effective_verbose = True if (verbose is None and single_mode) else bool(verbose)
    rows = store.db.execute(
        '''SELECT t.*,b.raw_content FROM tags t LEFT JOIN archived_tool_blobs b
           ON b.db_message_id=t.db_message_id AND b.session_id=t.session_id
           WHERE t.scope_key=? AND t.tag_number BETWEEN ? AND ? ORDER BY t.tag_number''',
        (scope, start, end),
    ).fetchall()
    if not rows:
        return []

    if live_guard and not single_mode:
        meta = store.meta(scope)
        floor = meta['view_floor_tag'] if meta else 1
        if meta and meta['last_served_at'] is not None and all(
            r['tag_number'] >= floor and r['status'] == 'active' and r['raw_content'] is None
            for r in rows
        ):
            lo, hi = rows[0]['tag_number'], rows[-1]['tag_number']
            return [{
                'tag': lo,
                'role': 'system',
                'already_visible': True,
                'start': lo,
                'end': hi,
                'content': f'Tags {MARK}{lo}{MARK}-{MARK}{hi}{MARK} are already visible on your live desk.',
            }]

    out = []
    spent = 0
    for idx, row in enumerate(rows):
        mid = row['db_message_id']
        msg = store.body(row['session_id'], mid)
        msg.pop('api_content', None)
        was_reduced = row['status'] == 'stub' or row['raw_content'] is not None
        if effective_verbose and row['raw_content'] is not None:
            restored = json.loads(row['raw_content'])
            if not single_mode and start < end:
                raw_text = restored if isinstance(restored, str) else dump(restored)
                if len(raw_text) > CTX_EXPAND_RANGE_VERBOSE_PREVIEW_CHARS:
                    byte_len = len(raw_text.encode('utf-8'))
                    tnum = row['tag_number']
                    restored = (
                        f'[raw tool output {byte_len} bytes; preview — call ctx_expand(tag={tnum}) for full output]\n'
                        f'{raw_text[:4500]}\n...[omitted]...\n{raw_text[-2000:]}'
                    )
            msg['content'] = restored
        clean_item = dict({k: v for k, v in msg.items() if not k.startswith('_')}, tag=row['tag_number'])
        if single_mode and verbose is None and was_reduced:
            clean_item['reduced'] = True

        if single_mode and single_budget and tokens([clean_item]) > single_budget:
            return [_bounded_preview(clean_item, single_budget)]
        if not single_mode and token_budget and token_budget > 0:
            cost = tokens(clean_item)
            if not out and cost > token_budget:
                # Guarantee progress on a single oversized message at the head of a range.
                content_str = clean_item.get('content')
                if not isinstance(content_str, str):
                    content_str = dump(content_str)
                max_chars = max(1024, (token_budget - 200) * 3)
                tnum = row['tag_number']
                clean_item['content'] = (
                    f'{content_str[:max_chars]}\n'
                    f'...[truncated to fit {token_budget}-token budget; call ctx_expand(tag={tnum}) for full content]'
                )
                clean_item['content_truncated'] = True
                out.append(clean_item)
                if idx + 1 < len(rows):
                    next_tag = rows[idx + 1]['tag_number']
                    out.append({
                        'tag': next_tag,
                        'role': 'system',
                        'truncated': True,
                        'next_start': next_tag,
                        'end': end,
                        'content': (
                            f'Truncated at {MARK}{tnum}{MARK} ({token_budget}-token budget); '
                            f'call ctx_expand(start={next_tag}, end={end}) to continue.'
                        ),
                    })
                break
            if out and spent + cost > token_budget:
                next_tag = row['tag_number']
                last_tag = out[-1]['tag']
                out.append({
                    'tag': next_tag,
                    'role': 'system',
                    'truncated': True,
                    'next_start': next_tag,
                    'end': end,
                    'content': (
                        f'Truncated at {MARK}{last_tag}{MARK} ({token_budget}-token budget); '
                        f'call ctx_expand(start={next_tag}, end={end}) to continue.'
                    ),
                })
                break
            spent += cost
        out.append(clean_item)
    return out
