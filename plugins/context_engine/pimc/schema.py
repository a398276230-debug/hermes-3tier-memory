"""PiMC-only schema; no migration ever touches the host state database."""
import hashlib
import json
import unicodedata


def norm_hash(text):
    key = ' '.join(unicodedata.normalize('NFKC', text).casefold().split())
    return hashlib.sha256(key.encode()).hexdigest()[:32]


SCHEMA = '''
PRAGMA busy_timeout=15000;
CREATE TABLE IF NOT EXISTS session_meta(
 scope_key TEXT PRIMARY KEY, session_id TEXT UNIQUE, last_served_at REAL,
 frozen_date_str TEXT, frozen_entity_hash TEXT, frozen_session_history TEXT,
 frozen_system TEXT, frozen_tools TEXT, audience TEXT,
 materialized_up_to_tag INTEGER DEFAULT 0, materialized_up_to_db_id INTEGER DEFAULT 0,
 view_floor_tag INTEGER DEFAULT 1, history_floor_tag INTEGER DEFAULT 1, fold_tag INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS tags(
 scope_key TEXT, tag_number INTEGER, session_id TEXT, db_message_id INTEGER UNIQUE,
 role TEXT, sender_account TEXT, token_count INTEGER, created_at REAL, status TEXT DEFAULT 'active',
 PRIMARY KEY(scope_key,tag_number));
CREATE TABLE IF NOT EXISTS transient_tags(db_message_id INTEGER PRIMARY KEY, fingerprint BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS tag_watermarks(scope_key TEXT PRIMARY KEY, last_tag INTEGER NOT NULL);
CREATE TRIGGER IF NOT EXISTS retire_transient_tag AFTER DELETE ON tags WHEN OLD.db_message_id < 0 BEGIN
 DELETE FROM transient_tags WHERE db_message_id=OLD.db_message_id;
 INSERT INTO tag_watermarks VALUES(OLD.scope_key, OLD.tag_number)
 ON CONFLICT(scope_key) DO UPDATE SET last_tag=max(last_tag, excluded.last_tag);
END;
CREATE TABLE IF NOT EXISTS compartments(
 id INTEGER PRIMARY KEY, scope_key TEXT, start_tag INTEGER, end_tag INTEGER, start_db_id INTEGER,
 end_db_id INTEGER, title TEXT, p1 TEXT, p2 TEXT, p3 TEXT, p4 TEXT, importance REAL,
 p1_embedding BLOB, status TEXT CHECK(status IN ('staged','materialized')), created_at REAL,
 UNIQUE(scope_key,start_tag));
CREATE VIRTUAL TABLE IF NOT EXISTS compartments_fts USING fts5(terms);
CREATE TABLE IF NOT EXISTS memories(
 id INTEGER PRIMARY KEY, scope_key TEXT NOT NULL, content TEXT NOT NULL, category TEXT NOT NULL,
 importance REAL NOT NULL, status TEXT NOT NULL DEFAULT 'active', embedding BLOB, model_fingerprint TEXT,
 created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS memories_scope ON memories(scope_key,status,importance DESC);
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(terms);
CREATE TRIGGER IF NOT EXISTS memory_add AFTER INSERT ON memories WHEN NEW.status='active' BEGIN
 INSERT INTO memories_fts(rowid,terms) VALUES(NEW.id,pimc_terms(NEW.content));
END;
CREATE TRIGGER IF NOT EXISTS memory_change AFTER UPDATE OF content,status ON memories BEGIN
 DELETE FROM memories_fts WHERE rowid=OLD.id;
 INSERT INTO memories_fts(rowid,terms) SELECT NEW.id,pimc_terms(NEW.content) WHERE NEW.status='active';
END;
CREATE TRIGGER IF NOT EXISTS memory_delete AFTER DELETE ON memories BEGIN
 DELETE FROM memories_fts WHERE rowid=OLD.id;
END;
CREATE TABLE IF NOT EXISTS notes(
 id INTEGER PRIMARY KEY, scope_key TEXT NOT NULL, content TEXT NOT NULL, status TEXT DEFAULT 'active',
 created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS notes_scope ON notes(scope_key,status,updated_at DESC);
CREATE TABLE IF NOT EXISTS primer_events(
 id INTEGER PRIMARY KEY, project_key TEXT NOT NULL, compartment_id INTEGER NOT NULL,
 query TEXT NOT NULL, created_at REAL NOT NULL, UNIQUE(project_key,compartment_id,query));
CREATE INDEX IF NOT EXISTS primer_recent ON primer_events(project_key,created_at DESC,id DESC);
CREATE TABLE IF NOT EXISTS primer_consumed(
 event_id INTEGER PRIMARY KEY, memory_id INTEGER NOT NULL);
CREATE TRIGGER IF NOT EXISTS forget_primer_vote AFTER DELETE ON primer_events BEGIN
 DELETE FROM primer_consumed WHERE event_id=OLD.id;
END;
CREATE TABLE IF NOT EXISTS primer_sources(
 memory_id INTEGER NOT NULL, compartment_id INTEGER NOT NULL, PRIMARY KEY(memory_id,compartment_id));
CREATE TRIGGER IF NOT EXISTS forget_primer_events AFTER DELETE ON compartments BEGIN
 DELETE FROM primer_events WHERE compartment_id=OLD.id;
 DELETE FROM primer_sources WHERE compartment_id=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS forget_primer_sources AFTER DELETE ON memories BEGIN
 DELETE FROM primer_sources WHERE memory_id=OLD.id;
END;
CREATE TABLE IF NOT EXISTS note_conditions(
 note_id INTEGER PRIMARY KEY, predicate TEXT NOT NULL, ready_at REAL, surfaced_at REAL);
CREATE TRIGGER IF NOT EXISTS forget_note_condition AFTER DELETE ON notes BEGIN
 DELETE FROM note_conditions WHERE note_id=OLD.id;
END;
CREATE TABLE IF NOT EXISTS note_boundaries(
 note_scope TEXT PRIMARY KEY, user_tag INTEGER NOT NULL, user_at REAL NOT NULL);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(terms);
CREATE TABLE IF NOT EXISTS message_vectors(
 row_id INTEGER PRIMARY KEY, embedding BLOB, model_fingerprint TEXT);
CREATE TRIGGER IF NOT EXISTS forget_message AFTER DELETE ON tags BEGIN
 DELETE FROM messages_fts WHERE rowid=OLD.db_message_id;
 DELETE FROM message_vectors WHERE row_id=OLD.db_message_id;
END;
CREATE TRIGGER IF NOT EXISTS promote_message AFTER UPDATE OF db_message_id ON tags BEGIN
 UPDATE messages_fts SET rowid=NEW.db_message_id WHERE rowid=OLD.db_message_id;
 UPDATE message_vectors SET row_id=NEW.db_message_id WHERE rowid=OLD.db_message_id;
END;
CREATE TRIGGER IF NOT EXISTS forget_chapter AFTER DELETE ON compartments BEGIN
 DELETE FROM compartments_fts WHERE rowid=OLD.id;
END;
CREATE TABLE IF NOT EXISTS pending_ops(id INTEGER PRIMARY KEY, scope_key TEXT, op_type TEXT,
 target_tags_json TEXT, reason TEXT, created_at REAL, executed_at REAL);
CREATE TABLE IF NOT EXISTS archived_tool_blobs(db_message_id INTEGER PRIMARY KEY, session_id TEXT,
 tag_number INTEGER, tool_name TEXT, raw_content TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS outbox(session_id TEXT PRIMARY KEY, cutoff INTEGER, stubs TEXT);
CREATE TABLE IF NOT EXISTS task_schedule_state (
    project_key TEXT NOT NULL,
    task_name TEXT NOT NULL,
    cron_expr TEXT NOT NULL,
    last_run_at REAL,
    next_due_at REAL NOT NULL,
    last_status TEXT,
    last_error TEXT,
    cursor_json TEXT DEFAULT '{}',
    lease_owner TEXT,
    lease_until REAL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (project_key, task_name)
);

CREATE TABLE IF NOT EXISTS chapter_chunks (
    id INTEGER PRIMARY KEY,
    compartment_id INTEGER NOT NULL,
    scope_key TEXT NOT NULL,
    channel_key TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    start_tag INTEGER NOT NULL,
    end_tag INTEGER NOT NULL,
    content TEXT NOT NULL,
    embedding BLOB,
    model_fingerprint TEXT,
    created_at REAL NOT NULL,
    UNIQUE (compartment_id, chunk_index)
);
CREATE INDEX IF NOT EXISTS idx_chapter_chunks_channel ON chapter_chunks(channel_key, compartment_id);
CREATE VIRTUAL TABLE IF NOT EXISTS chapter_chunks_fts USING fts5(terms);

CREATE TABLE IF NOT EXISTS memory_verifications (
    memory_id INTEGER PRIMARY KEY,
    project_key TEXT NOT NULL,
    mapped_paths_json TEXT DEFAULT '[]',
    verified_git_head TEXT,
    verified_at REAL NOT NULL,
    fail_count INTEGER DEFAULT 0,
    next_retry_at REAL
);
CREATE TABLE IF NOT EXISTS tool_markers(db_message_id INTEGER PRIMARY KEY, marker TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS forget_chunks AFTER DELETE ON compartments BEGIN
 DELETE FROM chapter_chunks WHERE compartment_id=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS forget_chunk_index AFTER DELETE ON chapter_chunks BEGIN
 DELETE FROM chapter_chunks_fts WHERE rowid=OLD.id;
END;
'''


def migrate(db):
    if db.execute('PRAGMA user_version').fetchone()[0] > 2:
        raise RuntimeError('PiMC database was created by a newer version')
    db.create_function('pimc_hash', 1, norm_hash, deterministic=True)
    with db:
        db.executescript('BEGIN IMMEDIATE;\n' + SCHEMA)
        if 'shown_ids' not in {r[1] for r in db.execute('PRAGMA table_info(note_boundaries)')}:
            db.execute('ALTER TABLE note_boundaries ADD COLUMN shown_ids TEXT')
        if db.execute('PRAGMA user_version').fetchone()[0] < 2:
            migrations = [
                ('compartments', 'facts', 'TEXT'),
                ('compartments', 'model_fingerprint', 'TEXT'),
                ('compartments', 'is_fallback', 'INTEGER DEFAULT 0'),
                ('session_meta', 'frozen_memory', 'TEXT'),
                ('session_meta', 'frozen_reasoning_trim', 'TEXT'),
                ('session_meta', 'note_epoch', 'INTEGER DEFAULT 0'),
                ('session_meta', 'last_note_nudge_at', 'REAL'),
                ('session_meta', 'last_note_nudge_tag', 'INTEGER'),
                ('session_meta', 'last_dreamed_tag', 'INTEGER DEFAULT 0'),
                ('session_meta', 'last_dreamed_at', 'REAL'),
                ('session_meta', 'dream_memory_cursor', 'INTEGER'),
                ('session_meta', 'channel_key', 'TEXT'),
                ('session_meta', 'authorized_project', 'TEXT'),
                ('session_meta', 'workspace_cwd', 'TEXT'),
                ('session_meta', 'persisted_prompt_tokens', 'INTEGER DEFAULT 0'),
                ('session_meta', 'nudge_state_json', 'TEXT'),
                ('session_meta', 'retrospective_watermark_tag', 'INTEGER DEFAULT 0'),
                ('session_meta', 'note_trigger_pending', 'INTEGER DEFAULT 0'),
                ('compartments', 'facts_promoted_at', 'REAL'),
                ('compartments', 'start_ts', 'REAL'),
                ('compartments', 'end_ts', 'REAL'),
                ('memories', 'norm_hash', 'TEXT'),
                ('memories', 'source_kind', "TEXT DEFAULT 'manual'"),
                ('memories', 'source_chapter_id', 'INTEGER'),
                ('memories', 'expires_at', 'REAL'),
                ('memories', 'verified_at', 'REAL'),
                ('memories', 'classified_at', 'REAL'),
            ]
            table_cols = {}
            for table, column, kind in migrations:
                cols = table_cols.get(table)
                if cols is None:
                    cols = table_cols[table] = {r[1] for r in db.execute(f'PRAGMA table_info({table})')}
                if column not in cols:
                    db.execute(f'ALTER TABLE {table} ADD COLUMN {column} {kind}')
                    cols.add(column)
            db.execute("""UPDATE compartments SET model_fingerprint='legacy-hash-512'
                WHERE p1_embedding IS NOT NULL AND model_fingerprint IS NULL""")
            db.execute('CREATE INDEX IF NOT EXISTS idx_memories_norm_hash ON memories(scope_key,norm_hash)')
            db.execute('CREATE INDEX IF NOT EXISTS idx_channel ON session_meta(channel_key,authorized_project)')
            db.execute('UPDATE memories SET norm_hash=pimc_hash(content) WHERE norm_hash IS NULL')
            # SQL-only triggers remain writable even from older plugin versions.
            db.execute('''CREATE TRIGGER IF NOT EXISTS invalidate_memory_hash AFTER UPDATE OF content ON memories
                WHEN NEW.content<>OLD.content AND NEW.norm_hash IS OLD.norm_hash BEGIN
                UPDATE memories SET norm_hash=NULL WHERE id=NEW.id; END''')
            for row in db.execute('SELECT scope_key,audience FROM session_meta'):
                channel, project = legacy_keys(*row)
                db.execute('UPDATE session_meta SET channel_key=?,authorized_project=? WHERE scope_key=?',
                           (channel, project, row[0]))
            db.execute('DELETE FROM compartments_fts')
            db.execute('''INSERT INTO compartments_fts(rowid,terms)
                SELECT id,pimc_terms(coalesce(title,'')||' '||coalesce(p1,'')||' '||coalesce(facts,''))
                FROM compartments WHERE status='materialized' ''')
            db.execute('PRAGMA user_version=2')


def legacy_keys(scope, audience):
    channel = scope
    try:
        key = json.loads(scope)
        if isinstance(key, list) and len(key) == 3 and key[0] == 'session' and isinstance(key[1], str):
            channel = key[1]
    except ValueError:
        pass
    try:
        fields = json.loads(audience or '[]')
        if (isinstance(fields, list) and len(fields) >= 4 and fields[0] == scope
                and isinstance(fields[3], str) and fields[3]):
            return channel, fields[3]
    except ValueError:
        pass
    return channel, None
