"""Durable Hindsight outbox. pending.jsonl owns the pending message text.

SQLite serializes WAL appends across producers, indexes the committed prefix,
keeps event-id receipts and freezes each bank's head batch before network I/O.
A crash between remote acceptance and local ACK reuses the same document_id.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .hindsight_hub import HindsightHub, clean_text


log = logging.getLogger(__name__)


def _timestamp(value):
    if isinstance(value, str) and not value.isdigit():
        instant = datetime.fromisoformat(value)
    else:
        epoch = float(value)
        if abs(epoch) >= 1e11:  # JS milliseconds
            epoch /= 1000
        instant = datetime.fromtimestamp(epoch, timezone.utc)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    return instant.isoformat()


def _format(registry, actor, event, stamp, *, assistant_only=False):
    assistant_only = assistant_only or event.get('assistant_only') is True
    reply = ''
    if assistant_only or event['triggered_bot_reply']:
        value = event.get('assistant_content') or ''
        if not isinstance(value, str):
            raise TypeError('assistant_content must be text')
        if text := clean_text(value):
            reply = f"助手 ({stamp}): {text}"
    if assistant_only:
        return reply
    text = clean_text(event.get('text') or '')
    if not text:
        return ''
    account = actor.sender_account
    name = registry.canonical_name(account) or actor.sender_name or account
    person = registry.resolve_person(account)
    parts = [person, account] if person else [account]
    if actor.sender_card:
        parts.append(f"名片:{actor.sender_card}")
    speaker = " ".join(f"{name} [{' | '.join(parts)}]".split())
    line = f"{speaker} ({stamp}): {text}"
    return f"{line}\n{reply}" if reply else line


class HindsightIngestSpooler:
    def __init__(self, root, registry, client, *, clock=time.time, poll_interval=1.0):
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._wal = root / 'pending.jsonl'
        self._index = root / 'cursor.sqlite3'
        self._dispatcher = root / 'dispatcher.sqlite3'
        self._hub = HindsightHub(registry, client)
        self._clock = clock
        self._interval = poll_interval
        self._wake = threading.Event()
        self._lifecycle = threading.Lock()
        self._local_dispatch = threading.Lock()
        self._closed = False
        self._worker = None
        with self._transaction() as db:
            db.execute('CREATE TABLE IF NOT EXISTS cursor (end INTEGER NOT NULL)')
            db.execute('''CREATE TABLE IF NOT EXISTS events (
                event_id TEXT, kind TEXT, bank TEXT, pos INTEGER, queued REAL,
                PRIMARY KEY(event_id, kind))''')
            db.execute('''CREATE INDEX IF NOT EXISTS pending ON events(bank, pos)
                          WHERE pos IS NOT NULL''')
            db.execute('''CREATE TABLE IF NOT EXISTS delivery (
                bank TEXT PRIMARY KEY, size INTEGER, failures INTEGER DEFAULT 0,
                retry REAL DEFAULT 0)''')
            self._recover(db)

    @contextmanager
    def _transaction(self):
        db = sqlite3.connect(self._index)
        try:
            with db:
                db.execute('PRAGMA synchronous=FULL')
                db.execute('BEGIN IMMEDIATE')
                yield db
        finally:
            db.close()

    @staticmethod
    def _index_event(db, record, pos):
        db.execute('INSERT OR IGNORE INTO events VALUES (?, ?, ?, ?, ?)',
                   (record['event_id'], record['kind'], record['bank'], pos, record['queued']))

    def _recover(self, db):
        """Index any fsynced tail whose SQLite transaction did not commit."""
        row = db.execute('SELECT end FROM cursor').fetchone()
        start = row[0] if row else 0
        with self._wal.open('a+b') as wal:
            if wal.tell() < start:
                # A drained log may have been truncated before cursor reset.
                if wal.tell() or db.execute('SELECT 1 FROM events WHERE pos IS NOT NULL').fetchone():
                    raise OSError('truncated Hindsight WAL')
                start = 0
                db.execute('UPDATE cursor SET end=0')
            wal.seek(start)
            while True:
                pos = wal.tell()
                line = wal.readline()
                if not line:
                    break
                if not line.endswith(b'\n'):
                    wal.truncate(pos)  # torn final append, never acknowledged
                    os.fsync(wal.fileno())
                    break
                self._index_event(db, json.loads(line), pos)
            if not row:
                db.execute('INSERT INTO cursor VALUES (?)', (pos,))
            elif pos != start:
                db.execute('UPDATE cursor SET end=?', (pos,))

    def enqueue(self, actor, event: dict) -> bool:
        """True only for a newly durably accepted event. Never performs HTTP."""
        if self._closed:
            return False
        bank = self._hub.write_bank(actor)
        formal = event.get('triggered_bot_reply')
        if not bank or not event.get('event_id') or not isinstance(formal, bool):
            return False
        only = event.get('assistant_only') is True
        if (only and not formal) or (not only and not isinstance(event.get('text', ''), str)):
            return False
        try:
            stamp = _timestamp(event['timestamp'])
            content = _format(self._hub.registry, actor, event, stamp)
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            return False
        event_id = str(event['event_id'])
        kind = 'reply' if only else 'turn' if formal else 'passive'
        with self._transaction() as db:
            self._recover(db)
            # Both pending and acknowledged receipts participate. A passive copy
            # authorizes exactly one reply in the same bank, even across restarts.
            prior = db.execute('SELECT kind, bank FROM events WHERE event_id=?', (event_id,)).fetchall()
            if prior:
                if not formal or prior != [('passive', bank)]:
                    return False
                kind = 'reply'
                content = _format(self._hub.registry, actor, event, stamp, assistant_only=True)
            if not content:
                return False
            record = dict(event_id=event_id, kind=kind, bank=bank, queued=self._clock(),
                          timestamp=stamp, content=content)
            line = (json.dumps(record, ensure_ascii=False) + '\n').encode()
            with self._wal.open('ab') as wal:
                pos = wal.tell()
                wal.write(line)
                wal.flush()
                os.fsync(wal.fileno())
                self._index_event(db, record, pos)
                db.execute('UPDATE cursor SET end=?', (wal.tell(),))
        self._wake.set()
        return True

    def _claim(self, bank, force):
        """Freeze one immutable prefix. Producers can append during the HTTP call."""
        limit, age = (6, 300) if bank.startswith('dm_') or bank == self._hub.private_bank else (25, 900)
        with self._transaction() as db:
            now = self._clock()
            state = db.execute('SELECT size, retry FROM delivery WHERE bank=?', (bank,)).fetchone()
            if state:
                limit, retry = state
                if not force and now < retry:
                    return None
            rows = db.execute('''SELECT pos, queued, event_id, kind FROM events
                                 WHERE bank=? AND pos IS NOT NULL ORDER BY pos LIMIT ?''',
                              (bank, limit)).fetchall()
            if not rows or (not force and len(rows) < limit and now - rows[0][1] < age):
                return None
            with self._wal.open('rb') as wal:
                records = []
                for pos, _, event_id, kind in rows:
                    wal.seek(pos)
                    record = json.loads(wal.readline())
                    if (record.get('event_id'), record.get('kind'), record.get('bank')) != (event_id, kind, bank):
                        raise OSError('Hindsight WAL index mismatch')
                    records.append(record)
            db.execute('INSERT OR IGNORE INTO delivery(bank,size) VALUES (?,?)', (bank, len(records)))
            return records

    def _deliver(self, bank, records):
        ids = [(r['event_id'], r['kind']) for r in records]
        document = hashlib.sha256(json.dumps([bank, *ids]).encode()).hexdigest()
        try:
            ok = self._hub.client.retain(bank, '\n'.join(r['content'] for r in records),
                                         timestamp=records[0]['timestamp'], document_id=document,
                                         async_=True)
        except Exception:
            ok = False
        with self._transaction() as db:
            if not ok:
                db.execute('''UPDATE delivery SET failures=failures+1, retry=? +
                              min(300, 1 << min(failures, 9)) WHERE bank=?''', (self._clock(), bank))
                return False
            # Receipt IDs survive truncation and restart, message bodies do not.
            db.executemany('UPDATE events SET pos=NULL, queued=NULL WHERE event_id=? AND kind=?', ids)
            db.execute('DELETE FROM delivery WHERE bank=?', (bank,))
        return True

    def flush(self, force=True):
        """Return accepted chunk count. Explicit force also bypasses retry delays."""
        # Serialize with our own timer so an explicit flush cannot be lost to
        # a non-forced pass that decides the batch is still too small.
        with self._local_dispatch:
            return self._dispatch(force)

    def _dispatch(self, force):
        # A separate SQLite writer lock spans the HTTP request and local ACK.
        # It is released on process death, never on a timer. Contending providers
        # skip this pass without blocking enqueue or the active dispatcher.
        lock = sqlite3.connect(self._dispatcher, timeout=0)
        try:
            try:
                lock.execute('BEGIN IMMEDIATE')
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                    return 0
                raise
            return self._drain(force)
        finally:
            lock.close()

    def _drain(self, force):
        with self._transaction() as db:
            self._recover(db)
            banks = db.execute('SELECT DISTINCT bank FROM events WHERE pos IS NOT NULL').fetchall()
        sent = 0
        for bank, in banks:
            while records := self._claim(bank, force):
                if not self._deliver(bank, records):
                    break
                sent += 1
        if sent:
            # Only reclaim after the last receipt transaction has committed.
            with self._transaction() as db:
                self._recover(db)
                if not db.execute('SELECT 1 FROM events WHERE pos IS NOT NULL').fetchone():
                    with self._wal.open('wb') as wal:
                        os.fsync(wal.fileno())
                    db.execute('UPDATE cursor SET end=0')
        return sent

    def _run(self):
        while not self._closed:
            self._wake.clear()
            try:
                self.flush(force=False)
            except (OSError, sqlite3.Error, ValueError):
                log.warning('Hindsight spool unavailable, will retry')
            self._wake.wait(self._interval)

    def start(self):
        with self._lifecycle:
            if self._worker is None and not self._closed:
                self._worker = threading.Thread(target=self._run, name='hindsight-ingest', daemon=True)
                self._worker.start()

    def close(self):
        with self._lifecycle:
            if self._closed:
                return
            self._closed = True
            self._wake.set()
        if self._worker:
            self._worker.join()
        self.flush()
