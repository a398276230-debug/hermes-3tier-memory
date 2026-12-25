"""Public hybrid search. Only explicit search may repair indexes or call a remote model."""
import re

from .search_hint import hint, remember_query, frozen_ids
from .search_index import index_vectors, repair_fts
from .search_rank import bounds, rank, sources_for
from .search_text import _text, chapter_text, message_text, query_terms as _query_terms, snippet
from .usage import call_encode

__all__ = ['index_vectors', 'search', 'hint', 'message_text', 'chapter_text']
_DEFAULT = {'chapter', 'chapter_chunk', 'message', 'memory', 'note'}


def _direct(db, sources, match, scope):
    memory, tag = match.groups()
    number = (memory or tag).lstrip('0')
    if not number or len(number) > 19 or int(number) >= 1 << 63:
        return []
    kind = 'memory' if memory else 'message'
    if kind not in sources:
        return []
    src = sources[kind]
    suffix = 'AND t.id=:number' if memory else '''AND t.tag_number=:number
        ORDER BY (t.scope_key=:scope) DESC,t.db_message_id LIMIT 100'''
    return [((kind, row[0]), 1.) for row in src.select(db, src.key, suffix=suffix, number=int(number))]


def _item(store, src, ident, terms):
    db, kind = store.db, src.kind
    if kind == 'memory':
        row = src.row(db, ident, 't.id,t.category,t.content')
    elif kind == 'note':
        row = src.row(db, ident, 't.id,t.content,t.updated_at')
    elif kind == 'chapter':
        row = src.row(db, ident, 'c.id chapter_id,c.title,c.p1,c.start_tag,c.end_tag,c.scope_key,c.facts')
        if row:
            item = dict(row)
            item.pop('facts')
            item['content'] = snippet(chapter_text(row), terms, 500)
            return item
    elif kind == 'chapter_chunk':
        row = src.row(db, ident, '''t.id chunk_id,c.id chapter_id,c.title,t.start_tag,t.end_tag,
                     t.content,t.scope_key''')
    else:
        row = src.row(db, ident, '''t.*,b.raw_content,(SELECT id FROM compartments c
            WHERE c.scope_key=t.scope_key AND c.status='materialized'
            AND t.tag_number BETWEEN c.start_tag AND c.end_tag LIMIT 1) chapter_id''',
            '''LEFT JOIN archived_tool_blobs b ON b.db_message_id=t.db_message_id
               AND b.session_id=t.session_id AND b.tag_number=t.tag_number''')
        if row:
            return dict(tag=row['tag_number'], scope_key=row['scope_key'], role=row['role'],
                        content=snippet(_text(store, row), terms, 500), chapter_id=row['chapter_id'],
                        status=row['status'])
    return dict(row) if row else None


def _results(store, scope, sources, ranking, terms, limit, include_visible, direct, allowed):
    meta = store.meta(scope)
    served = bool(meta and meta['last_served_at'] is not None)
    frozen = frozen_ids(meta['frozen_memory']) if served else set()
    archive, visible, chapters = [], [], set()
    for (kind, ident), score in ranking:
        item = _item(store, sources[kind], ident, terms)
        if item is None:
            continue
        on_desk = kind == 'memory' and ident in frozen
        if kind == 'message':
            active = item.pop('status') == 'active'
            on_desk = served and item['scope_key'] == scope and active and item['tag'] >= meta['view_floor_tag']
            if item['chapter_id'] is None:
                item.pop('chapter_id')
        if kind in ('chapter', 'chapter_chunk'):
            # Overlapping windows must not spend the whole result budget on one chapter.
            if item['chapter_id'] in chapters:
                continue
            chapters.add(item['chapter_id'])
            if kind == 'chapter_chunk' and 'chapter_chunk' not in allowed:
                kind = 'chapter'
        if item.get('scope_key') == scope:
            item.pop('scope_key')
        entry = dict(item, source=kind, score=score)
        if on_desk and not include_visible:
            entry['already_visible'] = True
            if not direct:
                visible.append(entry)
                continue
        archive.append(entry)
        if len(archive) == limit:
            break
    return archive or visible[:limit]


def search(store, scope, project, query, limit, *, note_scope=None, sources=None, from_tag=None,
           to_tag=None, include_visible=False, since=None, until=None):
    """ISO date bounds include the full local day. Numeric bounds are inclusive Unix seconds."""
    limit = min(100, int(limit))
    dates = bounds(since, until, from_tag, to_tag)
    if limit < 1 or (dates['since'] is not None and dates['until'] is not None and dates['since'] > dates['until']):
        return []
    direct = re.fullmatch(r'#([0-9]+)|§([0-9]+)§', query.strip())
    terms = [] if direct else _query_terms(query)
    if not direct and not terms:
        return []
    allowed = set(sources or _DEFAULT)
    kinds = allowed | ({'chapter_chunk'} if 'chapter' in allowed else set())
    selected = {s.kind: s for s in sources_for(scope, project, kinds, dates, note_scope=note_scope)}
    if not selected:
        return []
    model = store.embeddings
    if not direct:
        if 'message' in selected:
            repair_fts(store, scope)
        if model.backend == 'local-hash-fallback':
            index_vectors(store, scope, project)
        vector = (
            call_encode(model, query, source='search', scope_key=scope, project=project)
            if model.backend != 'disabled' and set(selected) != {'note'} else []
        )
        if vector:
            remember_query(store, model, scope, project, query, vector)
    with store.lock:
        if direct:
            ranking = _direct(store.db, selected, direct, scope)
        else:
            scores, _ = rank(store.db, selected, terms, model, vector)
            ranking = scores.most_common()
        return _results(store, scope, selected, ranking, terms, limit, include_visible, direct, allowed)
