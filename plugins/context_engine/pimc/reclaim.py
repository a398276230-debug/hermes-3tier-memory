"""Batch 2 tail reclaim. Call with store.lock held and Store.index rows.

plan(store, scope, rows, window) -> Plan (iterable, bool, .tokens = net savings).
apply(store, scope, rows, window, now) -> list[(db_message_id, stub_text)];
    pass rows[cut:] in the page transaction. Caller owns prepare_stubs (pending),
    auto_reclaim_housekeeping, marker persistence, outbox and commit.
choose_cut(store, scope, rows, candidate, window, current_tokens, threshold,
           emergency) -> int (rows to archive; thresholds as fractions).
All three take optional keyword tail_budget_tokens=16000 for tool protection.
Only apply writes. Explicit/manual cuts bypass choose_cut or use force=True.
"""
from __future__ import annotations

import posixpath
import re
from typing import NamedTuple

from . import tools
from .message_parts import decode as _decode, tool_calls
from .store import dump, stub, tokens
from .wire import safe_cut_index

POST_DROP_TARGET_RATIO = .75  # @cortexkit/pi-magic-context 0.49.125, dist/index.js:27266
_READ = {'read', 'read_file', 'read_text_file', 'fs_read_file', 'fs_read_text_file', 'view_file'}
_WRITE = {'write', 'write_to_file', 'write_file', 'fs_write_file'}
_EDIT = {'edit', 'edit_file', 'fs_edit_file', 'patch', 'apply_patch', 'multi_edit'}
_FULL = _READ | _WRITE
_FILES = _FULL | _EDIT
_SLICE = {'offset', 'limit', 'head', 'tail', 'range', 'lines', 'line_range', 'start', 'end',
          'start_line', 'end_line', 'startLine', 'endLine', 'StartLine', 'EndLine', 'view_range'}
_FAILED = re.compile(r'^(?:error|failed|failure|exception|traceback|permission denied|file not found|'
                     r'blocked|enoent|eacces|unable to|cannot|could not|not found|access denied)\b', re.I)
_TRANSIENT = re.compile(r'^\s*(?:§\d+§\s*)+|<system-reminder>.*?</system-reminder>|'
                        r'<ephemeral-turn-context\b[^>]*>.*?</ephemeral-turn-context>|'
                        r'<instruction name="deferred_notes">.*?</instruction>', re.S)


class Drop(NamedTuple):
    tag: int
    mid: int
    name: str
    reason: str
    text: str
    tokens: int


class Plan(tuple):
    @property
    def tokens(self) -> int:
        return sum(drop.tokens for drop in self)


def _real_turn(store, sid, row):
    if row['role'] != 'user':
        return False
    if 'content' not in row:  # cold_work may provide only tag metadata
        try:
            row = {**store.body(sid, row['_db_id']), **row}
        except LookupError:
            return False
    if any(row.get(k) for k in ('syntheticHead', 'synthetic', 'ignored', '_synthetic')):
        return False
    content = row.get('content')
    for part in content if isinstance(content, list) else [content]:
        if isinstance(part, dict):
            if part.get('ignored') or part.get('synthetic'):
                continue
            kind = part.get('type') or part.get('kind')
            if kind in ('image', 'image_url', 'input_image', 'file', 'input_file'):
                return True
            if kind not in (None, 'text', 'input_text'):
                continue
            part = part.get('text')
        if isinstance(part, str) and _TRANSIENT.sub('', part).strip():
            return True
    return False


def _calls(rows):
    """Bind results only to preceding calls; provider IDs may be reused between turns."""
    bound, calls = {}, {}
    for row in rows:
        if row['role'] == 'tool':
            call = calls.pop(str(row.get('tool_call_id') or ''), None)
            if call:
                bound[row['_tag']] = call
        elif row['role'] in ('assistant', 'user'):
            calls.clear()
            for item in tool_calls(row):
                if item.get('id'):
                    calls[str(item['id'])] = (item.get('name'), item.get('arguments'))
    return bound


def _failure(data):
    return (any(data.get(k) for k in ('error', 'is_error', 'isError', 'failed', 'no_change'))
            or any(data.get(k) is False for k in ('success', 'ok', 'verified'))
            or data.get('exit_code') not in (None, 0, '0')
            or str(data.get('status')).lower() in ('error', 'failed', 'failure', 'unchanged', 'denied', 'cancelled'))


def _file_result(body):
    if isinstance(body, list):
        # Never treat an error block, empty result or binary-only read as coverage.
        if any(_failure(p) for p in body if isinstance(p, dict)):
            return None
        body = '\n'.join(p['text'] for p in body if isinstance(p, dict) and isinstance(p.get('text'), str))
    if isinstance(body, str):
        body = body.strip()
        if not body or _FAILED.match(body):
            return None
        if body.startswith('{'):
            body = _decode(body)
    if isinstance(body, dict) and body and not _failure(body):
        return body
    return {} if isinstance(body, str) else None


def _file(row, name, args):
    """Successful file operation, never resolving a user-supplied path against the host FS."""
    if name not in _FILES or _failure(row):
        return None
    args = _decode(args)
    if not isinstance(args, dict):
        return None
    path = next((args[k] for k in ('path', 'file_path', 'filePath', 'TargetFile', 'target_file') if args.get(k)), None)
    if not isinstance(path, str) or not path.strip() or '\x00' in path:
        return None
    result = _file_result(row.get('content'))
    if result is None:
        return None
    if name in _READ:
        if any(args.get(k) is not None for k in _SLICE):
            return None
        partial = ('truncated', 'truncated_lines', 'next_offset', 'has_more', 'partial', 'dedup', 'is_binary')
        if result.get('content_returned') is False or any(result.get(k) or row.get(k) for k in partial):
            return None
    if name in _WRITE and (args.get('append') or args.get('mode') in ('append', 'a')):
        return None
    path = posixpath.normpath(path.replace('\\', '/'))
    return path.casefold() if re.match(r'^(?:[A-Za-z]:/|//)', path) else path


def _label(text):
    return re.sub(r'[^\w.+-]', '_', text[:80])


def plan(store, scope, rows, window, *, tail_budget_tokens=16000) -> Plan:
    """Read-only. Pending wins over supersession, which wins over distance."""
    protected = tools.compute_protected_tool_tags(rows, tail_budget_tokens=tail_budget_tokens)
    if not any(r['role'] == 'tool' and r['_tag'] not in protected for r in rows):
        return Plan()
    active = dict(store.db.execute('''SELECT tag_number,db_message_id FROM tags
        WHERE scope_key=? AND role='tool' AND status='active' AND tag_number BETWEEN ? AND ?
        AND NOT EXISTS (SELECT 1 FROM archived_tool_blobs b WHERE b.db_message_id=tags.db_message_id)''',
        (scope, rows[0]['_tag'], rows[-1]['_tag'])))
    if not active:
        return Plan()
    sid = store.meta(scope)['session_id']
    pending = tools._queued_reduce_tags(store, scope)
    calls = _calls(rows)
    drops, covered = [], set()
    turns = after = 0
    for row in reversed(rows):
        tag, cost = row['_tag'], row['_cost']
        far = turns >= 3 or (window > 0 and after * 4 >= window)
        if not far:
            turns += _real_turn(store, sid, row)
        if not row.get('syntheticHead'):
            after += max(0, cost)
        if row['role'] != 'tool' or active.pop(tag, None) != row['_db_id']:
            continue
        mid = row['_db_id']
        call_name, args = calls.get(tag, (None, None))
        name = str(row.get('name') or row.get('tool_name') or call_name or 'tool')
        kind = name.lower()
        path = _file(row, kind, args) if not call_name or kind == str(call_name).lower() else None
        superseded = path in covered
        # Protected full results can supersede older rows, but pending stubs cannot.
        if path and kind in _FULL and (tag not in pending or tag in protected):
            covered.add(path)
        if tag in protected or (mid < 0 and store.backend is not None):
            continue
        if tag in pending:
            reason, text = 'pending', stub(tag)
        elif kind in tools.HOUSEKEEPING_RECLAIM_TOOLS:
            continue
        elif superseded and cost > 300:
            reason = 'superseded'
            label = f'{_label(name)} {_label(posixpath.basename(path))}'
        elif far and cost >= 500:
            reason = 'auto-reduced'
            label = f'{_label(name)}, ~{cost} tok'
        else:
            continue
        if reason != 'pending':
            text = f'[{reason} §{tag}§ ({label}); ctx_expand(tag={tag}, verbose=true)]'
        saving = cost - tokens(text)
        body = row.get('content')
        if saving > 0 and ((isinstance(body, str) and len(body) > len(text)) or len(dump(body)) > len(text)):
            drops.append(Drop(tag, mid, name, reason, text, saving))
    return Plan(reversed(drops))


def apply(store, scope, rows, window, now, *, tail_budget_tokens=16000):
    """Archive originals, not a possibly sanitized rendering. No nested commits."""
    stubs = []
    drops = plan(store, scope, rows, window, tail_budget_tokens=tail_budget_tokens)
    if not drops:
        return stubs
    sid = store.meta(scope)['session_id']
    for drop in drops:
        if drop.reason == 'pending':
            continue
        try:
            raw = dump(store.body(sid, drop.mid).get('content'))
        except LookupError:
            continue
        if len(raw) <= len(drop.text):
            continue
        changed = store.db.execute('''UPDATE tags SET status='stub', token_count=?
            WHERE scope_key=? AND session_id=? AND tag_number=? AND db_message_id=?
            AND role='tool' AND status='active' ''', (tokens(drop.text), scope, sid, drop.tag, drop.mid))
        if changed.rowcount:
            store.db.execute('INSERT INTO archived_tool_blobs VALUES(?,?,?,?,?,?)',
                             (drop.mid, sid, drop.tag, drop.name, raw, now))
            stubs.append((drop.mid, drop.text))
    return stubs


def _staged_cut(store, scope, rows, candidate):
    """Largest complete staged prefix ending exactly before a retained user."""
    floor = store.meta(scope)['materialized_up_to_tag']
    top = rows[candidate - 1]['_tag']
    ends = {row['_tag']: i for i, row in enumerate(rows[:candidate], 1)}
    covered = safe = 0
    for start, end in store.db.execute('''SELECT start_tag,end_tag FROM compartments
            WHERE scope_key=? AND status='staged' AND end_tag>? AND end_tag<=? ORDER BY start_tag''',
            (scope, floor, top)):
        if covered == candidate or start != rows[covered]['_tag'] or ends.get(end, 0) <= covered:
            break
        covered = ends[end]
        if rows[covered]['role'] == 'user':
            safe = covered
    return safe


def choose_cut(store, scope, rows, candidate, window, current_tokens, threshold, emergency,
               *, tail_budget_tokens=16000, force=False) -> int:
    """Shrink an automatic cut; never move it beyond the caller's durable prefix."""
    candidate = safe_cut_index(rows, candidate)
    if force or not candidate or current_tokens is None:
        return candidate
    used = current_tokens
    pressure = used / max(1, window)
    if pressure < threshold or pressure >= emergency:
        return candidate
    drops = plan(store, scope, rows, window, tail_budget_tokens=tail_budget_tokens)
    if drops and used - drops.tokens <= window * threshold * POST_DROP_TARGET_RATIO:
        return 0
    if pressure >= .88:
        return candidate
    staged = _staged_cut(store, scope, rows, candidate)
    if staged == candidate:
        return candidate  # No unstaged suffix; waiting cannot enlarge this cut.
    if staged:
        # Do not subtract a reclaimed tool twice when its entire turn is archived.
        head = sum(r['_cost'] for r in rows[:staged])
        tail = sum(d.tokens for d in drops if d.tag > rows[staged - 1]['_tag'])
        if used - head - tail < window * threshold * .92:
            return staged
    # Non-emergency automatic passes wait for sufficient staged coverage rather
    # than invoking synchronous extraction on an unstaged suffix.
    return 0
