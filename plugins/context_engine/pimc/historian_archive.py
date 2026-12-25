"""Chapter writes and original-message recovery; no remote calls or commits here."""
import time

from . import facts
from .historian_batch import Batch, _LIMITS
from .historian_transcript import _chunks, _extract, expand_tools
from .store import dump, words


def _index(db, cid, summary):
    texts = [v if isinstance(v, str) else v['content'] for v in summary['facts']]
    terms = words('\n'.join([summary['title'], summary['p1'], *texts]))
    db.execute('INSERT INTO compartments_fts(rowid,terms) VALUES(?,?)', (cid, ' '.join(terms)))


def _write(db, scope, chunk, summary, *, fallback=False, status='staged', replace_id=None):
    first, last = chunk[0], chunk[-1]
    values = (last['_tag'], first['_db_id'], last['_db_id'], first['_created_at'], last['_created_at'],
              *(summary[k] for k in _LIMITS), summary['importance'], dump(summary['facts']))
    if replace_id is None:
        cid = db.execute('''INSERT INTO compartments(scope_key,start_tag,end_tag,start_db_id,end_db_id,
            start_ts,end_ts,title,p1,p2,p3,p4,importance,facts,is_fallback,status,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (scope, first['_tag'], *values, int(bool(fallback)), status, time.time())).lastrowid
    else:
        cid = replace_id
        db.execute('''UPDATE compartments SET end_tag=?,start_db_id=?,end_db_id=?,start_ts=?,end_ts=?,
            title=?,p1=?,p2=?,p3=?,p4=?,importance=?,facts=?,is_fallback=0,facts_promoted_at=NULL,
            p1_embedding=NULL,model_fingerprint=NULL WHERE id=? AND scope_key=?''', (*values, cid, scope))
        db.execute('DELETE FROM compartments_fts WHERE rowid=?', (cid,))
        db.execute('DELETE FROM chapter_chunks WHERE compartment_id=?', (cid,))
    _index(db, cid, summary)
    return cid


def original_rows(store, scope, lo, hi):
    from . import tools
    tags = store.db.execute('''SELECT tag_number,token_count,db_message_id,created_at FROM tags
        WHERE scope_key=? AND tag_number BETWEEN ? AND ? ORDER BY tag_number''', (scope, lo, hi)).fetchall()
    if not tags or tags[0][0] != lo or tags[-1][0] != hi:
        raise LookupError('incomplete archive')
    rows = []
    for tag, cost, mid, when in tags:
        source = tools.expand(store, scope, tag=tag, verbose=True, single_budget=None)
        if not source:
            raise LookupError('missing archived message')
        rows.append(dict(source[0], _tag=tag, _cost=cost, _db_id=mid, _created_at=when))
    return rows


class ArchiveWriter:
    memory_enabled = True
    promote_facts = True

    def fill(self, scope, rows):
        """Fill synchronously and offline within the caller's lock and transaction."""
        if not rows:
            return
        covered = self.staged_prefix(scope, self._snapshot(scope)[-1], rows)
        # Only the page writer can discard a non-contiguous or crossing suffix.
        self.store.db.execute("DELETE FROM compartments WHERE scope_key=? AND status='staged' AND start_tag>?",
                              (scope, covered))
        self._fill_offline(scope, rows, covered)

    def staged_prefix(self, scope, covered, rows):
        """Reuse only staged chapters covering the first available rows in order."""
        db = self.store.db
        tags = iter(row['_tag'] for row in rows if row['_tag'] > covered)
        next_tag = next(tags, None)
        for start, end in db.execute('''SELECT start_tag,end_tag FROM compartments
                WHERE scope_key=? AND status='staged' AND start_tag>? ORDER BY start_tag''',
                (scope, covered)):
            if start != next_tag:
                break
            while next_tag is not None and next_tag < end:
                next_tag = next(tags, None)
            if next_tag != end:
                break
            covered = end
            next_tag = next(tags, None)
        return covered

    def rebuild(self, scope, rows):
        self.invalidate(scope)
        self._fill_offline(scope, rows, 0)

    def _fill_offline(self, scope, rows, covered):
        for chunk in _chunks(rows, covered, self.stage_tokens):
            self._insert(scope, chunk, _extract(chunk, list(expand_tools(chunk))), is_fallback=1)

    def _insert(self, scope, chunk, summary, *, is_fallback=0):
        """Stage a single chapter, or publish a forced batch from /ctx-recomp."""
        if not isinstance(summary, Batch):
            return _write(self.store.db, scope, chunk, summary, fallback=is_fallback)
        if chunk[-1]['_tag'] > self.store.meta(scope)['materialized_up_to_tag']:
            raise ValueError('rebuild outside archived range')
        self._publish(scope, summary)

    def _publish(self, scope, batch, *, replace_id=None):
        if batch.tail is not None or batch.project != self._project(scope):
            raise ValueError('partial or stale archive result')
        for chunk, summary in batch.chapters:
            _write(self.store.db, scope, chunk, summary, status='materialized', replace_id=replace_id)
            replace_id = None  # Keep the old ID for the first chapter when splitting.
        if self.memory_enabled and self.promote_facts:
            facts.promote_pending(
                self.store, scope, batch.project, time.time(),
                memory_enabled=self.memory_enabled, promote_facts=self.promote_facts,
            )
