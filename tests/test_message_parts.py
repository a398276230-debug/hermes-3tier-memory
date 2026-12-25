import json

from pimc.historian_transcript import expand_tools
from pimc.message_parts import tool_calls
from pimc.search_text import message_text


def test_both_wire_formats_share_safe_arguments_and_keep_multi_results():
    args = {'path': 'session.py', 'content': 'DO_NOT_INDEX'}
    block = dict(type='tool_use', id='a', name='write', input=args)
    for row in [dict(role='assistant', content=[block]),
                dict(role='assistant', tool_calls=json.dumps([{'id': 'a', 'function': {
                    'name': 'write', 'arguments': json.dumps(args)}}]))]:
        search = message_text(row)
        assert 'session.py' in search and 'write' in search and 'DO_NOT_INDEX' not in search
        user = dict(role='user', content=[{'type': 'text', 'text': 'follow up'},
                    {'type': 'tool_result', 'tool_use_id': 'a', 'content': [
                        {'type': 'text', 'text': 'one'}, {'type': 'text', 'text': 'two'}]},
                    {'type': 'tool_result', 'tool_use_id': 'b', 'content': 'three'}])
        call, reply = list(expand_tools([row, user]))
        assert 'write(path=session.py' in call and 'DO_NOT_INDEX' not in call
        assert 'follow up' in reply and '[write] one\ntwo' in reply and 'three' in reply
    assert list(tool_calls({'role': 'assistant', 'tool_calls': '{broken'})) == []
