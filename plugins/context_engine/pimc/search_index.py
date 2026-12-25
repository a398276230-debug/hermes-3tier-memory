"""Background vector pass; synchronous lexical repair is explicit-search only."""
from .chapter_chunks import index_chunks
from .embeddings import pack
from .search_text import _text, chapter_text
from .store import words
from .usage import call_encode_batch

_MESSAGES = '''SELECT t.*,b.raw_content FROM tags t JOIN session_meta m
    ON t.scope_key=m.scope_key AND t.session_id=m.session_id LEFT JOIN archived_tool_blobs b
    ON b.db_message_id=t.db_message_id AND b.session_id=t.session_id AND b.tag_number=t.tag_number'''


def repair_fts(store, scope):
    """Legacy databases can lack message FTS entries, including tool-only turns."""
    db = store.db
    with store.lock:
        rows = db.execute(_MESSAGES + ''' LEFT JOIN messages_fts f ON f.rowid=t.db_message_id
            WHERE t.scope_key=? AND (f.rowid IS NULL OR (t.role='assistant' AND f.terms=''))''',
            (scope,)).fetchall()
    for row in rows:
        with store.lock:
            text = _text(store, row)
        if not text:
            continue
        terms = ' '.join(words(text))
        with store.lock, db:
            db.execute('''INSERT OR REPLACE INTO messages_fts(rowid,terms)
                SELECT db_message_id,? FROM tags WHERE scope_key=? AND db_message_id=? AND tag_number=?''',
                (terms, scope, row['db_message_id'], row['tag_number']))


def _missing(store, scope, project, limit):
    db = store.db
    with store.lock:
        chapters = db.execute('''SELECT id,title,p1,facts FROM compartments WHERE scope_key=?
            AND status='materialized' AND p1_embedding IS NULL ORDER BY id DESC LIMIT ?''',
            (scope, limit)).fetchall()
        chunks = db.execute('''SELECT k.id,k.content FROM chapter_chunks k JOIN compartments c
            ON c.id=k.compartment_id AND k.scope_key=c.scope_key AND c.status='materialized'
            WHERE k.scope_key=? AND k.embedding IS NULL ORDER BY k.id DESC LIMIT ?''', (scope, limit)).fetchall()
        memories = db.execute('''SELECT id,content FROM memories WHERE scope_key=? AND status='active'
            AND embedding IS NULL ORDER BY importance DESC LIMIT ?''', (project, limit)).fetchall() if project else []
        messages = db.execute(_MESSAGES + ''' LEFT JOIN message_vectors v ON v.row_id=t.db_message_id
            WHERE t.scope_key=? AND v.row_id IS NULL ORDER BY tag_number DESC LIMIT ?''', (scope, limit)).fetchall()
    for row in chapters:
        yield 'chapter', row, chapter_text(row)
    for row in chunks:
        yield 'chapter_chunk', row, row['content']
    for row in memories:
        yield 'memory', row, row['content']
    for row in messages:
        with store.lock:
            text = _text(store, row)
        if text:
            yield 'message', row, text


def _save(db, scope, project, source, row, vector, fingerprint):
    data = pack(vector), fingerprint
    if source == 'memory':
        db.execute('''UPDATE memories SET embedding=?,model_fingerprint=? WHERE id=? AND scope_key=?
            AND status='active' AND content=? AND embedding IS NULL''', (*data, row['id'], project, row['content']))
    elif source == 'chapter':
        db.execute('''UPDATE compartments SET p1_embedding=?,model_fingerprint=? WHERE id=? AND scope_key=?
            AND status='materialized' AND title IS ? AND p1 IS ? AND facts IS ? AND p1_embedding IS NULL''',
            (*data, row['id'], scope, row['title'], row['p1'], row['facts']))
    elif source == 'chapter_chunk':
        db.execute('''UPDATE chapter_chunks SET embedding=?,model_fingerprint=? WHERE id=? AND scope_key=?
            AND content=? AND embedding IS NULL''', (*data, row['id'], scope, row['content']))
    else:
        db.execute('''INSERT OR IGNORE INTO message_vectors SELECT db_message_id,?,? FROM tags
            WHERE db_message_id=? AND scope_key=? AND tag_number=? AND session_id=?''',
            (*data, row['db_message_id'], scope, row['tag_number'], row['session_id']))


def index_vectors(store, scope, project=None):
    model = store.embeddings
    index_chunks(store, scope)
    if model.backend == 'disabled':
        return
    limit = 256 if model.backend == 'local-hash-fallback' else 64
    work = list(_missing(store, scope, project, limit))
    for offset in range(0, len(work), 64):
        if store.embeddings is not model:
            return
        batch = work[offset:offset + 64]
        vectors = call_encode_batch(
            model, [text for _, _, text in batch], source='index', scope_key=scope, project=project,
        )
        if len(vectors) != len(batch):
            return
        with store.lock, store.db:
            for (source, row, _), vector in zip(batch, vectors):
                if vector:
                    _save(store.db, scope, project, source, row, vector, model.embedding_model_id)
