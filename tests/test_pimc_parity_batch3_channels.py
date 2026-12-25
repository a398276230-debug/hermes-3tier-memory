import json

from pimc import PiMagicContextEngine
from pimc.store import tokens
from hermes_3tier.turn_actor import CURRENT_TURN_ACTOR, from_api_headers


def _api_actor(session_id, channel):
    return from_api_headers(session_id, {
        'X-Hermes-Platform': 'qq',
        'X-Hermes-Chat-Type': 'group',
        'X-Hermes-Chat-Id': channel,
        'X-Hermes-Session-Key': f'qq:group:{channel}',
        'X-Hermes-Scope-Key': f'qq:group:{channel}',
        'X-Hermes-Sender-Id': '100000001',
    }, True)


def test_same_channel_two_sessions_and_third_party(tmp_path):
    e = PiMagicContextEngine(tmp_path/'ch.db', embedding={'enabled':False})
    token = CURRENT_TURN_ACTOR.set(None)
    def start(sid, channel):
        CURRENT_TURN_ACTOR.set(_api_actor(sid, channel))
        e.on_session_start(sid, platform='api_server', conversation_id='qq:group:'+channel)
    try:
        start('first','42')
        messages = [dict(role='user', content=f'zinc18647 salt {i}') for i in range(30)]
        e.select_context(messages)
        e.on_session_reset()
        chapter = e.store.db.execute('SELECT id FROM compartments ORDER BY id LIMIT 1').fetchone()[0]
        start('second','42')
        second = e.select_context([dict(role='user', content='more')])
        assert '31' in second[-1]['content']
        hits = json.loads(e.handle_tool_call('ctx_search', {'query':'zinc18647','sources':['chapter']}))
        assert hits and any(h.get('chapter_id') == chapter for h in hits)
        args = {'chapter_id':chapter}
        assert 'zinc18647 salt 0' in e.handle_tool_call('ctx_expand',args)
        assert 'zinc18647 salt 1' in e.handle_tool_call('ctx_expand', {'matched_scope':'qq:group:42','tag':2})
        start('third','99')
        e.select_context([dict(role='user', content='something else')])
        assert json.loads(e.handle_tool_call('ctx_search', {'query':'zinc18647'})) == []
        for params in (args, {'matched_scope':'qq:group:42','tag':1}):
            assert 'error' in json.loads(e.handle_tool_call('ctx_expand',params))
        start('first','42')
        e.select_context([dict(role='user',content='followup')])
        assert e.store.db.execute('SELECT max(tag_number) FROM tags WHERE scope_key=?',(e.scope,)).fetchone()[0] == 32
    finally:
        CURRENT_TURN_ACTOR.reset(token)
        e.close()


def test_root_and_grouped_board(tmp_path, monkeypatch):
    root = tmp_path/'project'
    (root/'src'/'sub').mkdir(parents=True)
    (root/'.git').mkdir()
    monkeypatch.chdir(root)
    e = PiMagicContextEngine(tmp_path/'ch.db', embedding={'enabled':False})
    try:
        e.on_session_start('a',platform='cli')
        project = e.project
        for i in range(60):
            e.handle_tool_call('ctx_memory', {'action':'write','category':('pitfall','decision','architecture')[i%3],
                                              'content':str(i)+'_'+'ab'*85})
        monkeypatch.chdir(root/'src'/'sub')
        e.on_session_start('b',platform='cli')
        assert project == e.project == 'cli:'+str(root.resolve())
        board = e.select_context([dict(role='user',content='hello')])[1]['content']
        assert all(s in board for s in ('<architecture>','<pitfalls>','<decisions>'))
        assert board.count('#') == 60 and 1200 < tokens(board) < 8000
    finally:
        e.close()
