"""One explicit retrieval is one topic observation, not N votes from an N-hit search."""
import logging
import re
import sqlite3

from .dream_plan import allowed, shared
from .facts import unsafe_fact
from .store import MARK


def _chapter(db, scope, project, result, query, target):
    if query is not None:
        item = next((r for r in result if r.get('chapter_id') and not r.get('already_visible')), None)
        if not item or re.fullmatch(rf'#[0-9]+|{MARK}[0-9]+{MARK}', query.strip()):
            return None
        predicate = 'c.id=?'
        params = (item['chapter_id'],)
    else:
        # Use only a returned tag, not the requested range or a truncation marker.
        tag = next((r.get('tag') for r in result if not r.get('already_visible') and not r.get('truncated')), None)
        if type(tag) is not int:
            return None
        predicate = 'c.scope_key=? AND ? BETWEEN c.start_tag AND c.end_tag'
        params = (target, tag)
    return db.execute(f'''SELECT c.id,c.scope_key,c.title FROM compartments c
        JOIN session_meta peer ON peer.scope_key=c.scope_key JOIN session_meta here ON here.scope_key=?
        WHERE here.authorized_project=? AND peer.authorized_project=here.authorized_project
        AND (here.scope_key=peer.scope_key OR (here.channel_key<>'' AND here.channel_key=peer.channel_key))
        AND c.status='materialized' AND coalesce(c.is_fallback,0)=0 AND {predicate} LIMIT 1''',
        (scope, project, *params)).fetchone()


def record(engine, result, *, query=None, target=None):
    if not result or engine.dreamer.cfg.get('enabled') is False:
        return
    store, project = engine.store, engine.project
    try:
        with store.lock:
            db = store.db
            if db.in_transaction or not project:
                return
            with db:
                db.execute('BEGIN IMMEDIATE')
                row = _chapter(db, engine.scope, project, result, query, target)
                if not row:
                    return
                topic = ' '.join((query if query is not None else row['title'] or '').split())
                if not (3 <= len(topic) <= 512) or unsafe_fact(topic):
                    return
                if not allowed(shared(project, (row['scope_key'],)), 'fact', topic):
                    return
                db.execute('''INSERT INTO primer_events(project_key,compartment_id,query,created_at)
                    VALUES(?,?,?,?) ON CONFLICT(project_key,compartment_id,query)
                    DO UPDATE SET created_at=excluded.created_at''', (project, row['id'], topic, engine.clock()))
                db.execute('''DELETE FROM primer_events WHERE id IN (SELECT id FROM primer_events
                    WHERE project_key=? ORDER BY created_at DESC,id DESC LIMIT -1 OFFSET 512)''', (project,))
    except sqlite3.Error:
        logging.getLogger(__name__).warning('PiMC skipped retrieval observation; archive result unaffected')
