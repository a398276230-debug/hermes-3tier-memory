import hashlib
import json
import zlib

import pytest

from pimc import PiMagicContextEngine
from pimc.commands import dispatch
from pimc.note_conditions import compile_when, matches
from pimc.store import dump


@pytest.fixture
def desk(tmp_path):
    clock = [10000.0]
    engine = PiMagicContextEngine(tmp_path / 'index.db', clock=lambda: clock[0],
                                  embedding={'provider': 'off'}, historian={'enabled': False})
    engine.on_session_start('s', scope_key='work')
    messages = []

    def turn(text, elapsed=1):
        clock[0] += elapsed
        if messages:
            messages.append(dict(role='assistant', content='ok'))
        messages.append(dict(role='user', content=text))
        return engine.select_context(messages)[-1]['content']

    def note(action='write', **args):
        return json.loads(engine.handle_tool_call('ctx_note', dict(action=action, **args)))

    try:
        yield engine, messages, turn, note
    finally:
        engine.close()


def test_ready_once_after_restart_and_cooldown_does_not_trigger_by_itself(desk):
    engine, messages, turn, note = desk
    assert 'when' in next(t for t in engine.get_tool_schemas() if t['name'] == 'ctx_note')['parameters']['properties']
    note(content='ready-one', when={'after': '+2h', 'mentions': ['Kafka', '消息队列']})
    note(content='ready-two', when={'mentions': ['branch']})
    assert 'ready-one' not in turn('kafka', 500)
    assert 'ready-one' not in turn('idle', 6800)
    assert all(n['state'] == 'pending' for n in note('read'))
    engine.close()
    engine.on_session_start('s', scope_key='work')
    text = turn('KAFKA')
    assert 'ready-one' in text and 'ready-two' not in text
    assert engine.select_context(messages)[-1]['content'] == text
    assert 'ready-two' not in turn('branch', 899)
    assert 'ready-two' in turn('hi', 1)
    assert '<note-nudge>' not in turn('Kafka', 901)
    assert all(n['state'] == 'ready' for n in note('read'))
    assert 'ready-one' not in dump(engine.select_context(messages)[:-1])


def test_continuous_turns_and_wrapup(desk):
    e, messages, turn, note = desk
    note(content='plain followup')
    assert 'plain followup' not in turn('normal')
    assert 'plain followup' not in turn('normal2', 1800)
    assert 'plain followup' in turn('back', 1801)
    assert 'plain followup' not in turn('continuing', 910)
    dispatch(e, 'ctx-wrapup', '1')
    assert not e.store.meta(e.scope)['note_trigger_pending']
    messages[:] = e.compress(messages)
    assert e.store.meta(e.scope)['note_trigger_pending']
    assert 'plain followup' in turn('after page')
    assert not e.store.meta(e.scope)['note_trigger_pending']
    e.on_session_reset('s', mode='fold')
    assert note('read') == []


def test_invalid_conditions_are_atomic_and_never_read_server_files(desk):
    _, _, turn, note = desk
    for when in [{}, {'after': 'tomorrow'}, {'mentions': []}, {'exec': 'anything'},
                 {'file_contains': {'path': 'README.md', 'text': 'x'}}, {'git_commit_after': '+2h'}]:
        assert 'error' in note(content='invalid', when=when)
    assert note('read') == []
    key = note(content='original', when={'after': '+2h'})['id']
    assert 'error' in note('update', id=key, content='bad', when={'unknown': True})
    assert note('read')[0]['content'] == 'original'
    assert note('update', id=key, content='good', when={'mentions': ['topic']}) == {'changed': 1}
    assert 'good' in turn('Topic')
    note('dismiss', note_ids=[key])
    assert note('read') == []


def test_workspace_predicates_require_local_evidence_and_never_execute(tmp_path):
    nested = tmp_path / 'src'
    nested.mkdir()
    for path in ['../config', '.env', '.git/HEAD', 'D:/secret', 'aux.txt']:
        with pytest.raises(ValueError):
            compile_when({'file_contains': dict(path=path, text='done')}, 1, tmp_path)
    check = compile_when({'file_contains': dict(path='src/f.py', text='done')}, 1, tmp_path)
    assert not matches(check, 2, '', tmp_path)
    (nested / 'f.py').write_text('done', encoding='utf-8')
    assert not matches(check, 2, '', nested)
    assert matches(check, 2, '', tmp_path)
    parent = '1' * 40
    body = f'tree {"2" * 40}\nparent {parent}\ncommitter Dev <d@x> 1700000000 +0000\n\nupdate'.encode()
    raw = b'commit %d\0' % len(body) + body
    oid = hashlib.sha1(raw).hexdigest()
    folder = tmp_path / '.git' / 'objects' / oid[:2]
    folder.mkdir(parents=True)
    (folder / oid[2:]).write_bytes(zlib.compress(raw))
    (tmp_path / '.git' / 'HEAD').write_text(oid, encoding='ascii')
    for value, ok in [(parent, True), (oid, False), ('2020-01-01T00:00:00Z', True), ('2030-01-01T00:00:00Z', False)]:
        condition = compile_when({'git_commit_after': value}, 42, tmp_path)
        assert matches(condition, 2, '', tmp_path) is ok
