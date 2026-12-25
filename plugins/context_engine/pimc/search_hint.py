"""Read-only Slot 4 probe. No indexing, state.db reads, model initialization or HTTP."""
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
from html import escape, unescape
import re
import sqlite3
from threading import Event, Lock, Thread
from time import monotonic

from .facts import unsafe_fact
from .search_rank import rank, sources_for
from .search_text import clean, chapter_text, query_terms, snippet
from .store import tokens, words
from .usage import call_encode

_CONFIRM = re.compile(r'(?:[\W_]|ok(?:ay)?|yes|sure|thanks?|go ahead|please|continue|proceed|好的?|继续|收到|明白|谢谢)+', re.I)
_P1 = re.compile(r'(?m)^(?:##\s*)?§(\d+)§\s*[-–]\s*§(\d+)§(?:\s+P1\b|[^\n]*[\[(]P1[\])]\s*$)')
_HEADER = '<ctx-search-hint>\nOff-desk archive matches (call ctx_expand or ctx_search if relevant):\n'
_TAIL = '</ctx-search-hint>'
_INFERENCE = Lock()


def frozen_ids(text):
    return {int(n) for n in re.findall(r'(?m)^\s*(?:[-*]\s*)?#([0-9]{1,19}):', text or '')}


def _key(model, scope, project, query):
    return model.embedding_model_id, scope, project, sha256(query.encode()).digest()


def remember_query(store, model, scope, project, query, vector):
    if model.backend != 'openai-compatible':
        return
    with store.lock:
        cache = vars(store).setdefault('_search_queries', OrderedDict())
        cache[_key(model, scope, project, query)] = tuple(vector)
        if len(cache) > 32:
            cache.popitem(last=False)


def _local_vector(store, model, scope, project, query, deadline):
    if model.backend == 'openai-compatible':
        return getattr(store, '_search_queries', {}).get(_key(model, scope, project, query), ())
    if model.backend == 'local-hash-fallback':
        return call_encode(model, query, source='search_hint', scope_key=scope, project=project)
    if model.backend != 'local-onnx' or getattr(model, '_local', None) is None:
        return ()
    # No unbounded queue or waiting for a previous timed-out native call. Only a
    # resident ONNX model runs here; this worker never accesses a store or SQLite.
    if not _INFERENCE.acquire(False):
        return ()
    done, result = Event(), []

    def encode():
        try:
            result.extend(call_encode(model, query, source='search_hint', scope_key=scope, project=project))
        except Exception:
            pass  # lexical only
        finally:
            _INFERENCE.release()
            done.set()

    try:
        Thread(target=encode, daemon=True, name='pimc-hint-onnx').start()
    except RuntimeError:
        _INFERENCE.release()
        return ()
    return result if done.wait(max(0, min(.035, deadline - monotonic()))) else ()


@contextmanager
def _read(store, deadline):
    if not store.lock.acquire(False):
        raise TimeoutError
    try:
        db = store.db
        if db.in_transaction or monotonic() >= deadline:
            raise TimeoutError
        timeout = db.execute('PRAGMA busy_timeout').fetchone()[0]
        db.execute('PRAGMA busy_timeout=0')
        try:
            db.set_progress_handler(lambda: int(monotonic() >= deadline), 500)
            yield db
        finally:
            db.set_progress_handler(None, 0)
            db.execute(f'PRAGMA busy_timeout={timeout}')
    finally:
        store.lock.release()


def _candidate(db, src, ident, scope, pinned, p1):
    if src.kind == 'memory':
        if ident in pinned:
            return
        row = src.row(db, ident, 't.category,t.content,t.source_chapter_id')
        if row:
            return ('memory', ident), f'memory #{ident} · {row[0][:32]}', row[1], row[2]
        return
    fields = '''c.scope_key,c.id,c.start_tag,c.end_tag,c.title,coalesce(c.start_ts,c.created_at) ts,'''
    row = src.row(db, ident, fields + ('c.p1,c.facts' if src.kind == 'chapter' else 't.content'))
    if not row:
        return
    lo, hi = row['start_tag'], row['end_tag']
    if row['scope_key'] == scope and (lo, hi) in p1:
        return
    title = (row['title'] or '')[:40]
    when = datetime.fromtimestamp(row['ts']).date() if row['ts'] is not None else ''
    label = f"chapter §{lo}§-§{hi}§ · #C{row['id']} · {when} · {title}"
    text = chapter_text(row) if src.kind == 'chapter' else row['content']
    return ('chapter', row['id']), label, text, None


def _format(db, selected, scores, semantic, terms, scope, pinned, p1, desktop, deadline):
    lines, seen = [], set()
    for (kind, ident), _ in scores.most_common():
        if monotonic() >= deadline:
            break
        hit = _candidate(db, selected[kind], ident, scope, pinned, p1)
        if not hit:
            continue
        key, label, body, parent = hit
        if key in seen or not body or unsafe_fact(label + ' ' + body):
            continue
        if parent and p1:
            origin = db.execute('SELECT start_tag,end_tag FROM compartments WHERE id=? AND scope_key=?',
                                (parent, scope)).fetchone()
            if origin and tuple(origin) in p1:
                continue
        if semantic.get((kind, ident), 0) < .48 and len(set(terms).intersection(words(body))) < 2:
            continue
        text = snippet(body, terms, 172)
        folded = text.casefold()
        if not text or folded in desktop or folded in seen:
            continue
        label = ' '.join(label.split())
        line = f'- [{escape(label)}] {escape(text)}\n'
        if tokens(_HEADER + ''.join(lines) + line + _TAIL) > 500:
            continue
        lines.append(line)
        seen.update((key, folded))
        if len(lines) == 4:
            break
    return _HEADER + ''.join(lines) + _TAIL if lines else ''


def hint(store, scope, project, query, frozen_memory, frozen_history):
    deadline = monotonic() + .068  # leave margin for cleanup and scheduler jitter
    try:
        q = clean(query)[:1024]
        if len(q) < 8 or q.startswith('/') or _CONFIRM.fullmatch(q) or unsafe_fact(q):
            return ''
        terms = query_terms(q, probe=True)
        model = store.embeddings
        vector = _local_vector(store, model, scope, project, q, deadline)
        if not vector and len(terms) < 2:
            return ''
        pinned = frozen_ids(frozen_memory)
        p1 = {(int(lo), int(hi)) for lo, hi in _P1.findall(frozen_history or '')}
        desktop = ' '.join(unescape((frozen_memory or '') + '\n' + (frozen_history or '')).casefold().split())
        kinds = {'memory', 'chapter', 'chapter_chunk'}
        selected = {src.kind: src for src in sources_for(scope, project, kinds, {}, probe=True)}
        with _read(store, deadline) as db:
            scores, similarities = rank(db, selected, terms, model, vector, deadline=deadline)
            semantic = similarities if model.backend == 'local-onnx' else {}
            return _format(db, selected, scores, semantic, terms, scope, pinned, p1, desktop, deadline)
    except (TimeoutError, sqlite3.Error, ValueError, OverflowError, OSError, UnicodeError):
        return ''
