"""Materialized chapter windows. The store estimates one token per three UTF-8 bytes."""
from bisect import bisect_right

from .search_text import clean
from .store import words

_WIDTH = 512 * 3
_STEP = (512 - 64) * 3
_COUNT = 16
_MAX_BYTES = _WIDTH + (_COUNT - 1) * _STEP


def windows(messages):
    """Yield (first tag, last tag, text) without splitting a UTF-8 code point."""
    data = bytearray()
    ends, tags = [], []
    for tag, text in messages:
        if not text:
            continue
        if data:
            data.extend(b'\n')
        data.extend(text[:_MAX_BYTES].encode('utf-8', 'replace'))
        ends.append(len(data))
        tags.append(tag)
        if len(data) >= _MAX_BYTES:
            break
    for start in range(0, min(len(data), _STEP * _COUNT), _STEP):
        stop = min(start + _WIDTH, len(data))
        text = data[start:stop].decode('utf-8', 'ignore').strip()
        if text:
            yield tags[bisect_right(ends, start)], tags[bisect_right(ends, stop - 1)], text
        if stop == len(data):
            break


def _dialogue(store, chapter):
    with store.lock:
        rows = store.db.execute('''SELECT tag_number, db_message_id FROM tags
            WHERE scope_key=? AND session_id=? AND tag_number BETWEEN ? AND ?
              AND role IN ('user','assistant') ORDER BY tag_number''',
            (chapter['scope_key'], chapter['session_id'], chapter['start_tag'], chapter['end_tag'])).fetchall()
    for tag, mid in rows:
        with store.lock:
            message = store.body(chapter['session_id'], mid)
        if message.get('role') in ('user', 'assistant'):
            yield tag, clean(message.get('content'))


_CHAPTER = '''SELECT c.id,c.scope_key,c.start_tag,c.end_tag,c.created_at,c.start_db_id,c.end_db_id,
                     m.session_id,coalesce(m.channel_key,'') channel
              FROM compartments c JOIN session_meta m USING(scope_key)
              WHERE c.status='materialized' AND c.scope_key=? AND NOT EXISTS
              (SELECT 1 FROM chapter_chunks k WHERE k.compartment_id=c.id)'''


def index_chunks(store, scope, *, authorized=None):
    """Publish a complete set in one transaction, or retry later if the body is unavailable."""
    with store.lock:
        chapters = store.db.execute(_CHAPTER + ' ORDER BY c.id DESC', (scope,)).fetchall()
    for chapter in chapters:
        if authorized is not None:
            with store.lock:
                if not authorized(scope):
                    return
        try:
            pieces = [(lo, hi, text, ' '.join(words(text)))
                      for lo, hi, text in windows(_dialogue(store, chapter))]
        except LookupError:
            continue
        if not pieces:
            continue
        db, cid = store.db, chapter['id']
        with store.lock, db:
            # Recompaction can delete/reuse the rowid while we are reading state.db.
            if not db.in_transaction:
                db.execute('BEGIN IMMEDIATE')
            if authorized is not None and not authorized(scope):
                return
            if db.execute(_CHAPTER + ' AND c.id=?', (scope, cid)).fetchone() != chapter:
                continue
            for i, (lo, hi, text, terms) in enumerate(pieces):
                cur = db.execute('''INSERT INTO chapter_chunks
                    (compartment_id,scope_key,channel_key,chunk_index,start_tag,end_tag,content,created_at)
                    VALUES(?,?,?,?,?,?,?,coalesce(?,unixepoch()))''',
                    (cid, scope, chapter['channel'], i, lo, hi, text, chapter['created_at']))
                db.execute('INSERT INTO chapter_chunks_fts(rowid,terms) VALUES(?,?)', (cur.lastrowid, terms))
