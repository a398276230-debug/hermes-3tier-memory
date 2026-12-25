"""Run the registered slash command through the real batch client against loopback."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

from pimc import PiMagicContextEngine, register
from pimc.embeddings import unpack


def test_command_readonly_status_and_real_http_backfill(tmp_path, monkeypatch):
    commands = {}
    calls = []

    class Reply(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            calls.append((self.path, request))
            inputs = request['input']
            body = json.dumps({'data': [dict(index=i, embedding=[3, 4])
                                        for i in reversed(range(len(inputs)))]}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def capture(name, handler, description):
        commands[name] = handler

    monkeypatch.setattr('pimc._resume_maintenance', lambda _: None)
    register(SimpleNamespace(register_context_engine=lambda _: None, register_command=capture))
    with ThreadingHTTPServer(('127.0.0.1', 0), Reply) as server:
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        e = PiMagicContextEngine(tmp_path / 'db', embedding={
            'provider': 'openai-compatible', 'model': 'testing', 'dimensions': 2,
            'base_url': f'http://127.0.0.1:{server.server_port}/v1'}, dreamer={'enabled': False})
        try:
            e.on_session_start('s', scope_key='work')
            db = e.store.db
            with e.store.lock, db:
                db.executemany('''INSERT INTO memories(scope_key,category,content,importance,
                    created_at,updated_at) VALUES(?,'fact',?,.8,1,1)''',
                    [('work', 'first'), ('work', 'second'), ('other', 'hidden-canary')])
                db.execute("UPDATE memories SET embedding=x'11',model_fingerprint='obsolete' WHERE content='first'")
            command = commands['ctx-embed']
            before = json.loads(command('status', context_engine=e))
            assert 'memories' in str(before) and not calls
            result = json.loads(command('drain', context_engine=e))
            assert 'error' not in result
            e.runtime.index_pool.submit(lambda: None).result(timeout=10)
            assert calls and all(path == '/v1/embeddings' for path, _ in calls)
            assert sorted(text for _, call in calls for text in call['input']) == ['first', 'second']
            after = json.loads(command('', context_engine=e))
            assert before != after and 'hidden-canary' not in str(after)
            with e.store.lock:
                records = db.execute('SELECT scope_key,embedding,model_fingerprint FROM memories').fetchall()
            for scope, data, fp in records:
                if scope == 'work':
                    assert fp == e.store.embeddings.embedding_model_id
                    assert [round(float(x), 2) for x in unpack(data)] == [.6, .8]
                else:
                    assert data is None and fp is None
        finally:
            e.close()
            server.shutdown()
            worker.join(5)
