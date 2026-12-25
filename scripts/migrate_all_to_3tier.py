"""Phase 1 offline migration. Only use complete, quiescent copies under scratch/.

--input-dir contains USER.md, MEMORY.md, profiles.json, livingmemory.db,
conversations.db and exactly one of mem0.json or mem0.jsonl (explicit owner rows).
No service calls or publication. Review objects.seed.json before promoting it.
Each hindsight.jsonl line is a retain_batch envelope. For REST, use bank_id as
path parameter and send {"items": ...}. On successful incremental runs the old
manifest is a byte prefix. Skip `previous_records` lines for the new batch.
Re-scan complete snapshots to catch late events. Never edit or remove previously
exported facts in place. Use a fresh output directory for corrections.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import tempfile
import unicodedata

ROOT = Path(__file__).resolve().parents[1] / 'scratch'
OWNER = os.getenv('PIMC_OWNER_QQ', '100000001')
OWNER_NAME = os.getenv('PIMC_OWNER_NAME', 'owner')
PERSON = f'person:{OWNER_NAME}'
PRIVATE = os.getenv('PIMC_PRIVATE_BANK', 'owner_private')
ENV = 'hermes_env'
GAP = os.getenv('PIMC_MIGRATION_START', '2020-01-01T00:00:00+08:00')
CST = timezone(timedelta(hours=8))
MANIFEST = 'hindsight.jsonl'
OUTPUTS = {MANIFEST, 'objects.seed.json', 'objects.observed.json',
           'objects.proposals.json', 'SOUL.suggestions.md'}


def dump(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def pick(row, *keys):
    for key in keys:
        if row.get(key) is not None and str(row[key]).strip():
            return str(row[key]).strip()
    return ''


def number(value):
    return bool(re.fullmatch(r'[1-9][0-9]{0,19}', value))


def instant(value):
    """Treat naive legacy wall times as UTC+08:00, Unix seconds/ms as UTC."""
    try:
        if re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', value):
            ts = float(value)
            return datetime.fromtimestamp(ts / 1000 if ts >= 10**12 else ts, CST)
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return dt if dt.tzinfo else dt.replace(tzinfo=CST)
    except (ValueError, OverflowError, OSError):
        raise ValueError('invalid timestamp') from None


# Validate lexical containment before inspecting a path. Reject Windows junctions,
# alternate streams, hardlinked inputs, and even dangling output links.
def sandbox(path):
    path = Path(path).absolute()
    if not path.is_relative_to(ROOT) or '..' in path.parts or path == ROOT:
        raise ValueError('use an independent subdirectory under repository scratch/')
    home = os.environ.get('HERMES_HOME')
    if home and (path.is_relative_to(Path(home).absolute()) or Path(home).absolute().is_relative_to(path)):
        raise ValueError('HERMES_HOME is forbidden')
    current = ROOT.parent
    for part in path.relative_to(current).parts:
        if (':' in part or part.endswith((' ', '.')) or part.casefold().endswith('_bridge_v2') or part.casefold() in
                {'.hermes', 'hermes-agent', 'production', 'prod'}):
            raise ValueError('forbidden sandbox path')
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or not (stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1))):
            raise ValueError('links and special files are forbidden')
    if path.resolve() != path:
        raise ValueError('non-canonical sandbox path')
    return path


def snapshot(folder, name):
    path = sandbox(folder / name)
    if not path.is_file():
        raise ValueError(f'missing offline copy: {name}')
    return path


def database(path):
    # mode=ro alone may create -shm/-wal. immutable ignores pending WAL frames,
    # so reject uncheckpointed snapshots rather than silently dropping records.
    for suffix in ('-wal', '-journal'):
        sidecar = sandbox(path.with_name(path.name + suffix))
        if sidecar.exists() and sidecar.stat().st_size:
            raise ValueError('need a checkpointed, closed SQLite snapshot')
    db = sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA query_only=ON')
    db.execute('PRAGMA trusted_schema=OFF')
    db.execute('PRAGMA temp_store=MEMORY')
    return db


def rows(db, names, required=()):
    """Table names and required column alternatives are constants, never user SQL."""
    tables = {r['name'] for r in db.execute('PRAGMA table_list') if r['type'] == 'table'}
    found = tables.intersection(names)
    if not found and not required:
        return
    if len(found) != 1:
        raise ValueError(f'missing or ambiguous table: {names}')
    cursor = db.execute(f'SELECT * FROM "{found.pop()}"')
    columns = {col[0] for col in cursor.description}
    for alternatives in required:
        if columns.isdisjoint(alternatives):
            raise ValueError(f'{names[0]} needs one of {alternatives}')
    for row in cursor:
        yield dict(row)


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def nested(row, *fields):
    result = {}
    for field in fields:
        value = row.get(field)
        if value:
            data = json.loads(value, object_pairs_hook=unique_fields) if isinstance(value, str) else value
            if not isinstance(data, dict):
                raise ValueError('expected JSON object')
            result.update(data)
    return result


def entity_seed(name, accounts, aliases=()):
    return {'canonical_name': name, 'accounts': accounts, 'is_owner': False,
            'aliases': list(aliases), 'public_static': {'identity': '', 'taboos': []},
            'scope_overlays': {}}


def registry(profiles, db, tg, counts):
    """Extract account evidence and actual nicknames only, never prose portraits."""
    votes = defaultdict(Counter)

    def observe(record, key=''):
        uid = pick(record, 'qq', 'qq_id', 'user_id', 'account', 'uin', 'sender_id') or key or pick(record, 'id')
        uid = uid.removeprefix('qq:')
        if not number(uid) or pick(record, 'platform').lower() not in ('', 'qq'):
            counts['ignored_profiles'] += 1
            return
        names = votes[uid]
        nickname = pick(record, 'nickname', 'nick', 'display_name', 'name', 'card')
        if nickname and len(nickname) <= 48 and nickname.isprintable():
            names[nickname] += 1
        aliases = record.get('nickname_counts') or record.get('nicknames') or {}
        if isinstance(aliases, list):
            aliases = Counter(n for n in aliases if isinstance(n, str))
        if isinstance(aliases, dict):
            for name, weight in aliases.items():
                if (name.strip() and name.isprintable() and len(name) <= 48
                        and isinstance(weight, int) and weight > 0):
                    names[name.strip()] += weight

    data = json.loads(profiles.read_text(encoding='utf-8-sig'), object_pairs_hook=unique_fields)
    if isinstance(data, dict):
        data = data.get('profiles', data)
    if not isinstance(data, (dict, list)):
        raise ValueError('expected profile map or list')
    for key, record in (data.items() if isinstance(data, dict) else enumerate(data)):
        if isinstance(record, dict):
            observe(record, key if isinstance(key, str) else '')
        else:
            counts['ignored_profiles'] += 1
    for node in rows(db, ('nodes', 'entities', 'persons', 'people', 'person_nodes')):
        kind = pick(node, 'type', 'kind', 'node_type', 'entity_type').lower()
        if kind in ('person', '人物', 'user', 'human') or (not kind and ('qq' in node or 'qq_id' in node)):
            properties = nested(node, 'properties', 'metadata', 'attributes', 'properties_json')
            # A graph primary key is never proof of a QQ account.
            person = {**properties, **{k: v for k, v in node.items() if v is not None}}
            uid = pick(node, 'id', 'node_id')
            observe({**person, 'id': uid if uid.startswith('qq:') else ''})
    accounts = [f'qq:{OWNER}', 'cli:local']
    scopes = [f'qq:private:{OWNER}', 'cli:local']
    if tg:
        if not number(tg):
            raise ValueError('invalid --owner-tg')
        accounts.append(f'tg:{tg}')
        scopes.append(f'tg:private:{tg}')
    owner = entity_seed(OWNER_NAME, accounts)
    owner.update(is_owner=True, private_only={'private_directives': []})
    owner['public_static']['taboos'].append('群聊不得披露主人私聊、个人日程或本机环境。')
    entities = {PERSON: owner}
    observed = {}
    for uid, names in sorted(votes.items()):
        account = f'qq:{uid}'
        ranked = sorted(names, key=lambda name: (-names[name], name))
        if ranked:
            observed[account] = {'display_name': ranked[0], 'card': '', 'updated_at': 0}
        if uid != OWNER:
            aliases = [name for name in ranked[1:] if names[name] >= 2][:4]
            entities[f'person:qq_{uid}'] = entity_seed(ranked[0] if ranked else account, [account], aliases)
    return {'schema_version': 2, 'owner_person_id': PERSON, 'trusted_owner_scopes': scopes,
            'system_invariants': [], 'slot1_max_pinned_per_scope': 25, 'entities': entities}, observed


CATEGORIES = {
    'privacy': r'隐私|私密|保密|不得透露|禁止泄露|不得泄露|仅限私聊|private_only|\[private\]',
    'soul': r'SOUL|人设|口癖|语气|说话风格|角色设定|自称',
    'personal': r'个人动态|个人事项|近期|日程|待办|计划|明天|下周|行程|预约|personal',
    'env': r'端口|目录|路径|排障|踩坑|参数|环境|部署|仓库|项目经验|localhost|[a-z]:[/\\]|\b(?:env|port|path)\b',
    'rules': r'铁律|红线|协作规则|必须|严禁|不得|禁止|invariant|硬约束|协作规范',
    'identity': r'身份|称呼|账号|别名|协作偏好|工作风格|沟通偏好|偏好|\b(?:qq|tg|telegram|cli)\s*[:：]',
}


def category(text):
    return next((key for key, regex in CATEGORIES.items() if re.search(regex, text, re.I)), '')


def markdown(path, seed, soul, batch):
    owner = seed['entities'][PERSON]
    private = owner['private_only']
    rules = seed['system_invariants']
    section = ''
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        line = line.strip().strip('§').strip()
        if line.startswith('#'):
            section = category(line)
            continue
        line = re.sub(r'^(?:[-*+] |\d+[.)] )', '', line).strip()
        for fact in re.split(r'[；;§]', line):
            fact = fact.strip()
            if not fact:
                continue
            kind = category(fact) or section or ('personal' if path.name == 'USER.md' else 'env')
            if section == 'privacy':
                kind = 'privacy'
            batch.counts[f'{path.stem}.{kind}'] += 1
            if kind == 'soul':
                if fact not in soul:
                    soul.append(fact)
                continue
            if kind == 'rules' and fact in rules:
                continue
            if kind == 'rules' and len('\n'.join([*rules, fact]).encode()) <= 300:
                rules.append(fact)
                continue
            if kind in ('identity', 'privacy', 'rules'):
                # Do not grant privileges from free-form historical prose.
                directives = private['private_directives']
                if fact not in directives and len('\n'.join([*directives, fact]).encode()) <= 450:
                    directives.append(fact)
                    continue
                if fact in directives:
                    continue
            bank = ENV if kind == 'env' else PRIVATE
            batch.add(bank, path.name, digest(fact), fact, metadata={'category': kind})


SOURCE = ('source', 'source_key', 'source_id', 'session_key', 'session_id', 'origin', 'scope_key',
          'source_session', 'session', 'origin_key', 'source_session_id')
STAMP = ('created_at', 'timestamp', 'time', 'ts', 'sent_at')
TEXT = ('content', 'text', 'body', 'summary', 'message', 'fact', 'value')
SENDER = ('sender_id', 'user_id', 'author_id', 'qq', 'qq_id', 'sender_account')
DOC_ID = ('id', 'doc_id', 'document_id')
PARENT = ('document_id', 'doc_id', 'source_doc_id', 'parent_id', 'source_document_id')


DIRECT = {'private', 'friend', 'friendmessage', 'dm'}
GROUP = {'group', 'groupmessage'}


def provenance(row):
    return row, nested(row, 'metadata'), nested(row, 'metadata_json')


def route(parts, *, conversation=False, parent=None):
    """Only unanimous evidence can identify a bank. Never route by sender ID."""
    banks = {parent} if parent else set()
    kinds = set()
    for part in parts:
        if pick(part, 'platform').lower() not in ('', 'qq'):
            return None
        for key in ('chat_type', 'message_type', 'session_type', 'source_type', 'type'):
            kind = pick(part, key).lower()
            if kind in DIRECT | GROUP:
                kinds.add(kind)
            elif kind and key != 'type':
                return None
        if any(pick(part, key).lower() in ('true', '1') for key in ('private', 'is_private')):
            kinds.add('private')
    if kinds & DIRECT and kinds & GROUP:
        return None
    for part in parts:
        for key in SOURCE:
            value = pick(part, key)
            if not value:
                continue
            if key == 'source_id' and number(value) and kinds & {'groupmessage', 'friendmessage'}:
                value = ('GroupMessage:' if 'groupmessage' in kinds else 'FriendMessage:') + value
            if value in (f'FriendMessage:{OWNER}', f'qq:private:{OWNER}'):
                banks.add(PRIVATE)
            elif match := re.fullmatch(r'(?:GroupMessage:|qq:group:)([1-9][0-9]{0,19})', value):
                banks.add('qq_group_' + match[1])
            else:
                return None
    # Only conversations has a native QQ group_id schema. For livingmemory
    # group IDs may confirm, but never replace, an explicit source or parent.
    if not banks and not conversation:
        return None
    for part in parts:
        for key in ('group_id', 'groupId', 'chat_id'):
            gid = pick(part, key)
            if not gid:
                continue
            if key == 'chat_id':
                if banks == {PRIVATE} and gid == OWNER:
                    continue
                if not (banks or kinds & GROUP):
                    return None
            if not number(gid):
                return None
            banks.add('qq_group_' + gid)
    if len(banks) != 1:
        return None
    bank = banks.pop()
    if (bank == PRIVATE and kinds & GROUP) or (bank != PRIVATE and kinds & DIRECT):
        return None
    return bank


def normalized(text):
    return ''.join(unicodedata.normalize('NFKC', text).casefold().split())


def document_id(bank, source, key):
    return 'migration-' + digest(dump([bank, source, key]))


class Batch:
    def __init__(self, previous):
        self.counts = Counter()
        self.records = {}
        self.previous = previous
        self.speakers = {}
        self.private_texts = set()
        self.group_texts = []

    def check_content(self, bank, text):
        if bank == PRIVATE:
            self.private_texts.add(normalized(text))
            self.private_texts.update(normalized(line) for line in text.splitlines() if len(normalized(line)) >= 8)
        elif bank.startswith('qq_group_'):
            self.group_texts.append(text)

    def speaker(self, text, sender, timestamp, *, message=False):
        # Annotate explicit account tokens in transcripts, never arbitrary numbers.
        text = re.sub(r'(?<![a-zA-Z0-9_])qq:[0-9]+', lambda m: self.speakers.get(m[0], m[0]), text)
        uid = sender.removeprefix('qq:')
        if number(uid):
            account = 'qq:' + uid
            name = self.speakers.get(account, account)
            return f'{name} ({timestamp}): {text}'
        return f'({timestamp}): {text}' if message else text

    def add(self, bank, source, key, content, created='', metadata=None):
        doc_id = document_id(bank, source, key)
        item = {'document_id': doc_id, 'content': content,
                'metadata': {'source': source, **(metadata or {})}}
        if created:
            item['timestamp'] = instant(created).isoformat()
            item['metadata']['created_at'] = created
        envelope = {'bank_id': bank, 'items': [item]}
        if self.records.setdefault(doc_id, envelope) != envelope:
            raise ValueError(f'conflicting event IDs in {source}')

    def manifest(self):
        # A source being reclassified or deleted must not leave stale group data.
        ordered = []
        for old in self.previous:
            key = old['items'][0]['document_id']
            if self.records.pop(key, None) != old:
                raise ValueError('previous facts changed or missing, review a fresh export')
            ordered.append(old)
        ordered.extend(self.records.values())
        banks = Counter()
        for record in ordered:
            bank = record['bank_id']
            if bank.startswith('qq_group_'):
                item = record['items'][0]
                self.group_texts.extend((item['content'], *item['metadata'].values()))
            banks[bank] += 1
        for value in self.group_texts:
            text = normalized(value)
            if ('friendmessage:' in text or 'qq:private:' in text
                    or any(secret in text for secret in self.private_texts)):
                raise ValueError('private content detected in a group, export blocked')
        return ''.join(dump(r) + '\n' for r in ordered), banks


def living(db, batch, expected):
    documents = {}
    for row in rows(db, ('documents', 'docs'), (DOC_ID, SOURCE + ('metadata', 'metadata_json'), TEXT, STAMP)):
        key = pick(row, *DOC_ID)
        if not key or key in documents:
            raise ValueError('missing or duplicate document ID')
        parts = provenance(row)
        bank = route(parts)
        created = pick(row, *STAMP)
        sender = next((pick(part, *SENDER) for part in parts if pick(part, *SENDER)), '')
        documents[key] = (bank, created, sender)
        if not bank:
            batch.counts['documents_unknown'] += 1
            continue
        text = pick(row, *TEXT)
        if not text or not created:
            raise ValueError('document missing content or time')
        batch.check_content(bank, text)
        if bank == PRIVATE:
            batch.counts['owner_documents'] += 1
        else:
            batch.counts['group_documents'] += 1
        batch.add(bank, 'livingmemory.documents', key, batch.speaker(text, sender, created), created,
                  {'document_source_id': key})
    if batch.counts['owner_documents'] != expected:
        raise ValueError(f'expected {expected} owner documents, found {batch.counts["owner_documents"]}')

    for row in rows(db, ('atoms', 'atomic_memories', 'facts', 'memory_atoms', 'atomic_facts')):
        parts = provenance(row)
        parents = {pick(part, key) for part in parts for key in PARENT if pick(part, key)}
        # Multiple/missing parents cannot establish provenance for an atom.
        parent = next(iter(parents), '')
        origin, date, author = documents.get(parent, (None, '', ''))
        bank = route(parts, parent=origin)
        if not bank or len(parents) > 1 or (parent and not origin) or any(
                pick(part, 'document_ids', 'source_doc_ids', 'doc_ids') for part in parts):
            batch.counts['atoms_unknown'] += 1
            continue
        kind = pick(row, 'type', 'kind', 'relation', 'atom_type').lower()
        if kind in ('edge', 'cooccurrence', 'co_occurrence', 'co-occurrence', '共现') or pick(
                row, 'high_value', 'is_high_value').lower() in ('0', 'false'):
            batch.counts['atoms_low_value'] += 1
            continue
        key, text = pick(row, 'id', 'atom_id', 'fact_id'), pick(row, *TEXT)
        created = pick(row, *STAMP) or date
        if not key or not text or not created:
            raise ValueError('atom missing ID, content or time')
        batch.check_content(bank, text)
        batch.add(bank, 'livingmemory.atoms', key,
                  batch.speaker(text, pick(row, *SENDER) or author, created), created, {'atom_id': key})
        batch.counts['atoms'] += 1


def conversations(db, batch, allowed, start, end):
    ids = ('message_id', 'event_id', 'id', 'msg_id')
    groups = defaultdict(dict)
    for row in rows(db, ('messages', 'conversations', 'chat_messages'),
                    (ids, SOURCE + ('group_id', 'groupId', 'chat_id', 'metadata'), TEXT, STAMP)):
        bank = route(provenance(row), conversation=True)
        if bank not in allowed:
            batch.counts['messages_out_of_scope'] += 1
            continue
        created = pick(row, *STAMP)
        dt = instant(created)
        if not start <= dt < end:
            batch.counts['messages_out_of_range'] += 1
            continue
        text = pick(row, *TEXT)
        if not text:
            batch.counts['messages_empty'] += 1
            continue
        key = pick(row, *ids)
        if not key:
            raise ValueError('message missing ID')
        batch.check_content(bank, text)
        event = (dt, created, batch.speaker(text, pick(row, *SENDER), created, message=True))
        if key in groups[bank]:
            if groups[bank][key] != event:
                raise ValueError('conflicting message IDs')
            batch.counts['messages_duplicate'] += 1
            continue
        groups[bank][key] = event
        batch.counts['messages'] += 1

    def emit(bank, keys):
        events = [groups[bank].pop(key) for key in keys]
        batch.add(bank, 'conversations', keys, '\n'.join(e[2] for e in events), events[0][1],
                  {'event_ids': dump(keys), 'last_created_at': events[-1][1]})
        batch.counts['chunks'] += 1

    # Freeze even partial chunks. Late arrivals go into a separate new volume.
    for old in batch.previous:
        meta = old['items'][0]['metadata']
        if meta['source'] == 'conversations':
            keys = json.loads(meta['event_ids'])
            if not all(key in groups[old['bank_id']] for key in keys):
                raise ValueError('incremental requires a complete snapshot and non-shrinking range')
            emit(old['bank_id'], keys)
    for bank, events in sorted(groups.items()):
        keys = sorted(events, key=lambda k: (events[k][0], int(k) if k.isdecimal() else 0, k))
        for offset in range(0, len(keys), 25):
            emit(bank, keys[offset:offset + 25])


def mem0(path, batch):
    # Preserve the original representative of a duplicate set even if Mem0
    # returns the next export newest-first. Missing old records still fail closed.
    previous = {r['items'][0]['document_id']: r['items'][0] for r in batch.previous
                if r['items'][0]['metadata']['source'] == 'mem0'}
    raw = path.read_text(encoding='utf-8-sig')
    if path.suffix == '.jsonl':
        records = [json.loads(line, object_pairs_hook=unique_fields) for line in raw.splitlines() if line.strip()]
    else:
        records = json.loads(raw, object_pairs_hook=unique_fields)
        if isinstance(records, dict):
            records = records.get('results', records.get('memories'))
    if not isinstance(records, list):
        raise ValueError('expected Mem0 list, results, memories or JSONL')
    chosen = {}
    for row in records:
        text = pick(row, 'memory', 'text', 'content')
        if pick(row, 'user_id') != OWNER_NAME or not text:
            batch.counts['mem0_skipped'] += 1
            continue
        key = digest(' '.join(unicodedata.normalize('NFKC', text).split()))
        created = pick(row, *STAMP)
        if key in chosen:
            batch.counts['mem0_duplicate'] += 1
            old = previous.get(document_id(PRIVATE, 'mem0', key))
            if not old or (text, created) != (old['content'], old['metadata'].get('created_at', '')):
                continue
        chosen[key] = (text, created)
    for key, (text, created) in chosen.items():
        batch.add(PRIVATE, 'mem0', key, text, created)
        batch.counts['mem0'] += 1


def previous_output(out):
    if not out or not out.exists():
        return {}, []
    names = {p.name for p in out.iterdir()}
    if not names:
        return {}, []
    if names != OUTPUTS | {'stats.json'}:
        raise ValueError('output must be empty or an intact migration directory')
    stats = json.loads(snapshot(out, 'stats.json').read_bytes())
    if stats.get('format') != 'hermes-offline-v1':
        raise ValueError('unrecognized output format')
    previous = []
    for name in OUTPUTS:
        data = snapshot(out, name).read_bytes()
        if hashlib.sha256(data).hexdigest() != stats['sha256'][name]:
            raise ValueError('output changed, review a fresh export')
        if name == MANIFEST:
            previous = [json.loads(line) for line in data.splitlines()]
    return stats, previous


def publish(out, files):
    out.mkdir(parents=True, exist_ok=True)
    # Publish stats last as the checksum marker. Interrupted exports fail closed.
    for name, text in files.items():
        target = sandbox(out / name)
        if target.exists() and target.read_bytes() == text.encode():
            continue
        with tempfile.NamedTemporaryFile(dir=out, delete=False) as tmp:
            tmp.write(text.encode())
        try:
            os.replace(tmp.name, target)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def migrate(args):
    if not number(OWNER) or not re.fullmatch(r'[\w.-]{1,128}', OWNER_NAME) or OWNER_NAME.startswith('qq_'):
        raise ValueError('invalid PIMC_OWNER_QQ or PIMC_OWNER_NAME')
    if (not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', PRIVATE) or PRIVATE == ENV
            or PRIVATE.startswith('dm_') or '_group_' in PRIVATE or '_channel_' in PRIVATE):
        raise ValueError('invalid or reserved PIMC_PRIVATE_BANK')
    folder = sandbox(args.input_dir)
    out = sandbox(args.output_dir) if args.output_dir else None
    if not out and not args.dry_run:
        raise ValueError('--output-dir is required unless --dry-run')
    if out and (out.is_relative_to(folder) or folder.is_relative_to(out)):
        raise ValueError('input and output directories must be disjoint')
    allowed = set()
    for group in args.allow_group:
        if not number(group):
            raise ValueError('invalid --allow-group')
        allowed.add('qq_group_' + group)
    start, end = instant(args.since), instant(args.until)
    if not instant(GAP) <= start < end:
        raise ValueError('invalid gap range')
    old, previous = previous_output(out)
    if args.incremental and not old:
        raise ValueError('--incremental needs a previous export')
    if old and (not set(old['allow_groups']).issubset(allowed) or start > instant(old['since'])
                or end < instant(old['until'])):
        raise ValueError('incremental range or group whitelist may not shrink')
    batch = Batch(previous)
    exports = [sandbox(folder / name) for name in ('mem0.json', 'mem0.jsonl')]
    exports = [p for p in exports if p.is_file()]
    if len(exports) != 1:
        raise ValueError('provide exactly one offline mem0.json or mem0.jsonl')
    soul = []
    with closing(database(snapshot(folder, 'livingmemory.db'))) as db:
        seed, observed = registry(snapshot(folder, 'profiles.json'), db, args.owner_tg, batch.counts)
        if old:
            prior = json.loads(snapshot(out, 'objects.seed.json').read_bytes())
            if prior['trusted_owner_scopes'] != seed['trusted_owner_scopes']:
                raise ValueError('owner bindings changed, check --owner-tg or use a fresh directory')
            if not prior['entities'].keys() <= seed['entities'].keys():
                raise ValueError('incremental requires a complete profile snapshot')
        for person, entity in seed['entities'].items():
            for account in entity['accounts']:
                batch.speakers[account] = f'{entity["canonical_name"]} [{person} | {account}]'
        for name in ('USER.md', 'MEMORY.md'):
            markdown(snapshot(folder, name), seed, soul, batch)
        living(db, batch, args.expected_private)
    with closing(database(snapshot(folder, 'conversations.db'))) as db:
        conversations(db, batch, allowed, start, end)
    mem0(exports[0], batch)
    manifest, banks = batch.manifest()
    overlays = seed['entities'][PERSON]['scope_overlays']
    for bank in banks:
        if bank.startswith('qq_group_'):
            overlays[bank.replace('_', ':')] = {'pinned': True, 'local_aliases': [], 'codes': []}
    files = {MANIFEST: manifest, 'objects.seed.json': dump(seed) + '\n',
             'objects.observed.json': dump(observed) + '\n', 'objects.proposals.json': '{}\n',
             'SOUL.suggestions.md': ''.join(f'- {fact}\n' for fact in soul)}
    stats = {'format': 'hermes-offline-v1', 'counts': dict(batch.counts), 'banks': dict(banks),
             'records': sum(banks.values()), 'entities': len(seed['entities']),
             'allow_groups': sorted(allowed), 'since': start.isoformat(), 'until': end.isoformat(),
             'sha256': {name: digest(text) for name, text in files.items()}}
    if old and old != stats and not args.incremental:
        raise ValueError('changed export requires --incremental or a fresh directory')
    if not args.dry_run:
        publish(out, {**files, 'stats.json': dump(stats) + '\n'})
    return {**stats, 'dry_run': args.dry_run, 'previous_records': len(previous),
            'new_records': stats['records'] - len(previous)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--input-dir', required=True, help='offline snapshot directory under scratch/')
    parser.add_argument('--output-dir', help='independent sandbox under scratch/')
    parser.add_argument('--dry-run', action='store_true', help='validate and print statistics without writing')
    parser.add_argument('--incremental', action='store_true', help='extend an intact export with new records')
    parser.add_argument('--allow-group', action='append', required=True, help='QQ group ID for gap filling, repeatable')
    parser.add_argument('--since', default=GAP, help=f'inclusive gap start (default {GAP})')
    parser.add_argument('--until', required=True, help='exclusive cutover time (ISO 8601 or Unix seconds/ms)')
    parser.add_argument('--owner-tg', help='operator-confirmed numeric Telegram owner ID')
    parser.add_argument('--expected-private', type=int, default=10, help='owner document count gate (default 10)')
    args = parser.parse_args(argv)
    try:
        print(dump(migrate(args)))
    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError, AttributeError) as exc:
        # Never dump raw SQLite data, private facts or tracebacks on the console.
        message = str(exc) if type(exc) is ValueError else type(exc).__name__
        print(f'migration failed: {message}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
