"""Project vector maintenance. Read and revalidate bounded pages; never encode under the DB lock."""
from dataclasses import dataclass
import logging
from time import sleep

from .embeddings import pack
from .search_text import chapter_text
from .usage import call_encode_batch

_BATCH_SIZE = 16
_THROTTLE_SECONDS = .01


@dataclass(frozen=True)
class Source:
    table: str
    vector: str
    fields: tuple[str, ...]
    predicate: str

    def query(self, projection, suffix=''):
        return f'SELECT {projection} FROM {self.table} AS t WHERE {self.predicate} {suffix}'


_PEER = '''EXISTS (SELECT 1 FROM session_meta m WHERE m.scope_key=t.scope_key
    AND m.authorized_project=:project)'''
_SOURCES = (
    Source('memories', 'embedding', ('content',), '''t.scope_key=:project AND t.status='active'
        AND (t.expires_at IS NULL OR t.expires_at>unixepoch())'''),
    Source('compartments', 'p1_embedding', ('title', 'p1', 'facts'),
           _PEER + " AND t.status='materialized'"),
    Source('chapter_chunks', 'embedding', ('content', 'compartment_id'), _PEER + ''' AND EXISTS (
        SELECT 1 FROM compartments c WHERE c.id=t.compartment_id AND c.scope_key=t.scope_key
        AND c.status='materialized' AND t.channel_key=coalesce(
            (SELECT m.channel_key FROM session_meta m WHERE m.scope_key=t.scope_key),'')
        AND t.start_tag>=c.start_tag AND t.end_tag<=c.end_tag)'''),
)


_MISSING_WINDOWS = '''AND NOT EXISTS (
    SELECT 1 FROM chapter_chunks k WHERE k.compartment_id=t.id)'''


def _snapshot(engine):
    store, scope, project = engine.store, engine.scope, engine.project
    meta = store.meta(scope)
    if not project or not meta or meta['authorized_project'] != project:
        return None
    return dict(scope=scope, project=project, channel=meta['channel_key'],
                fingerprint=store.embeddings.embedding_model_id)


def _current(store, model, params):
    row = store.meta(params['scope'])
    return (store.embeddings is model and model.embedding_model_id == params['fingerprint']
            and row is not None and row['authorized_project'] == params['project']
            and row['channel_key'] == params['channel'])


def status(engine):
    store = engine.store
    with store.lock:
        params = _snapshot(engine)
        if not params:
            return {'authorized': False}
        job = getattr(engine.runtime, 'embed_jobs', {}).get(params['project'])
        result = dict(authorized=True, backend=store.embeddings.backend, fingerprint=params['fingerprint'],
                      running=bool(job and not job.done()))
        if job and job.done() and not job.cancelled():
            result['last_run'] = job.result()
        for source in _SOURCES:
            v = source.vector
            query = source.query(f'''count(*),count({v}),count(CASE WHEN {v} IS NOT NULL
                AND model_fingerprint=:fingerprint THEN 1 END)''')
            total, present, ok = store.db.execute(query, params).fetchone()
            result[source.table] = dict(total=total, compatible=ok, null=total-present,
                                        old_fingerprint=present-ok, coverage=ok/total if total else 1.)
        missing = _SOURCES[1].query('count(*)', _MISSING_WINDOWS)
        result['unchunked_chapters'] = store.db.execute(missing, params).fetchone()[0]
        if result['unchunked_chapters']:
            # The number of windows is unknowable until the original bodies can be read.
            result['chapter_chunks']['coverage'] = None
        emb = store.embeddings
    from .usage import usage_status
    usage_fn = getattr(emb, 'usage_status', None)
    emb_cfg = (getattr(engine, 'config', None) or {}).get('embedding')
    result['usage'] = usage_fn() if callable(usage_fn) else usage_status(emb_cfg)
    return result


def _page(db, source, params, cursor, fallback):
    fields = ','.join(source.fields)
    missing = f't.{source.vector} IS NULL'
    if not fallback:
        missing += ' OR t.model_fingerprint IS NOT :fingerprint'
    query = source.query(f't.id,t.scope_key,t.model_fingerprint,{fields}',
                         f'AND t.id>:cursor AND ({missing}) ORDER BY t.id LIMIT :size')
    return db.execute(query, dict(params, cursor=cursor, size=_BATCH_SIZE)).fetchall()


def _save(db, source, params, row, vector, fallback):
    # A concurrent change to source text, model, scope or authorization wins over an old result.
    checks = ' AND '.join(f't.{key} IS :{key}' for key in source.fields)
    if fallback:
        checks += f' AND t.{source.vector} IS NULL'
    sql = f'''UPDATE {source.table} AS t SET {source.vector}=:blob,model_fingerprint=:fingerprint
        WHERE t.id=:id AND t.scope_key=:scope_key AND t.model_fingerprint IS :model_fingerprint
        AND {checks} AND {source.predicate}'''
    return db.execute(sql, dict(params, **dict(row), blob=pack(vector))).rowcount


def _repair_windows(store, model, params):
    from .chapter_chunks import index_chunks

    def authorized(scope):
        peer = store.meta(scope)
        return (_current(store, model, params) and peer is not None
                and peer['authorized_project'] == params['project'])

    with store.lock:
        query = _SOURCES[1].query('DISTINCT t.scope_key', _MISSING_WINDOWS)
        scopes = store.db.execute(query, params).fetchall()
    for (scope,) in scopes:
        with store.lock:
            if not _current(store, model, params):
                return
        index_chunks(store, scope, authorized=authorized)


def _run(store, model, params):
    fallback = model.backend in ('local-hash-fallback', 'fallback')
    result = dict(updated=0, failed=0, batches=0)
    try:
        _repair_windows(store, model, params)
        for src in _SOURCES:
            cursor = -1
            while True:
                with store.lock:
                    if not _current(store, model, params):
                        return dict(result, stopped='authority_or_model_changed')
                    page = _page(store.db, src, params, cursor, fallback)
                if not page:
                    break
                cursor = page[-1]['id']
                texts = [chapter_text(row) if src.table == 'compartments' else row['content'] for row in page]
                result['batches'] += 1
                vectors = call_encode_batch(
                    model, texts, source='drain', scope_key=params['scope'], project=params['project'],
                )
                if len(vectors) != len(page):
                    result['failed'] += len(page)
                    return dict(result, stopped='encoding_failed')
                with store.lock, store.db:
                    if not _current(store, model, params):
                        return dict(result, stopped='authority_or_model_changed')
                    changed = sum(_save(store.db, src, params, row, vec, fallback)
                                  for row, vec in zip(page, vectors) if vec)
                result['updated'] += changed
                result['failed'] += len(page) - changed
                sleep(_THROTTLE_SECONDS)
    except Exception:
        logging.getLogger(__name__).warning('PiMC vector backfill failed; retry with /ctx-embed drain')
        return dict(result, failed=result['failed'] + 1, stopped='job_failed')
    return result


def drain(engine):
    store, runtime = engine.store, engine.runtime
    with store.lock:
        params = _snapshot(engine)
        if not params:
            return dict(authorized=False, queued=False, reason='unauthorized')
        model = store.embeddings
        if model.backend == 'disabled' or params['fingerprint'] in ('local:unavailable', None):
            return dict(queued=False, reason='disabled')
        if not hasattr(runtime, 'embed_jobs'):
            runtime.embed_jobs = {}
        jobs, key = runtime.embed_jobs, params['project']
        if key in jobs and not jobs[key].done():
            return dict(queued=False, deduplicated=True)
        for old in list(jobs):
            if len(jobs) < 64:
                break
            if jobs[old].done():
                del jobs[old]
        try:
            jobs[key] = runtime.index_pool.submit(_run, store, model, params)
        except RuntimeError:
            return dict(queued=False, reason='closed')
        return dict(queued=True, deduplicated=False)
