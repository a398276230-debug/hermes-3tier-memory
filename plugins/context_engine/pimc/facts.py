"""Promote materialized chapters in the writer's transaction, never in stage()."""
import json
import re
import unicodedata

from .schema import norm_hash


CATEGORIES = frozenset(('architecture', 'decision', 'convention', 'pitfall', 'fact', 'preference'))
_NOISE = re.compile(
    r'\[\s*private\s*\]|<\s*/?\s*(?:ephemeral-turn-context|system-reminder)\b|\bbearer\s+\S+'
    r'|sk-[\w-]{20,}|(?:api[_ -]?key|access[_ -]?token|authorization)[\s\'"=:]+[\w./+-]{8,}',
    re.I,
)


def unsafe_fact(text):
    return '\x00' in text or bool(_NOISE.search(unicodedata.normalize('NFKC', text)))


def authorized_project(store, scope):
    row = store.db.execute('SELECT authorized_project FROM session_meta WHERE scope_key=?', (scope,)).fetchone()
    if row and isinstance(row[0], str) and row[0].strip():
        return row[0]
    return None


def _candidates(raw):
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, RecursionError):
            return
    if not isinstance(raw, list):
        return
    for fact in raw[:16]:
        if isinstance(fact, str):
            fact = {'content': fact}
        if not isinstance(fact, dict) or not isinstance(fact.get('content'), str):
            continue
        text = fact['content'].strip()
        if not 12 <= len(text) <= 1024 or unsafe_fact(text):
            continue
        importance = fact.get('importance', .5)
        if type(importance) not in (int, float) or not 0 <= importance <= 1:
            continue
        category = fact.get('category')
        if not isinstance(category, str) or category not in CATEGORIES:
            category = 'fact'
        try:
            key = norm_hash(text)
        except UnicodeError:
            continue  # Malformed legacy JSON containing a lone surrogate.
        yield key, text, category, importance


def promote_chapter_facts_durable(store, project, scope, chapter_id, raw_facts, now, *,
                                  memory_enabled=True, promote_facts=True):
    """Claim one matching snapshot under the writer's transaction, then upsert its facts."""
    if not memory_enabled or not promote_facts or not isinstance(project, str) or not project.strip():
        return 0
    db = store.db
    claimed = db.execute('''UPDATE compartments SET facts_promoted_at=? WHERE id=? AND scope_key=?
        AND facts_promoted_at IS NULL AND status='materialized' AND coalesce(is_fallback,0)=0
        AND EXISTS(SELECT 1 FROM session_meta WHERE scope_key=? AND authorized_project=?)
        RETURNING facts''', (now, chapter_id, scope, scope, project)).fetchone()
    if not claimed:
        return 0
    # Use the durable copy if the caller supplied a parsed list or a stale snapshot.
    if raw_facts != claimed[0]:
        raw_facts = claimed[0]
    # Manual writes and edited tombstones can have NULL hashes even after migration.
    db.execute('UPDATE memories SET norm_hash=pimc_hash(content) WHERE scope_key=? AND norm_hash IS NULL',
               (project,))
    changed = 0
    for key, text, category, importance in _candidates(raw_facts):
        match = db.execute('''SELECT id,status,importance FROM memories
            WHERE scope_key=? AND norm_hash=?
            ORDER BY status='deleted' DESC,status='active' DESC,importance DESC,id LIMIT 1''',
            (project, key)).fetchone()
        if match is None:
            db.execute('''INSERT INTO memories(scope_key,content,category,importance,norm_hash,
                source_kind,source_chapter_id,created_at,updated_at) VALUES(?,?,?,?,?,'historian',?,?,?)''',
                (project, text, category, importance, key, chapter_id, now, now))
            changed += 1
        elif match['status'] == 'active' and importance > match['importance']:
            db.execute('UPDATE memories SET importance=?,updated_at=? WHERE id=?',
                       (importance, now, match['id']))
            changed += 1
    return changed


def promote_pending(store, scope, project, now, *, memory_enabled=True, promote_facts=True):
    """Backfill old and newly materialized facts. Caller owns lock, commit and vector dispatch.

    Return the number of inserts and importance increases. No audience inference:
    a missing or different authorization leaves the work pending for a later pass.
    """
    if not memory_enabled or not promote_facts or not project or project != authorized_project(store, scope):
        return 0
    ids = store.db.execute('''SELECT id FROM compartments WHERE scope_key=? AND status='materialized'
        AND coalesce(is_fallback,0)=0 AND facts_promoted_at IS NULL ORDER BY start_tag''', (scope,)).fetchall()
    return sum(
        promote_chapter_facts_durable(
            store, project, scope, cid, None, now,
            memory_enabled=memory_enabled, promote_facts=promote_facts,
        )
        for cid, in ids
    )
