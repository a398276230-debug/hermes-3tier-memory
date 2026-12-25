"""Shared ACL, date/range predicates and reciprocal-rank fusion for search and hints."""
from collections import Counter
from datetime import date, timedelta, datetime
import math
from operator import mul
import re
from time import monotonic, time

from .store import words

# Re-evaluate the ACL on every query, including final row hydration. Neither a cached
# hit, the denormalized chunk channel, nor a caller-supplied project grants access.
_SCOPES = '''(SELECT :scope UNION ALL
    SELECT peer.scope_key FROM session_meta here JOIN session_meta peer
    ON peer.channel_key=here.channel_key AND peer.authorized_project=here.authorized_project
    WHERE here.scope_key=:scope AND here.authorized_project=:project AND trim(:project)<>''
      AND trim(here.channel_key)<>'' AND peer.scope_key<>:scope)'''


def _timestamp(value, upper=False):
    if value is None:
        return None
    if isinstance(value, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', value.strip()):
        day = date.fromisoformat(value.strip())
        if upper:
            day += timedelta(days=1)
        stamp = datetime.combine(day, datetime.min.time()).timestamp()
        return math.nextafter(stamp, -math.inf) if upper else stamp
    if isinstance(value, bool):
        raise ValueError('expected YYYY-MM-DD or Unix seconds')
    stamp = float(value)
    if not math.isfinite(stamp):
        raise ValueError('expected finite Unix seconds')
    return stamp


def bounds(since, until, from_tag, to_tag):
    try:
        return dict(since=_timestamp(since), until=_timestamp(until, True), lo=from_tag, hi=to_tag)
    except (OverflowError, OSError, ValueError, TypeError):
        raise ValueError('expected YYYY-MM-DD or Unix seconds') from None


class Source:
    def __init__(self, kind, table, fts, where, params, *, key='t.id', start=None, end=None,
                 first='t.created_at', last='t.created_at', embedding='t.embedding'):
        self.kind, self.table, self.fts, self.key = kind, table, fts, key
        self.embedding, self.params = embedding, params
        predicates = [where]
        for name, field, op in [('since', last, '>='), ('until', first, '<='),
                                ('lo', end, '>='), ('hi', start, '<=')]:
            if field and params.get(name) is not None:
                predicates.append(f'{field}{op}:{name}')
        self.where = ' AND '.join(predicates)

    def select(self, db, fields, *, join='', suffix='', **extra):
        return db.execute(f'SELECT {fields} FROM {self.table} {join} WHERE {self.where} {suffix}',
                          self.params | extra)

    def row(self, db, ident, fields, join=''):
        return self.select(db, fields, join=join, suffix=f'AND {self.key}=:ident', ident=ident).fetchone()


def sources_for(scope, project, allowed, dates, *, note_scope=None, probe=False):
    params = dict(dates, scope=scope, project=project, note_scope=note_scope, now=time())
    if project and 'memory' in allowed:
        yield Source('memory', 'memories t', 'memories_fts', '''t.scope_key=:project AND t.status='active'
            AND (t.expires_at IS NULL OR t.expires_at>:now) AND NOT EXISTS
            (SELECT 1 FROM session_meta WHERE scope_key=:scope AND authorized_project IS NOT NULL
             AND authorized_project<>:project)''', params)
    if note_scope and 'note' in allowed:
        yield Source('note', 'notes t', None, "t.scope_key=:note_scope AND t.status='active'", params)
    visible = '' if not probe else ''' AND c.start_tag>=m.history_floor_tag
        AND (c.scope_key<>:scope OR c.end_tag<m.view_floor_tag)'''
    chapter = f"c.scope_key IN {_SCOPES} AND c.status='materialized'" + visible
    if 'chapter' in allowed:
        yield Source('chapter', 'compartments c JOIN session_meta m USING(scope_key)', 'compartments_fts',
                     chapter, params, key='c.id', start='c.start_tag', end='c.end_tag',
                     first='coalesce(c.start_ts,c.created_at)', last='coalesce(c.end_ts,c.start_ts,c.created_at)',
                     embedding='c.p1_embedding')
    if 'chapter_chunk' in allowed:
        yield Source('chapter_chunk', '''chapter_chunks t JOIN compartments c
            ON t.compartment_id=c.id AND c.scope_key=t.scope_key JOIN session_meta m ON m.scope_key=c.scope_key''',
            'chapter_chunks_fts', chapter + ''' AND t.channel_key=coalesce(m.channel_key,'')
            AND t.start_tag>=c.start_tag AND t.end_tag<=c.end_tag''', params,
            start='t.start_tag', end='t.end_tag', first='coalesce(c.start_ts,t.created_at)',
            last='coalesce(c.end_ts,c.start_ts,t.created_at)')
    if 'message' in allowed:
        yield Source('message', '''tags t JOIN session_meta m
            ON t.scope_key=m.scope_key AND t.session_id=m.session_id''', 'messages_fts',
            f't.scope_key IN {_SCOPES}', params, key='t.db_message_id', start='t.tag_number',
            end='t.tag_number', embedding='v.embedding')


def _lexical(db, src, phrase, limit):
    fts = src.fts
    rows = src.select(db, f'{src.key},rank', join=f'JOIN {fts} f ON f.rowid={src.key}',
                      suffix=f'AND {fts} MATCH :phrase ORDER BY rank LIMIT :n', phrase=phrase, n=limit)
    return [(rank, src.kind, key) for key, rank in rows]


def _similar(db, src, vector, fingerprint, deadline):
    join = 'JOIN message_vectors v ON v.row_id=t.db_message_id' if src.kind == 'message' else ''
    alias = src.embedding[0]
    order = 't.tag_number' if join else src.key
    rows = src.select(db, f'{src.key},{src.embedding}', join=join,
                      suffix=f'''AND {alias}.model_fingerprint=:fp ORDER BY {order} DESC LIMIT :n''',
                      fp=fingerprint, n=160 if deadline else 2000)
    for key, blob in rows:
        if deadline and monotonic() >= deadline:
            break
        if blob and len(blob) == len(vector) * 4:
            score = sum(map(mul, vector, memoryview(blob).cast('f')))
            if score > 0 and math.isfinite(score):
                yield (src.kind, key), score


def rank(db, sources, terms, model, vector, *, deadline=None):
    parts = [f'"{term}"' for term in terms]
    lexical, strict, similarity = [], [], {}
    for src in sources.values():
        if src.kind == 'note':
            for key, content in src.select(db, 't.id,t.content', suffix='ORDER BY updated_at DESC LIMIT 100'):
                overlap = len(set(terms).intersection(words(content)))
                if overlap:
                    lexical.append((-overlap, 'note', key))
        elif parts:
            lexical.extend(_lexical(db, src, ' OR '.join(parts), 40 if deadline else 100))
            if 2 <= len(parts) <= 8:
                strict.extend(_lexical(db, src, ' AND '.join(parts), 20 if deadline else 50))
    if vector:
        for src in sources.values():
            if src.fts:
                similarity.update(_similar(db, src, vector, model.embedding_model_id, deadline))
    scores = Counter()
    for ranking, weight, k in ((lexical, 1, 60), (strict, .5, 30)):
        for pos, (_, kind, ident) in enumerate(sorted(ranking)[:100], 1):
            scores[kind, ident] += weight / (k + pos)
    # Hash collisions alone are not evidence of a semantic match.
    ranked = sorted(similarity, key=similarity.get, reverse=True)
    for pos, key in enumerate(ranked[:100], 1):
        if model.backend != 'local-hash-fallback' or key in scores:
            scores[key] += 1 / (60 + pos)
    return scores, similarity
