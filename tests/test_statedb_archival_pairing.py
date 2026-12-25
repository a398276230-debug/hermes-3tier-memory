import json
import sqlite3

import pytest

from pimc import PiMagicContextEngine, safe_cutoff_db_id


def state(tmp_path, messages):
    db = sqlite3.connect(tmp_path/'state.db')
    db.execute('''CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT,
               tool_calls TEXT, tool_call_id TEXT, active INTEGER DEFAULT 1, compacted INTEGER DEFAULT 0, api_content TEXT)''')
    db.execute("INSERT INTO messages(id,session_id,role) VALUES(1,'other','user')")
    for i,m in enumerate(messages, 1):
        m['_db_id'] = i*3
        db.execute('''INSERT INTO messages(id,session_id,role,content,tool_calls,tool_call_id)
                      VALUES(?,'sid',?,?,?,?)''', (3*i,m['role'],m.get('content'),json.dumps(m.get('tool_calls', [])),m.get('tool_call_id')))
    db.commit()
    return db, PiMagicContextEngine(tmp_path/'index.db',tmp_path/'state.db',session_id='sid')


def test_2000_rows_and_two_resets(tmp_path):
    rows = [dict(role='assistant' if i%2 else 'user', content=f'line {i}') for i in range(2000)]
    db, e = state(tmp_path, rows)
    assert e.should_compress()
    e.select_context(e.compress(rows))
    assert db.execute("SELECT sum(active),sum(compacted) FROM messages WHERE session_id='sid'").fetchone() == (40,1960)
    assert db.execute('SELECT active FROM messages WHERE id=1').fetchone()[0] == 1
    assert not e.store.scratch
    assert json.loads(e.handle_tool_call('ctx_expand', {'start':1,'end':2}))[1]['content'] == 'line 1'
    e.on_session_reset('sid','fold')
    assert db.execute("SELECT sum(active) FROM messages WHERE session_id='sid'").fetchone()[0] == 0
    assert ' P4 ' in e.select_context([])[1]['content']
    e.on_session_reset('sid','hard')
    assert ' P4 ' not in e.select_context([])[1]['content']
    assert e.session_id == 'sid'
    with pytest.raises(ValueError):
        e.select_context([dict(role='user', _db_id=1, content='cross')])
    e.close()
    db.close()


def test_tool_cutoff_rolls_back_before_entire_multi_step_turn(tmp_path):
    rows = [dict(role='user',content='first'),dict(role='assistant',content='done'),dict(role='user',content='tools'),
            dict(role='assistant',tool_calls=[{'id':'a'},{'id':'b'}]), dict(role='tool',tool_call_id='a',content='a'),
            dict(role='tool',tool_call_id='b',content='b'),dict(role='assistant',tool_calls=[{'id':'c'}]),
            dict(role='tool',tool_call_id='c',content='c'),dict(role='assistant',content='done')]
    rows += [dict(role='user',content='tail') for _ in range(38)]
    db, e = state(tmp_path, rows)
    for i in range(2,9):
        assert safe_cutoff_db_id(rows,i) == 6
    assert e.should_compress()
    out = e.select_context(e.compress(rows))
    assert out[3]['role'] == 'user' and [m.get('tool_call_id') for m in out if m['role']=='tool'] == ['a','b','c']
    assert db.execute("SELECT id,role FROM messages WHERE session_id='sid' AND active ORDER BY id LIMIT 1").fetchone() == (9,'user')
    e.close()
    db.close()


def test_filtered_transcript_does_not_archive_unseen_messages(tmp_path):
    rows = [dict(role='user',content=str(i)) for i in range(60)]
    db, e = state(tmp_path, rows)
    assert e.should_compress()
    with pytest.raises(ValueError, match='unsafe state'):
        e.compress(rows[1:])
    assert db.execute('SELECT count(*) FROM messages WHERE compacted=1').fetchone()[0] == 0
    assert e.store.db.execute('SELECT count(*) FROM tags').fetchone()[0] == 0
    e.close()
    db.close()


def test_host_row_id_from_conversation_and_restart(tmp_path):
    rows = [dict(role='user',content=str(i)) for i in range(60)]
    db, e = state(tmp_path, rows)
    request = [{'role':'system','content':'persona'}] + [dict(role='user',content=m['content']) for m in rows]
    ref = [dict(_row_id=m['_db_id'], role='user', timestamp=1000+i) for i,m in enumerate(rows)]
    e.scope = 'tg:group:9'
    assert e.should_compress()
    kept = e.compress([dict(m, content=row['content']) for m, row in zip(ref, rows)])
    ref = kept
    request = request[:1] + request[-len(kept):]
    first = e.select_context(request, conversation_messages=ref)
    e.close()
    e = PiMagicContextEngine(tmp_path/'index.db',tmp_path/'state.db', session_id='sid')
    assert e.select_context(request, conversation_messages=ref) == first
    assert e.scope == 'tg:group:9'
    assert not e.store.scratch
    e.close()
    db.close()


def test_reduce_and_durable_replay_after_state_commit_failure(tmp_path, monkeypatch):
    rows = [dict(role='user',content='ask'),dict(role='assistant',tool_calls=[{'id':'a'}]),
            dict(role='tool',tool_call_id='a',content='x'*5000)]
    db, e = state(tmp_path, rows)
    out = e.select_context(rows)
    assert json.loads(e.handle_tool_call('ctx_reduce', {'drop_tags':[1,3],'reason':'read'})) == {'queued':[3]}
    assert out == e.select_context(rows)
    assert db.execute('SELECT length(content) FROM messages WHERE id=9').fetchone()[0] == 5000
    replay = e.store.replay

    def fail(sid):
        if e.store.db.execute('SELECT 1 FROM outbox').fetchone():
            raise OSError('simulated power loss')
        replay(sid)
    monkeypatch.setattr(e.store,'replay',fail)
    e.request_flush()
    assert e.should_compress()
    with pytest.raises(OSError):
        e.compress(rows)
    e.close()
    e = PiMagicContextEngine(tmp_path/'index.db',tmp_path/'state.db',session_id='sid')
    assert 'reduced' in e.handle_tool_call('ctx_expand', {'tag':3})
    assert 'x'*5000 in e.handle_tool_call('ctx_expand', {'tag':3,'verbose':True})
    assert 'reduced' in e.select_context(rows)[-1]['content']
    assert db.execute('SELECT length(content) FROM messages WHERE id=9').fetchone()[0] < 100
    e.close()
    db.close()
