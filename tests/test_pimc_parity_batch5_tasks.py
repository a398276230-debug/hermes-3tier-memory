"""Batch 5: real PiMC sqlite and local sandbox, no model/embedding transport."""
import hashlib
import json
import os
import subprocess
import zlib
from concurrent.futures import ThreadPoolExecutor

import pytest

from pimc import dreamer
from pimc.embeddings import Embeddings
from pimc.schema import norm_hash
from pimc.store import Store, dump


def bind(store, scope='s', project='p', cwd=None):
    store.bind(scope, scope)
    with store.db:
        store.db.execute('UPDATE session_meta SET authorized_project=?,workspace_cwd=? WHERE scope_key=?',
                         (project, str(cwd) if cwd else None, scope))


def chapter(store, tag, scope='s', fallback=0):
    with store.db:
        return store.db.execute('''INSERT INTO compartments(scope_key,start_tag,end_tag,status,is_fallback,p1)
            VALUES(?,?,?,'materialized',?,?)''', (scope, tag, tag, fallback, f'{scope}-{tag}')).lastrowid


def memory(store, content, category='fact', project='p', status='active', expiry=None, score=.5):
    with store.db:
        return store.db.execute('''INSERT INTO memories(scope_key,content,category,importance,status,
            created_at,updated_at,expires_at) VALUES(?,?,?,?,?,1,1,?)''',
            (project, content, category, score, status, expiry)).lastrowid


def row(store, key):
    return store.db.execute('SELECT * FROM memories WHERE id=?', (key,)).fetchone()


def git_object(root, kind, body):
    payload = f'{kind} {len(body)}\0'.encode() + body
    oid = hashlib.sha1(payload).hexdigest()
    path = root / '.git' / 'objects' / oid[:2] / oid[2:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(zlib.compress(payload))
    return oid


def git_fixture(root, rel, content, parent=None):
    parts = rel.split('/')
    blob = git_object(root, 'blob', content.encode())
    tree = git_object(root, 'tree', b'100644 ' + parts[-1].encode() + b'\0' + bytes.fromhex(blob))
    for name in reversed(parts[:-1]):
        tree = git_object(root, 'tree', b'40000 ' + name.encode() + b'\0' + bytes.fromhex(tree))
    parent_line = f'parent {parent}\n' if parent else ''
    commit = git_object(root, 'commit', (f'tree {tree}\n{parent_line}'
        'author Fixture <fixture@example.invalid> 1 +0000\n'
        'committer Fixture <fixture@example.invalid> 1 +0000\n\nfixture workspace baseline\n').encode())
    (root / '.git' / 'HEAD').write_text(commit)
    return commit


def raw(store, messages, scope='s'):
    with store.lock, store.db:
        return store.index(scope, scope, messages, 1)


@pytest.fixture
def setup(monkeypatch):
    store = Store(embeddings=Embeddings({'provider': 'off'}))
    bind(store)
    replies, calls = [], []

    def fake(cfg, instruction, data):
        assert not store.lock._is_owned() and not store.db.in_transaction
        calls.append((instruction, data))
        assert replies, 'unexpected model call'
        reply = replies.pop(0)
        return reply() if callable(reply) else reply

    monkeypatch.setattr(dreamer, 'chat_json', fake)
    try:
        with ThreadPoolExecutor(1) as pool:
            yield store, dreamer.Dreamer(store, {'model': 'mock'}, pool), replies, calls
    finally:
        store.close()


def test_manual_limit_auto_drains_no_duplicate_or_fallback_jump(setup):
    store, worker, replies, calls = setup
    for scope, project in [('t', 'p'), ('u', 'q'), ('x', None)]:
        bind(store, scope, project)
        chapter(store, 1, scope)
    for i in range(81, 0, -1):
        chapter(store, i, fallback=int(i == 74))
    replies.extend([{'operations': []}] * 11)
    result = worker.schedule('s', 'p').result(5)
    assert (result['batches'], result['chapters']) == (4, 32)
    assert worker.run_task('consolidate', 'p')['chapters'] == 42
    assert [c['p1'] for _, data in calls for c in data['chapters']] == [f's-{i}' for i in range(1, 74)] + ['t-1']
    assert store.meta('s')['last_dreamed_tag'] == 73
    assert worker.run_task('consolidate', 'p')['reason'] == 'up_to_date'
    assert not replies and len(calls) == 11
    with store.db:
        store.db.execute('UPDATE compartments SET is_fallback=0')
    replies.extend([{'operations': []}] * 3)
    assert worker.run_task('consolidate', 'p')['chapters'] == 8
    assert worker.run_task('consolidate', 'p', True, manual=True)['chapters'] == 9
    assert store.meta('s')['last_dreamed_tag'] == 81


@pytest.mark.parametrize('task', dreamer.TASKS)
def test_all_tasks_enforce_project_even_forced_and_recheck_enabled(setup, task):
    store, worker, _, calls = setup
    bind(store, 'other', None)
    assert worker.run_task(task, 'q', True)['reason'] == 'unauthorized_project'
    assert worker.run_task(task, 'p', True, source='other')['reason'] == 'unauthorized_project'
    worker.memory_enabled = False
    assert worker.run_task(task, 'p', True)['reason'] == 'disabled'
    assert not calls


def test_consolidate_stale_and_normalized_tombstone(setup):
    store, worker, replies, _ = setup
    cid = chapter(store, 1)
    memory(store, 'ＤＥＬＥＴＥＤ  fact', status='deleted')
    ops = {'operations': [dict(action='add', chapter_ids=[cid], content=value, category='fact', importance=.7)
                          for value in ('deleted FACT', 'Keep this', 'keep    this', 'Bearer SECRET12345')]}

    def revoke():
        bind(store, project='q')
        return ops

    replies.extend([revoke, ops])
    assert worker.run_task('consolidate', 'p')['reason'] == 'stale_snapshot'
    assert store.meta('s')['last_dreamed_tag'] == 0
    bind(store)
    assert worker.run_task('consolidate', 'p')['added'] == 1
    assert row(store, 2)['norm_hash'] == norm_hash('Keep this') and row(store, 2)['source_kind'] == 'dreamer'


def test_retro_original_raw_overlap_error_summary_and_no_repeat(setup):
    store, worker, replies, calls = setup
    messages = [dict(role='user', content=f'hello {i}') for i in range(14)]
    raw(store, messages)
    assert worker.run_task('retrospective', 'p')['added'] == 0
    assert not calls and store.meta('s')['retrospective_watermark_tag'] == 14
    messages.extend([dict(role='assistant', content='Use ~/.hermes', reasoning_content='reason-secret'),
                     dict(role='tool', content='success-secret'), dict(role='tool', content='failed'),
                     dict(role='user', content='<ephemeral-turn-context>canary</ephemeral-turn-context>'
                          '别再用 ~/.hermes 了，Windows 生产路径是 %LOCALAPPDATA%\\hermes')])
    tagged = raw(store, messages)
    with store.db:
        store.db.execute('INSERT INTO archived_tool_blobs VALUES(?,?,?,?,?,?)',
                         (tagged[-2]['_db_id'], 's', 17, 'read', dump('File not found: bad path'), 1))
    replies.extend([{'friction': True}, {'memories': [
        dict(category='pitfall', content='Windows uses %LOCALAPPDATA%\\hermes', importance=.2),
        dict(category='preference', content='Use direct warnings', importance=1),
        dict(category='architecture', content='unused')]}])
    assert worker.run_task('retrospective', 'p')['added'] == 2
    assert 'FRICTION_GATE' in calls[0][0] and len(calls[0][1]['messages']) == 1
    assert calls[1][1]['messages'][0]['tag'] == 3 and 'bad path' in dump(calls)
    assert all(x not in dump(calls) for x in ('canary', 'reason-secret', 'success-secret'))
    assert row(store, 1)['source_kind'] == 'retrospective' and row(store, 1)['importance'] == .8
    assert row(store, 2)['importance'] == .95
    raw(store, messages + [dict(role='user', content='thank you')])
    assert worker.run_task('retrospective', 'p')['added'] == 0 and len(calls) == 2
    assert store.meta('s')['retrospective_watermark_tag'] == 19


def test_retro_bad_verdict_and_failed_request_do_not_consume(setup):
    store, worker, replies, calls = setup
    raw(store, [dict(role='user', content='Wrong, do not use that method.')])
    replies.extend([{'friction': 'false'}, {'friction': True}, {'memories': None}, {'friction': False}])
    for _ in range(2):
        assert worker.run_task('retrospective', 'p')['reason'] == 'invalid_response'
        assert not store.meta('s')['retrospective_watermark_tag']
    assert worker.run_task('retrospective', 'p')['added'] == 0
    assert store.meta('s')['retrospective_watermark_tag'] == 1 and len(calls) == 4


def test_group_no_profile_even_if_model_relabels(setup, tmp_path):
    store, worker, replies, calls = setup
    project = dump(['qq:group:42', False, True])
    bind(store, project=project, cwd=tmp_path)
    raw(store, [dict(role='user', content='不对，配置要改用 toml')])
    items = [dict(category='preference', content='secret1'), dict(category='convention', content='主人喜欢 secret2'),
             dict(category='pitfall', content='Configuration uses TOML')]
    replies.extend([{'friction': True}, {'memories': items}])
    assert worker.run_task('retrospective', project)['added'] == 1
    cid = chapter(store, 1)
    memory(store, 'hidden preference', 'preference', project)
    replies.append({'operations': [dict(action='add', chapter_ids=[cid], importance=.8, **item) for item in items]})
    assert worker.run_task('consolidate', project)['added'] == 0
    assert row(store, 1)['content'] == 'Configuration uses TOML'
    assert 'hidden preference' not in dump(calls)
    assert worker.run_task('verify-broad', project)['reason'] == 'no_workspace'


def test_curate_rotates_dedups_merges_preserves_lease(setup):
    store, worker, replies, calls = setup
    expired = memory(store, 'old', expiry=1)
    a = memory(store, 'Main cache', 'architecture')
    b = memory(store, 'cache holds values', 'architecture')
    dup = memory(store, 'Ｍain  CACHE', 'architecture', score=.1)
    other = memory(store, 'Main cache', 'decision')
    foreign = memory(store, 'unrelated', project='q', expiry=1)
    with store.db:
        store.db.execute('''INSERT INTO task_schedule_state VALUES('p','curate','cron',1,99,'ok',
            'nothing','{"unrelated":1}','holder',22,33)''')
    replies.append({'operations': [dict(action='merge', id=a, merge_ids=[b], category='architecture',
                                         importance=.9, content='Main cache holds values')]})
    assert [worker.run_task('curate', 'p')['category'] for _ in range(5)] == [
        'architecture', 'decision', 'convention', 'pitfall', 'fact/preference']
    assert len(calls) == 1 and row(store, a)['content'] == 'Main cache holds values'
    assert all(row(store, k)['status'] == 'archived' for k in (expired, b, dup))
    assert all(row(store, k)['status'] == 'active' for k in (other, foreign))
    state = store.db.execute('SELECT * FROM task_schedule_state').fetchone()
    assert tuple(state)[:7] == ('p', 'curate', 'cron', 1, 99, 'ok', 'nothing')
    assert tuple(state)[8:] == ('holder', 22, 33)
    assert json.loads(state['cursor_json'])['category_index'] == 0 and json.loads(state['cursor_json'])['unrelated'] == 1


def verdict(action, path, quote, **fields):
    return dict(action=action, citations=[dict(path=path, quote=quote)], **fields)


def test_mapping_verification_broad_rename_and_deletion(setup, tmp_path, monkeypatch):
    store, worker, replies, calls = setup
    assert worker.run_task('verify', 'p')['reason'] == 'no_workspace'
    bind(store, cwd=tmp_path)
    monkeypatch.setattr(subprocess, 'Popen', lambda *_a, **_k: pytest.fail('subprocess'))
    (tmp_path / 'src').mkdir()
    src = tmp_path / 'src/code.py'
    baseline = 'class FixtureClass:\n    retries = 3\n'
    src.write_bytes(baseline.encode())
    head = git_fixture(tmp_path, 'src/code.py', baseline)
    a = memory(store, '`src/code.py` retries three times')
    b = memory(store, 'Registry uses `FixtureClass`')
    memory(store, 'Never edit `missing.py`')
    memory(store, 'Paths `../escape.py`, `/tmp/out.py`, `C:\\private.py`')
    replies.extend([verdict('map', 'src/code.py', 'retries = 3')] * 2)
    result = worker.run_task('map-memories', 'p')
    assert result['mapped'] == 2 and result['independent'] == 1
    assert all(call[1]['candidates'] == ['src/code.py'] for call in calls)
    assert all('retries = 3' in dump(call[1]['evidence']) for call in calls)
    assert row(store, a)['verified_at'] is None
    replies.extend([verdict('keep', 'src/code.py', 'retries = 3')] * 2)
    assert worker.run_task('verify', 'p')['verified'] == 2
    assert len(calls) == 4
    assert all(call[1]['evidence'][0]['git']['status'] == 'unchanged' for call in calls[2:])
    assert all(call[1]['evidence'][0]['git']['commit_subject'] == 'fixture workspace baseline' for call in calls[2:])
    assert worker.run_task('verify', 'p')['verified'] == 0
    replies.extend([verdict('keep', 'src/code.py', 'retries = 3')] * 2)
    assert worker.run_task('verify-broad', 'p')['verified'] == 2
    info = store.db.execute('SELECT * FROM memory_verifications WHERE memory_id=?', (b,)).fetchone()
    assert json.loads(info['mapped_paths_json'])['paths'] == ['src/code.py'] and info['verified_git_head'] == head

    original_stat = src.stat()
    src.write_bytes(baseline.replace('retries = 3', 'retries = 1').encode())
    os.utime(src, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    replies.extend([verdict('update', 'src/code.py', 'retries = 1', content='`src/code.py` retries once'),
                    verdict('keep', 'src/code.py', 'class FixtureClass:')])
    assert worker.run_task('verify', 'p')['updated'] == 1
    assert row(store, a)['content'] == '`src/code.py` retries once'
    assert any('-    retries = 3' in item['git']['diff'] and '+    retries = 1' in item['git']['diff']
               for _, data in calls[-2:] for item in data['evidence'])

    src.rename(tmp_path / 'src/new.py')
    replies.extend([{'action': 'read', 'path': 'src/new.py', 'line': 1},
                    verdict('update', 'src/new.py', 'retries = 1', content='`src/new.py` retries once'),
                    {'action': 'unresolved'}])
    assert worker.run_task('verify', 'p')['updated'] == 1
    assert row(store, a)['content'] == '`src/new.py` retries once'
    assert not row(store, b)['verified_at']
    moved_head = git_fixture(tmp_path, 'src/new.py', baseline.replace('retries = 3', 'retries = 1'), parent=head)
    (tmp_path / 'src/new.py').unlink()
    replies.append(verdict('archive', 'src/new.py', '-    retries = 1'))
    assert worker.run_task('verify', 'p')['archived'] == 1 and row(store, a)['status'] == 'archived'
    assert not list((tmp_path / 'src').iterdir()) and (tmp_path / '.git/HEAD').read_text() == moved_head
    assert not replies


def test_workspace_requires_grounded_evidence_and_respects_snapshot(setup, tmp_path):
    store, worker, replies, calls = setup
    bind(store, cwd=tmp_path)
    src = tmp_path / 'cache.py'
    src.write_text('def cache():\n    return 4096\n')
    key = memory(store, 'Cache is capped at 4096 in `cache.py`')
    worker.cfg = {}
    assert worker.run_task('verify', 'p')['reason'] == 'no_model'
    assert not calls and not row(store, key)['verified_at']
    worker.cfg = {'model': 'mock'}
    replies.append(verdict('archive', 'cache.py', 'return False'))
    assert worker.run_task('verify', 'p')['reason'] == 'invalid_response'
    assert row(store, key)['status'] == 'active'
    replies.append({'action': 'unresolved'})
    outcome = worker.run_task('verify', 'p')
    assert outcome['verified'] == 0 and outcome['unresolved'] == 1
    assert not row(store, key)['verified_at']
    replies.append({'action': 'read', 'path': '../outside.py', 'line': 1})
    assert worker.run_task('verify-broad', 'p')['reason'] == 'invalid_response'

    def stale():
        src.write_text('def cache():\n    return 8192\n')
        return verdict('keep', 'cache.py', 'return 4096')

    replies.append(stale)
    assert worker.run_task('verify-broad', 'p')['reason'] == 'stale_snapshot'
    assert not row(store, key)['verified_at']
    src.write_text('api_key = "credential-canary-12345"\n')
    replies.append({'action': 'unresolved'})
    assert worker.run_task('verify-broad', 'p')['verified'] == 0
    assert 'credential-canary-12345' not in dump(calls)


def test_workspace_review_sees_new_committed_behavior(setup, tmp_path):
    store, worker, replies, calls = setup
    bind(store, cwd=tmp_path)
    src = tmp_path / 'cache.py'
    before, after = 'def cache():\n    return 4096\n', 'def cache():\n    return 8192\n'
    src.write_bytes(before.encode())
    old = git_fixture(tmp_path, 'cache.py', before)
    key = memory(store, '`cache.py` returns 4096')
    replies.append(verdict('keep', 'cache.py', 'return 4096'))
    assert worker.run_task('verify', 'p')['verified'] == 1
    src.write_bytes(after.encode())
    head = git_fixture(tmp_path, 'cache.py', after, parent=old)
    replies.append(verdict('update', 'cache.py', 'return 8192', content='`cache.py` returns 8192'))
    assert worker.run_task('verify', 'p')['updated'] == 1
    context = calls[-1][1]['evidence'][0]['git']
    assert context['head'] == head and context['baseline'] == old and context['status'] == 'unchanged'
    assert '-    return 4096' in context['commit_diff'] and '+    return 8192' in context['commit_diff']
    assert row(store, key)['content'] == '`cache.py` returns 8192'


def test_workspace_can_read_later_function_body_and_retries_limits(setup, tmp_path):
    store, worker, replies, calls = setup
    bind(store, cwd=tmp_path)
    src = tmp_path / 'policy.py'
    src.write_text('def choose_policy():\n' + '    # intermediate work\n' * 160 + '    return "restricted"\n')
    key = memory(store, '`policy.py` choose_policy returns unrestricted access')
    replies.extend([{'action': 'read', 'path': 'policy.py', 'line': 155},
                    verdict('update', 'policy.py', 'return "restricted"',
                            content='`policy.py` choose_policy returns restricted access')])
    assert worker.run_task('verify', 'p')['updated'] == 1
    assert 'return "restricted"' not in calls[0][1]['evidence'][0]['source_excerpt']
    assert 'return "restricted"' in calls[1][1]['evidence'][-1]['source_excerpt']
    assert row(store, key)['content'] == '`policy.py` choose_policy returns restricted access'
    replies.extend([{'action': 'read', 'path': 'policy.py', 'line': i} for i in (1, 30, 60)])
    result = worker.run_task('verify-broad', 'p')
    assert result['unresolved'] == 1 and not row(store, key)['verified_at']
    assert not replies


def test_workspace_legacy_rows_and_malformed_metadata_are_rechecked(setup, tmp_path):
    store, worker, replies, calls = setup
    bind(store, cwd=tmp_path)
    src = tmp_path / 'cache.py'
    src.write_text('class FixtureCache:\n    size = 8192\n')
    key = memory(store, 'FixtureCache in `cache.py` is 4096')
    with store.db:
        store.db.execute('''INSERT INTO memory_verifications(memory_id,project_key,mapped_paths_json,
            verified_git_head,verified_at) VALUES(?,'p','["cache.py"]',NULL,9999999999)''', (key,))
    replies.append(verdict('update', 'cache.py', 'size = 8192', content='FixtureCache in `cache.py` is 8192'))
    assert worker.run_task('verify', 'p')['updated'] == 1
    assert len(calls) == 1
    with store.db:
        store.db.execute('UPDATE memory_verifications SET mapped_paths_json=?', ('{"version":1,"paths":3}',))
    replies.append(verdict('keep', 'cache.py', 'size = 8192'))
    assert worker.run_task('verify', 'p')['verified'] == 1


@pytest.mark.parametrize('response', [
    {'action': 'read', 'path': '../escape.py', 'line': 1},
    {'action': 'read', 'path': 'cache.py', 'line': True},
    {'action': 'read', 'path': 'cache.py', 'line': -1},
    {'action': 'read', 'path': '.git/config', 'line': 1},
    {'action': 'keep'},
    {'action': 'archive', 'citations': 'yes'},
])
def test_workspace_invalid_verdicts_never_stamp_or_mutate(setup, tmp_path, response):
    store, worker, replies, _ = setup
    bind(store, cwd=tmp_path)
    (tmp_path / 'cache.py').write_text('class FixtureCache:\n    size = 4096\n')
    key = memory(store, 'Cache has size 4096 in `cache.py`')
    replies.append(response)
    assert worker.run_task('verify', 'p')['reason'] == 'invalid_response'
    assert row(store, key)['status'] == 'active' and not row(store, key)['verified_at']
    assert store.db.execute('SELECT count(*) FROM memory_verifications').fetchone()[0] == 0


def test_workspace_paths_and_git_objects_fail_closed(tmp_path, monkeypatch):
    from pimc.dream_workspace import _resolve
    from pimc.dream_workspace_evidence import GitEvidence, snapshot
    from pimc import dream_workspace_evidence as evidence

    for rel in ('../escape.py', '/outside.py', 'C:\\secret.py', 'a/../../escape.py',
                '.env', 'secrets/password.py', '.git/config', 'NUL.py', 'COM1.py', 'a.py:stream', 'a./b.py'):
        assert _resolve(tmp_path, rel) is None
    src = tmp_path / 'sample.py'
    src.write_text('class FixtureCache:\n    size = 8192\n')
    link = tmp_path / 'hardlink.py'
    os.link(src, link)
    assert snapshot(tmp_path, 'hardlink.py', _resolve).status == 'unavailable'
    head = git_fixture(tmp_path, 'sample.py', src.read_text())
    git = GitEvidence(tmp_path, _resolve)
    assert git.head == head and git.blob(head, 'sample.py')[0] == 'text'
    packed = tmp_path / '.git/packed-refs'
    packed.write_text(f'{head} refs/heads/main\n')
    (tmp_path / '.git/HEAD').write_text('ref: refs/heads/main\n')
    assert GitEvidence(tmp_path, _resolve).head == head
    (tmp_path / '.git/HEAD').write_text('ref: refs/../../outside\n')
    assert GitEvidence(tmp_path, _resolve).head is None
    oid = git_object(tmp_path, 'blob', b'x' * 40000)
    monkeypatch.setattr(evidence, '_OBJECT_LIMIT', 1024)
    assert git._object(oid, 'blob') is None
    forged = tmp_path / '.git/objects' / ('a' * 2) / ('a' * 38)
    forged.parent.mkdir(exist_ok=True)
    forged.write_bytes(zlib.compress(b'blob 3\0bad'))
    assert git._object('a' * 40, 'blob') is None


def test_classify_only_unclassified_complete_metadata_no_scope_changes(setup):
    store, worker, replies, calls = setup
    keys = [memory(store, f'item-{i}') for i in range(9)]
    assert worker.run_task('classify-memories', 'p')['reason'] == 'small_pool'
    keys.append(memory(store, 'last'))
    memory(store, 'unrelated', project='q')
    scores = [dict(id=k, importance=80, scope='universe', shareable=True) for k in keys]
    replies.extend([{'classifications': scores[:-1]}, {'classifications': scores}])
    assert worker.run_task('classify-memories', 'p')['reason'] == 'invalid_response'
    assert not row(store, keys[0])['classified_at']
    assert worker.run_task('classify-memories', 'p')['classified'] == 10
    assert all(row(store, k)['scope_key'] == 'p' and row(store, k)['importance'] == .8 for k in keys)
    assert worker.run_task('classify-memories', 'p')['classified'] == 0 and len(calls) == 2
