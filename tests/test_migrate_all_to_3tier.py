"""Only synthetic snapshots. Run with --basetemp=scratch/migration."""
from contextlib import closing
from datetime import datetime
import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'migrate_all_to_3tier.py'
SPEC = importlib.util.spec_from_file_location('migrate_all_to_3tier', SCRIPT)
migration = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(migration)
START = '2026-12-12 01:00:00'
END = '2026-12-13T00:00:00+08:00'
PRIVATE = 'FriendMessage:100000001'
WHEN = '2026-12-11T01:02:03.456+08:00'


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')


def files(folder):
    return {p.relative_to(folder): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in folder.rglob('*') if p.is_file()}


def load(path):
    return json.loads(path.read_bytes())


def entries(folder):
    return [(r['bank_id'], r['items'][0]) for r in
            map(json.loads, (folder / 'hindsight.jsonl').read_bytes().splitlines())]


def sql(path, query, args=()):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(query, args)


@pytest.fixture
def sample(tmp_path, request):
    if not tmp_path.is_relative_to(migration.ROOT):
        migration.ROOT.mkdir(exist_ok=True)
        scratch = tempfile.TemporaryDirectory(dir=migration.ROOT)
        request.addfinalizer(scratch.cleanup)
        tmp_path = Path(scratch.name)
    source = tmp_path / 'offline #1%'
    source.mkdir()
    (source / 'USER.md').write_text(
        '# 身份\n- 称呼：主人\n- 账号 qq:100000001，tg:123\n- 偏好中文\n'
        '# 隐私\n- 不得公开「紫色样本」\n# 近期\n- 明天复查\n- 日程：还书\n'
        '# 口癖\n- 句尾加喵\n', encoding='utf-8-sig')
    (source / 'MEMORY.md').write_text(
        '严禁降低测试覆盖率\n§\n人设：温柔；部署目录 /tmp/example；本机端口 12345\n'
        '# 排障\n- 参数 retry=1\n- 历史故障：重建索引\n# 个人事项\n- 取快递\n', encoding='utf-8')
    save(source / 'profiles.json', {'profiles': {
        '42': {'name': '小明', 'nickname_counts': {'明仔': 2, '小明': 4, '一次': 1},
               'personality': '虚构性格', 'description': '编造身世', 'aliases': ['编造绰号']},
        '100000001': {'nickname': '主人昵称', 'portrait': '虚构性格'},
        'unknown': {'nickname': '没有账号'}, 'tg:42': {'nickname': '另一个人'}}})
    with closing(sqlite3.connect(source / 'livingmemory.db')) as db, db:
        db.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE documents(id INTEGER, source TEXT, content TEXT, created_at TEXT,
                                   sender_id TEXT, metadata TEXT);
            CREATE TABLE nodes(id, type, name, properties, description);
            CREATE TABLE atoms(id, document_id, source, fact, created_at, high_value, kind);
            CREATE TABLE edges(id, content);
            INSERT INTO edges VALUES(1,'无关共现边');
        ''')
        db.executemany('INSERT INTO nodes VALUES(?,?,?,?,?)', [
            ('n1', 'person', '小明', '{"qq_id": 42}', '虚构性格'),
            ('n2', '人物', '小红', '{"account": "qq:88"}', '编造身世'),
            (987, 'person', '没有账号', '{}', ''),
            ('n4', 'location', '错误地点', '{"qq": 99}', '')])
        db.executemany('INSERT INTO documents VALUES(?,?,?,?,?,?)', [
            *((i, PRIVATE, f'绝密金丝雀-{i}', WHEN, '100000001', None) for i in range(1, 11)),
            (11, 'GroupMessage:101', '群一内容，提及qq:88。', WHEN, '42', None),
            (12, 'GroupMessage:202', '主人在群公开发言', WHEN, '100000001', None),
            (13, 'FriendMessage:999', '别人私聊', WHEN, '', None),
            (14, 'Unknown:101', '来源不明', WHEN, '42', '{"group_id":101}'),
            (15, None, '另一文档', WHEN, '', '{"source":"GroupMessage:202"}'),
            (16, 'GroupMessage:101', '来源冲突', WHEN, '', json.dumps({'source': PRIVATE})),
            (17, 'GroupMessage:101junk', '伪前缀', WHEN, '', None)])
        db.executemany('INSERT INTO atoms VALUES(?,?,?,?,?,?,?)', [
            ('a', 11, None, '群内原子', '2026-12-10T01:23:00Z', 1, 'fact'),
            ('b', 1, None, '私聊原子', None, 1, 'fact'),
            ('c', 1, 'GroupMessage:101', '矛盾原子', WHEN, 1, 'fact'),
            ('d', 99, 'GroupMessage:101', '无效父节点', WHEN, 1, 'fact'),
            ('e', None, 'Unknown:101', '未知原子', WHEN, 1, 'fact'),
            ('f', 11, None, '废弃原子', None, 0, 'fact'),
            ('g', None, 'GroupMessage:202', '共现噪声', WHEN, 1, 'co_occurrence'),
            ('h', None, 'GroupMessage:202', '独立原子', WHEN, 1, 'fact')])
    with closing(sqlite3.connect(source / 'conversations.db')) as db, db:
        db.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE messages(message_id, group_id, chat_type, sender_id,
                                  timestamp, text, source);
        ''')
        db.executemany('INSERT INTO messages VALUES(?,?,?,?,?,?,?)', [
            *((i, 101, 'group', 42, START, f'流水-{i}', None) for i in range(26, 0, -1)),
            (1, 101, 'group', 42, START, '流水-1', None),
            (1, 202, 'group', 88, 1000 * int(datetime.fromisoformat(END).timestamp() - 1), '另一群', None),
            (27, 101, 'group', 42, '2026-12-12 00:59:59', '断档之前', None),
            (28, 101, 'group', 42, END, '切流之后', None),
            (29, 303, 'group', 42, START, '非白名单', None),
            (30, 101, 'private', 42, START, '伪造私聊', None),
            (31, 101, 'group', 42, START, '伪造来源', PRIVATE),
            (32, 101, 'group', 42, START, '未知来源', 'mystery'),
            (33, 101, 'group', 42, START, '跨群污染', 'GroupMessage:202')])
    save(source / 'mem0.json', {'results': [
        {'memory': '离线  私人记录', 'user_id': 'owner', 'created_at': WHEN},
        {'memory': '离线 私人记录 ', 'user_id': 'owner'},
        {'memory': '他人记录', 'user_id': 'someone'}, {'memory': '无归属记录'}]})
    return source, tmp_path / 'export'


def args(sample):
    source, output = sample
    return ['--input-dir', str(source), '--since', START, '--until', END, '--allow-group', '101',
            '--allow-group', '202', '--owner-tg', '123', '--output-dir', str(output)]


def cli(sample, *more, fail=False):
    result = subprocess.run([sys.executable, '-B', str(SCRIPT), *args(sample), *more],
                            capture_output=True, timeout=20)
    assert result.returncode == (2 if fail else 0), result.stderr
    assert '绝密'.encode() not in result.stdout + result.stderr
    assert b'Traceback' not in result.stderr
    if fail:
        assert not result.stdout
        return result.stderr.decode()
    return json.loads(result.stdout)


def test_dry_run_and_immutable_uri(sample, monkeypatch, capsys):
    source, output = sample
    before = files(source.parent)
    connect = sqlite3.connect
    opened = []

    def inspect(database, **kwargs):
        assert database.startswith('file:') and '%23' in database and '%25' in database
        assert database.endswith('?mode=ro&immutable=1') and kwargs['uri'] is True
        db = connect(database, **kwargs)
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            db.execute('CREATE TABLE refused(id)')
        opened.append(database)
        return db

    monkeypatch.setattr(sqlite3, 'connect', inspect)
    assert migration.main([*args(sample)[:-2], '--dry-run']) == 0
    assert len(opened) == 2
    report = json.loads(capsys.readouterr().out)
    assert report == cli(sample, '--dry-run')
    assert report['dry_run'] and report['counts']['owner_documents'] == 10
    assert not output.exists() and files(source.parent) == before
    assert not any('-wal' in str(p) or '-shm' in str(p) for p in before)


def test_offline_pipeline_and_registry(sample):
    source, output = sample
    before = files(source)
    result = cli(sample)
    assert files(source) == before
    stats = load(output / 'stats.json')
    assert stats['records'] == result['new_records'] == len(entries(output))
    assert result['banks'] == {'owner_private': 15, 'hermes_env': 4, 'qq_group_101': 4, 'qq_group_202': 4}
    for name, checksum in stats['sha256'].items():
        assert hashlib.sha256((output / name).read_bytes()).hexdigest() == checksum
    seed = load(output / 'objects.seed.json')
    owner = seed['entities']['person:owner']
    assert owner['accounts'] == ['qq:100000001', 'cli:local', 'tg:123']
    assert seed['trusted_owner_scopes'] == ['qq:private:100000001', 'cli:local', 'tg:private:123']
    assert set(owner['scope_overlays']) == {'qq:group:101', 'qq:group:202'}
    assert set(seed['entities']) == {'person:owner', 'person:qq_42', 'person:qq_88'}
    assert seed['entities']['person:qq_42']['aliases'] == ['明仔']
    assert load(output / 'objects.observed.json')['qq:88']['display_name'] == '小红'
    assert load(output / 'objects.proposals.json') == {}
    assert seed['system_invariants'] == ['严禁降低测试覆盖率']
    assert '紫色样本' in str(owner.pop('private_only')) and '紫色样本' not in str(seed)
    assert (output / 'SOUL.suggestions.md').read_text(encoding='utf-8').splitlines() == ['- 句尾加喵', '- 人设：温柔']
    complete = ''.join(p.read_text(encoding='utf-8') for p in output.iterdir())
    for absent in ('虚构性格', '编造', '没有账号', '另一个人', '错误地点', '他人记录', '无归属',
                   '共现', '别人私聊', '来源不明', '来源冲突', '矛盾原子', '无效父节点', '废弃原子',
                   '伪前缀', '未知原子', '断档之前', '切流之后', '非白名单', '伪造', '未知来源', '跨群污染'):
        assert absent not in complete
    assert stats['counts']['mem0_duplicate'] == 1 and stats['counts']['mem0_skipped'] == 2
    assert stats['counts']['documents_unknown'] == 4 and stats['counts']['atoms_unknown'] == 3
    items = entries(output)
    assert len({item['document_id'] for _, item in items}) == len(items)
    groups = str([(bank, item) for bank, item in items if bank.startswith('qq_group_')])
    assert all(word not in groups for word in ('私聊', '绝密', '私人记录', '明天', '12345', '紫色样本', PRIVATE))
    assert 'owner [person:owner | qq:100000001]' in groups
    assert '小明 [person:qq_42 | qq:42]' in groups and '小红 [person:qq_88 | qq:88]' in groups
    private = [item for bank, item in items if bank == 'owner_private']
    assert sum('绝密金丝雀' in item['content'] for item in private) == 10
    assert all(word in str(private) for word in ('明天复查', '还书', '取快递', '私聊原子', '离线  私人记录'))
    env = [item['content'] for bank, item in items if bank == 'hermes_env']
    assert env == ['部署目录 /tmp/example', '本机端口 12345', '参数 retry=1', '历史故障：重建索引']
    doc = next(item for _, item in items if '群一内容' in item['content'])
    assert doc['metadata']['created_at'] == WHEN and doc['timestamp'] == '2026-12-11T01:02:03.456000+08:00'
    atom = next(item for _, item in items if '群内原子' in item['content'])
    assert atom['timestamp'] == '2026-12-10T01:23:00+00:00'
    assert '小明' in atom['content']
    assert next(i for i in private if '私聊原子' in i['content'])['metadata']['created_at'] == WHEN


def test_seed_loads_in_live_registry_contract(sample):
    from hermes_3tier import EntityRegistry
    from hermes_3tier.turn_actor import from_cli, from_gateway_source

    source, output = sample
    cli(sample)
    root = source.parent / 'registry'
    root.mkdir()
    (root / 'objects.json').write_bytes((output / 'objects.seed.json').read_bytes())
    registry = EntityRegistry(root)
    assert registry.resolve_person('tg:123') == registry.resolve_person('cli:local') == 'person:owner'
    assert registry.group_banks() == ['qq_group_101', 'qq_group_202']
    group = from_gateway_source('group', dict(platform='qq', chat_type='group', chat_id=101, user_id=100000001))
    assert '紫色样本' not in registry.render_directory(group)
    assert '紫色样本' in registry.render_directory(from_cli('local'))


def test_gap_idempotent_incremental_late_events(sample):
    source, output = sample
    report = cli(sample)
    assert report['counts']['messages'] == 27 and report['counts']['messages_duplicate'] == 1
    chunks = [(b, i) for b, i in entries(output) if i['metadata']['source'] == 'conversations']
    assert [len(i['content'].splitlines()) for _, i in chunks] == [25, 1, 1]
    assert [b for b, _ in chunks] == ['qq_group_101', 'qq_group_101', 'qq_group_202']
    assert chunks[0][1]['timestamp'] == '2026-12-12T01:00:00+08:00'
    assert json.loads(chunks[0][1]['metadata']['event_ids']) == list(map(str, range(1, 26)))
    assert chunks[-1][1]['timestamp'] == '2026-12-12T23:59:59+08:00'
    previous = files(output)
    assert cli(sample)['new_records'] == 0
    assert cli(sample, '--incremental')['new_records'] == 0
    assert files(output) == previous
    sql(source / 'conversations.db', 'INSERT INTO messages VALUES(?,?,?,?,?,?,?)',
        (40, 101, 'group', 42, START, '迟到消息', None))
    sql(source / 'livingmemory.db', 'INSERT INTO documents VALUES(?,?,?,?,?,?)',
        (99, 'GroupMessage:202', '新增文档', WHEN, '88', None))
    more = ('--until', '2026-12-14', '--incremental')
    # One new document and one new volume containing both messages.
    assert cli(sample, *more, '--dry-run')['new_records'] == 2
    assert files(output) == previous
    delta = cli(sample, *more)
    assert delta['previous_records'] == report['records'] and delta['new_records'] == 2
    assert (output / 'hindsight.jsonl').read_bytes().startswith(previous[Path('hindsight.jsonl')][0])
    tail = entries(output)[delta['previous_records']:]
    assert all(word in str(tail) for word in ('迟到消息', '切流之后', '新增文档'))
    assert json.loads(tail[-1][1]['metadata']['event_ids']) == ['40', '28']
    assert '流水-26' not in str(tail)
    assert cli(sample, *more)['new_records'] == 0
    previous = files(output)
    sql(source / 'livingmemory.db', 'UPDATE documents SET content=? WHERE id=11', ('改写',))
    assert 'changed' in cli(sample, *more, fail=True)
    assert files(output) == previous


def test_count_gate_and_private_copy_blocked(sample):
    source, output = sample
    sql(source / 'livingmemory.db', 'DELETE FROM documents WHERE id=10')
    assert 'expected 10 owner documents, found 9' in cli(sample, fail=True)
    sql(source / 'conversations.db', 'UPDATE messages SET text=? WHERE message_id=3', ('转发绝密 金丝雀-2',))
    assert 'private content' in cli(sample, '--expected-private', '9', fail=True)
    assert not output.exists()


def test_schema_variants_jsonl(sample):
    source, output = sample
    (source / 'mem0.json').unlink()
    (source / 'mem0.jsonl').write_text('{"user_id":"owner","memory":"one"}\n'
                                      '{"user_id":"owner","text":"one"}\n', encoding='utf-8')
    save(source / 'profiles.json', [{'user_id': '42', 'nickname': '明'}])
    sql(source / 'livingmemory.db', 'ALTER TABLE atoms RENAME TO facts')
    sql(source / 'livingmemory.db', 'ALTER TABLE documents RENAME COLUMN source TO session_key')
    sql(source / 'conversations.db', 'DROP TABLE messages')
    sql(source / 'conversations.db', 'CREATE TABLE conversations(id, session_id, content, created_at)')
    sql(source / 'conversations.db', 'INSERT INTO conversations VALUES(1,?,?,?)', ('GroupMessage:101', '原话', START))
    result = cli(sample)
    assert result['counts']['messages'] == 1 and result['counts']['mem0_duplicate'] == 1
    assert result['counts']['atoms'] == 3
    assert any(i['content'] == f'({START}): 原话' for _, i in entries(output))


def test_paths_and_arguments_fail_closed(sample, monkeypatch, capsys):
    source, output = sample
    before = files(source.parent)
    monkeypatch.setenv('HERMES_HOME', str(output))
    for path in (source, source / 'child', source.parent, output, source.parent / 'prod',
                 source.parent / '..' / 'other', SCRIPT.parent):
        assert migration.main([*args(sample), '--output-dir', str(path)]) == 2
    assert migration.main(args(sample)[:-2]) == 2
    assert migration.main([*args(sample), '--input-dir', str(SCRIPT.parent), '--dry-run']) == 2
    assert 'forbidden' in capsys.readouterr().err
    assert files(source.parent) == before


def test_refuse_unrelated_directory_and_hardlinks(sample):
    source, output = sample
    output.mkdir()
    path = output / 'stats.json'
    path.write_bytes(b'untouched')
    assert 'empty' in cli(sample, fail=True)
    assert path.read_bytes() == b'untouched'
    path.unlink()
    (source.parent / 'alias').hardlink_to(source / 'MEMORY.md')
    assert 'links' in cli(sample, fail=True)
    assert not list(output.iterdir())


def test_reject_dirty_wal_and_unrecognized_schema(sample):
    source, output = sample
    wal = source / 'livingmemory.db-wal'
    wal.write_bytes(b'pending')
    assert 'checkpointed' in cli(sample, '--dry-run', fail=True)
    assert wal.read_bytes() == b'pending'
    wal.unlink()
    sql(source / 'conversations.db', 'ALTER TABLE messages DROP COLUMN timestamp')
    assert 'needs' in cli(sample, fail=True)
    assert not output.exists()


def test_mixed_sources_never_fall_back_to_group(sample):
    source, output = sample
    db = source / 'livingmemory.db'
    sql(db, 'ALTER TABLE atoms ADD COLUMN metadata TEXT')
    sql(db, 'UPDATE atoms SET metadata=? WHERE id=?', (json.dumps({'doc_id': 1}), 'a'))
    sql(db, 'UPDATE atoms SET metadata=? WHERE id=?', (json.dumps({'document_ids': [1, 11]}), 'h'))
    sql(db, 'UPDATE documents SET metadata=? WHERE id=11', (json.dumps({'chat_type': 'group', 'message_type': 'private'}),))
    sql(db, 'UPDATE documents SET metadata=? WHERE id=15', (json.dumps({'group_id': 202}),))
    sql(source / 'conversations.db', 'ALTER TABLE messages ADD COLUMN metadata_json TEXT')
    sql(source / 'conversations.db', 'UPDATE messages SET metadata_json=? WHERE group_id=202',
        (json.dumps({'is_private': True}),))
    stats = cli(sample)
    assert stats['counts']['group_documents'] == 1 and stats['counts']['atoms'] == 1
    assert stats['counts']['messages'] == 26
    groups = str([item for bank, item in entries(output) if bank.startswith('qq_group_')])
    for word in ('群内原子', '独立原子', '群一内容', '另一文档', '另一群'):
        assert word not in groups


def test_private_transcript_line_blocks_reexport(sample):
    source, output = sample
    sql(source / 'livingmemory.db', 'UPDATE documents SET content=? WHERE id=1',
        ('私聊片段开头\nQQ:42 私密计划一二三\n私聊片段结尾',))
    sql(source / 'livingmemory.db', 'UPDATE documents SET content=? WHERE id=11',
        ('截取qq:42 私密计划一二三',))
    assert 'private content' in cli(sample, fail=True)
    assert not output.exists()


def test_separate_source_columns_and_untrusted_tg(sample, capsys):
    source, output = sample
    db = source / 'livingmemory.db'
    sql(db, 'ALTER TABLE documents RENAME COLUMN source TO source_id')
    sql(db, 'ALTER TABLE documents ADD COLUMN source_type TEXT')
    sql(db, 'UPDATE documents SET source_type=?, source_id=? WHERE id <= 10', ('FriendMessage', '100000001'))
    sql(db, 'UPDATE documents SET source_type=?, source_id=? WHERE id=11', ('GroupMessage', '101'))
    argv = args(sample)
    del argv[argv.index('--owner-tg'):argv.index('--owner-tg') + 2]
    assert migration.main(argv) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats['counts']['owner_documents'] == 10 and stats['counts']['group_documents'] == 3
    seed = load(output / 'objects.seed.json')
    assert 'tg:123' not in seed['entities']['person:owner']['accounts']
    assert 'tg:private:123' not in seed['trusted_owner_scopes']


def test_architecture_scale_and_isolation(sample):
    source, output = sample
    save(source / 'profiles.json', {str(uid): {'nickname': f'成员{uid}', 'portrayal': '虚构故事'}
                                    for uid in [100000001, *range(1, 345)]})
    with closing(sqlite3.connect(source / 'livingmemory.db')) as db, db:
        db.execute('DELETE FROM documents WHERE id > 10')
        db.execute('DELETE FROM atoms')
        db.executemany('INSERT INTO documents VALUES(?,?,?,?,?,?)', (
            (n, f'GroupMessage:{101 if n % 2 else 202}', f'历史发言{n}', WHEN, str(n % 344 + 1), None)
            for n in range(11, 1155)))
        db.executemany('INSERT INTO edges VALUES(?,?)', ((n, '机械共现') for n in range(2, 48001)))
    before = files(source)
    result = cli(sample)
    assert files(source) == before
    assert result['entities'] == 345
    assert result['counts']['owner_documents'] == 10 and result['counts']['group_documents'] == 1144
    docs = [(bank, item) for bank, item in entries(output) if item['metadata']['source'] == 'livingmemory.documents']
    assert len(docs) == 1154
    for bank, item in docs:
        n = int(item['metadata']['document_source_id'])
        assert item['metadata']['created_at'] == WHEN
        if n <= 10:
            assert bank == 'owner_private' and f'绝密金丝雀-{n}' in item['content']
        else:
            assert bank == ('qq_group_101' if n % 2 else 'qq_group_202')
            assert '绝密' not in str(item) and f'历史发言{n}' in item['content']
    assert '机械共现' not in (output / 'hindsight.jsonl').read_text(encoding='utf-8')
    assert '虚构故事' not in (output / 'objects.seed.json').read_text(encoding='utf-8')


def test_incremental_preserves_owner_and_mem0_record(sample):
    source, output = sample
    cli(sample)
    before = files(output)
    assert 'owner bindings' in cli(sample, '--incremental', '--owner-tg', '234', fail=True)
    assert 'may not shrink' in cli(sample, '--incremental', '--until', '2026-12-12 23:59:59', fail=True)
    assert files(output) == before
    records = load(source / 'mem0.json')['results']
    save(source / 'mem0.json', [{'user_id': 'owner', 'memory': '新增条目'}, *reversed(records)])
    assert cli(sample, '--incremental')['new_records'] == 1
    assert (output / 'hindsight.jsonl').read_bytes().startswith(before[Path('hindsight.jsonl')][0])
    assert entries(output)[-1][1]['content'] == '新增条目'


def test_configurable_migration_identity_and_bank(sample, monkeypatch):
    source, output = sample
    monkeypatch.setenv('PIMC_OWNER_NAME', 'operator')
    monkeypatch.setenv('PIMC_OWNER_QQ', '100000008')
    monkeypatch.setenv('PIMC_PRIVATE_BANK', 'orchid_private')
    sql(source / 'livingmemory.db', 'UPDATE documents SET source=?, sender_id=? WHERE id <= 10',
        ('FriendMessage:100000008', '100000008'))
    save(source / 'mem0.json', [{'user_id': 'operator', 'memory': 'owner test record'}])
    result = cli(sample)
    seed = load(output / 'objects.seed.json')
    assert seed['owner_person_id'] == 'person:operator'
    assert 'qq:private:100000008' in seed['trusted_owner_scopes']
    assert 'owner_private' not in result['banks']
    assert any(bank == 'orchid_private' and item['content'] == 'owner test record'
               for bank, item in entries(output))


@pytest.mark.parametrize('bank', ['qq_group_101', 'dm_qq_42', 'hermes_env', 'discord_channel_9', '../private'])
def test_reject_unsafe_bank(sample, monkeypatch, bank):
    monkeypatch.setenv('PIMC_PRIVATE_BANK', bank)
    assert 'PIMC_PRIVATE_BANK' in cli(sample, fail=True)
    assert not sample[1].exists()


def test_refuse_changed_export(sample):
    _, output = sample
    cli(sample)
    (output / 'objects.seed.json').write_bytes(b'edited')
    before = files(output)
    assert 'changed' in cli(sample, '--incremental', fail=True)
    assert files(output) == before
