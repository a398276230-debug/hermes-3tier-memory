"""Routing and expansion. A guessed scope or chapter id is never authority."""
from pathlib import Path


def git_root():
    here = Path.cwd().resolve()
    for path in (here, *here.parents):
        if (path / '.git').exists():
            return path
    return here


def channel_max(db, meta, local):
    channel = meta['channel_key']
    if not channel or not meta['authorized_project']:
        return local
    # Take the writer slot before reading high watermarks: different gateway
    # processes must not allocate the same next tag on simultaneous sessions.
    if not db.in_transaction:
        db.execute('BEGIN IMMEDIATE')
    high = db.execute('''SELECT max(max(coalesce((SELECT max(tag_number) FROM tags t
        WHERE t.scope_key=m.scope_key),0),coalesce(w.last_tag,0),m.materialized_up_to_tag))
        FROM session_meta m LEFT JOIN tag_watermarks w USING(scope_key)
        WHERE m.channel_key=? AND m.authorized_project=?''',
        (channel,meta['authorized_project'])).fetchone()[0] or 0
    if high > local:
        db.execute('''INSERT INTO tag_watermarks VALUES(?,?) ON CONFLICT(scope_key)
            DO UPDATE SET last_tag=max(last_tag,excluded.last_tag)''',(meta['scope_key'], high))
    return max(high,local)


def resolve_expansion(store, scope, project, args):
    chapter = args.pop('chapter_id', None)
    match = args.pop('matched_scope', None)
    if match is not None and (not isinstance(match, str) or not match):
        raise ValueError('invalid matched_scope')
    if chapter is not None:
        if type(chapter) is not int or chapter < 1 or any(k in args for k in ('start','end','tag')):
            raise ValueError('provide chapter_id or tag coordinates, not both')
        row = store.db.execute('''SELECT scope_key,start_tag,end_tag FROM compartments
            WHERE id=? AND status='materialized' ''',(chapter,)).fetchone()
        if not row or (match and match != row[0]):
            raise LookupError('archive unavailable')
        match, args['start'], args['end'] = row
    if not match or match == scope:
        return scope
    current, target = store.meta(scope), store.meta(match)
    if not (target and current['channel_key'] and target['channel_key'] == current['channel_key']
            and current['authorized_project'] == project == target['authorized_project'] and project):
        raise LookupError('archive unavailable')
    return match
