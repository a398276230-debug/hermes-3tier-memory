"""Offline regressions for PiMC remote embedding usage ledger, alerts, and budget brake."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import importlib.util
import os
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from . import PiMagicContextEngine, commands, config, embed_drain, search, search_index
from .config_types import _ServiceConfig
from .dream_primers import _vectors as primer_vectors
from .embeddings import Embeddings
from .usage import (
    DASHBOARD_URL, DEFAULT_FREE_QUOTA_TOKENS, PRICES_PER_MILLION,
    record_usage, usage_path, usage_report, usage_status,
)


def _voyage_cfg(tmp_path, **extra):
    base = dict(
        provider='openai-compatible',
        base_url='https://api.voyageai.com/v1',
        api_key_env='PIMC_TEST_VOYAGE_KEY',
        model='voyage-4-large',
        dimensions=2,
        usage_enabled=True,
        usage_db=str(tmp_path / 'usage.db'),
        free_quota_tokens=DEFAULT_FREE_QUOTA_TOKENS,
        price_per_million_usd=0.0,
        monthly_budget_usd=0.0,
        hard_stop=True,
    )
    base.update(extra)
    return _ServiceConfig(base, hermes_home=str(tmp_path / 'hermes'))


def test_usage_path_resolution_unbound_home_and_disabled_ledger(tmp_path, monkeypatch):
    bound = _ServiceConfig({'usage_db': ''}, hermes_home=str(tmp_path / 'profile'))
    assert usage_path(bound) == tmp_path / 'profile' / 'memory' / 'pimc_embedding_usage.db'

    rel = _ServiceConfig({'usage_db': 'custom/ledger.sqlite'}, hermes_home=str(tmp_path / 'profile'))
    assert usage_path(rel) == tmp_path / 'profile' / 'custom' / 'ledger.sqlite'

    abs_target = tmp_path / 'explicit' / 'usage.db'
    assert usage_path(_ServiceConfig({'usage_db': str(abs_target)}, hermes_home=str(tmp_path / 'profile'))) == abs_target

    # Unbound hermes_home + empty usage_db -> unavailable, no file created, embedding unaffected
    unbound = _ServiceConfig({
        'provider': 'openai-compatible', 'base_url': 'https://api.voyageai.com/v1',
        'model': 'voyage-4-large', 'dimensions': 2, 'usage_db': '',
    }, hermes_home=None)
    assert usage_path(unbound) is None
    monkeypatch.setattr(config, 'post_json', lambda *_a: {
        'data': [{'embedding': [3.0, 4.0], 'index': 0}], 'usage': {'total_tokens': 12},
    })
    enc = Embeddings(unbound)
    assert enc.encode('unbound query') == pytest.approx([0.6, 0.8])
    st = enc.usage_status()
    assert st['enabled'] is True and st['available'] is False and st['ledger_path'] is None

    # usage_enabled: false -> never creates or reads DB
    disabled_db = tmp_path / 'must_not_exist.db'
    cfg_off = _voyage_cfg(tmp_path, usage_enabled=False, usage_db=str(disabled_db))
    enc_off = Embeddings(cfg_off)
    assert enc_off.encode('hello') == pytest.approx([0.6, 0.8])
    assert not disabled_db.exists()
    st_off = enc_off.usage_status()
    assert st_off['enabled'] is False and st_off['available'] is False


def test_voyage_single_and_batch_exact_tokens_and_missing_usage_fallback(tmp_path, monkeypatch):
    cfg = _voyage_cfg(tmp_path)
    responses = [
        {'data': [{'embedding': [3.0, 4.0], 'index': 0}], 'usage': {'total_tokens': 8}},
        {
            'data': [
                {'embedding': [3.0, 4.0], 'index': 0},
                {'embedding': [0.0, 5.0], 'index': 1},
                {'embedding': [5.0, 0.0], 'index': 2},
            ],
            'usage': {'total_tokens': 8},
        },
    ]
    monkeypatch.setattr(config, 'post_json', lambda *_a: responses.pop(0))
    enc = Embeddings(cfg)
    assert enc.encode('single item', source='search') == pytest.approx([0.6, 0.8])
    batch_vecs = enc.encode_batch(['one', 'two', 'three'], source='index')
    assert len(batch_vecs) == 3

    conn = sqlite3.connect(cfg['usage_db'])
    rows = conn.execute(
        'SELECT source, total_tokens, estimated_tokens, status, price_per_million_usd FROM embedding_usage ORDER BY id',
    ).fetchall()
    conn.close()
    assert rows == [
        ('search', 8, 0, 'ok', 0.12),
        ('index', 8, 0, 'ok', 0.12),
    ]
    st = enc.usage_status()
    assert st['available'] is True and st['usage_exact'] is True
    assert st['used_total_tokens'] == 16 and st['used_model_tokens'] == 16
    assert st['by_source'] == [
        {'source': 'index', 'tokens': 8, 'requests': 1},
        {'source': 'search', 'tokens': 8, 'requests': 1},
    ]

    # Upstream mock omitting `usage` -> estimated_tokens=1, usage_exact=False, no error
    monkeypatch.setattr(config, 'post_json', lambda *_a: {'data': [{'embedding': [3.0, 4.0], 'index': 0}]})
    assert enc.encode('fallback estimate text', source='drain') == pytest.approx([0.6, 0.8])
    st2 = enc.usage_status()
    assert st2['usage_exact'] is False
    assert st2['used_total_tokens'] > 16
    assert st2['last_source'] == 'drain'


def test_day_month_and_local_timezone_boundaries(tmp_path):
    cfg = _voyage_cfg(tmp_path, free_quota_tokens=1000)
    local_tz = datetime.now().astimezone().tzinfo

    nov_end = datetime(2026, 11, 30, 23, 59, 50, tzinfo=local_tz)
    dec_day1 = datetime(2026, 12, 1, 0, 0, 10, tzinfo=local_tz)
    dec_prev = datetime(2026, 12, 19, 23, 55, 0, tzinfo=local_tz)
    dec_today_a = datetime(2026, 12, 20, 0, 5, 0, tzinfo=local_tz)
    dec_today_b = datetime(2026, 12, 20, 14, 30, 0, tzinfo=local_tz).astimezone(timezone.utc)

    record_usage(cfg, model='voyage-4-large', total_tokens=120, source='reencode', now=nov_end)
    record_usage(cfg, model='voyage-4-large', total_tokens=80, source='index', now=dec_day1)
    record_usage(cfg, model='voyage-4-large', total_tokens=50, source='drain', now=dec_prev)
    record_usage(cfg, model='voyage-4-large', total_tokens=30, source='search', now=dec_today_a)
    record_usage(cfg, model='voyage-4-large', total_tokens=20, source='primer', now=dec_today_b)

    st = usage_status(cfg, now=datetime(2026, 12, 20, 18, 0, 0, tzinfo=local_tz))
    assert st['used_total_tokens'] == 300
    assert st['used_model_tokens'] == 300
    assert st['used_month_tokens'] == 180
    assert st['used_today_tokens'] == 50
    assert st['free_remaining_estimate'] == 700
    assert st['free_used_percent'] == pytest.approx(30.0)

    rep = usage_report(
        cfg['usage_db'], days=14, model='voyage-4-large', free_quota_tokens=1000,
        now=datetime(2026, 12, 20, 18, 0, 0, tzinfo=local_tz),
    )
    assert rep['daily'] == [
        {'day': '2026-12-19', 'tokens': 50, 'requests': 1, 'errors': 0},
        {'day': '2026-12-20', 'tokens': 50, 'requests': 2, 'errors': 0},
    ]


@pytest.mark.parametrize('tokens_used, expected_level, expected_alerts', [
    (0, 'normal', []),
    (49_999_999, 'normal', []),
    (50_000_000, 'notice', ['free_quota_25']),
    (50_000_001, 'notice', ['free_quota_25']),
    (99_999_999, 'notice', ['free_quota_25']),
    (100_000_000, 'warn', ['free_quota_25', 'free_quota_50']),
    (100_000_001, 'warn', ['free_quota_25', 'free_quota_50']),
    (179_999_999, 'warn', ['free_quota_25', 'free_quota_50']),
    (180_000_000, 'critical', ['free_quota_25', 'free_quota_50', 'free_quota_90']),
    (180_000_001, 'critical', ['free_quota_25', 'free_quota_50', 'free_quota_90']),
    (250_000_000, 'critical', ['free_quota_25', 'free_quota_50', 'free_quota_90']),
])
def test_alert_threshold_exact_boundaries(tmp_path, tokens_used, expected_level, expected_alerts):
    db_file = tmp_path / f'u_{tokens_used}.db'
    cfg = _voyage_cfg(tmp_path, usage_db=str(db_file), free_quota_tokens=200_000_000)
    record_usage(cfg, model='voyage-4-large', total_tokens=tokens_used, source='reencode')
    st = usage_status(cfg)
    assert st['alert_level'] == expected_level
    assert st['alerts'] == expected_alerts
    assert 0.0 <= st['free_used_percent'] <= 100.0
    assert st['free_remaining_estimate'] == max(0, 200_000_000 - tokens_used)


def test_billable_tokens_pricing_override_and_unknown_model(tmp_path):
    local_tz = datetime.now().astimezone().tzinfo
    last_month = datetime(2026, 11, 15, 12, 0, 0, tzinfo=local_tz)
    this_month = datetime(2026, 12, 10, 12, 0, 0, tzinfo=local_tz)
    now_dt = datetime(2026, 12, 20, 12, 0, 0, tzinfo=local_tz)

    cfg = _voyage_cfg(tmp_path, free_quota_tokens=200_000_000)
    assert PRICES_PER_MILLION['voyage-4-large'] == 0.12
    # 180M in Nov (all free) + 30M in Dec -> 20M free in Dec, 10M billable in Dec
    record_usage(cfg, model='voyage-4-large', total_tokens=180_000_000, source='reencode', now=last_month)
    record_usage(cfg, model='voyage-4-large', total_tokens=30_000_000, source='index', now=this_month)

    st = usage_status(cfg, now=now_dt)
    assert st['free_remaining_estimate'] == 0
    assert st['free_used_percent'] == 100.0
    assert st['billable_tokens_month'] == 10_000_000
    assert st['estimated_cost_month_usd'] == pytest.approx(1.2)
    assert st['estimated_cost_total_usd'] == pytest.approx(1.2)

    # Explicit price override
    st_override = usage_status(dict(cfg, price_per_million_usd=0.25), now=now_dt)
    assert st_override['price_per_million_usd'] == pytest.approx(0.25)
    assert st_override['estimated_cost_month_usd'] == pytest.approx(2.5)

    # Unknown model without explicit price -> cost is None, never guessed or NaN
    unk_db = tmp_path / 'unknown.db'
    unk_cfg = _voyage_cfg(tmp_path, usage_db=str(unk_db), model='custom-embed-x', free_quota_tokens=1_000)
    record_usage(unk_cfg, model='custom-embed-x', total_tokens=2_500, source='search', now=this_month)
    st_unk = usage_status(unk_cfg, now=now_dt)
    assert st_unk['price_per_million_usd'] is None
    assert st_unk['billable_tokens_month'] == 1_500
    assert st_unk['estimated_cost_month_usd'] is None
    assert st_unk['estimated_cost_total_usd'] is None


def test_monthly_budget_hard_stop_blocks_network_and_preserves_local(tmp_path, monkeypatch, caplog):
    cfg = _voyage_cfg(
        tmp_path,
        free_quota_tokens=1_000_000,
        monthly_budget_usd=0.12,  # 1M free + 1M billable @ $0.12/M = $0.12
        hard_stop=True,
    )
    calls = []

    def fake_post(service_cfg, path, payload):
        calls.append(payload)
        size = len(payload['input']) if isinstance(payload['input'], list) else 1
        return {
            'data': [{'embedding': [3.0, 4.0], 'index': i} for i in range(size)],
            'usage': {'total_tokens': 2_000_000},
        }

    monkeypatch.setattr(config, 'post_json', fake_post)
    enc = Embeddings(cfg)
    # First call succeeds and crosses budget (2M tokens -> 1M billable -> $0.12 >= $0.12)
    assert enc.encode('first allowed call') == pytest.approx([0.6, 0.8])
    assert len(calls) == 1

    st = enc.usage_status()
    assert st['budget_blocked'] is True
    assert st['alert_level'] == 'critical'
    assert 'budget_blocked' in st['alerts']

    # Subsequent encode & encode_batch must NOT call post_json and must return []
    calls.clear()
    caplog.clear()
    assert enc.encode('secret-text-blocked-single') == []
    assert enc.encode_batch(['secret-text-blocked-batch-1', 'secret-text-blocked-batch-2']) == []
    assert calls == []
    assert 'budget reached' in caplog.text
    assert 'secret-text-blocked' not in caplog.text

    # Disabling hard_stop or setting monthly_budget_usd=0 allows calls again
    enc_soft = Embeddings(dict(cfg, hard_stop=False))
    assert enc_soft.encode('allowed when hard_stop false') == pytest.approx([0.6, 0.8])
    assert len(calls) == 1

    # Local hash fallback is unaffected by remote budget ledger
    local_enc = Embeddings(dict(cfg, provider='local', model_dir=str(tmp_path / 'no_onnx')))
    assert local_enc.backend == 'local-hash-fallback'
    assert len(local_enc.encode('local text still works')) == 512


def test_http_429_timeout_and_parse_errors_are_sanitized(tmp_path, monkeypatch, caplog):
    secret_key = 'sk-' + 'voyage-test-canary'
    user_secret = 'user-private-message-canary-888'
    body_secret = 'upstream-raw-error-canary-777'
    monkeypatch.setenv('PIMC_TEST_VOYAGE_KEY', secret_key)

    cfg = _voyage_cfg(tmp_path)
    enc = Embeddings(cfg)

    # 1) HTTP 429 via real resilient_http.post_json
    def post_429(url, *, headers, **kwargs):
        req = config.httpx.Request('POST', url, headers=headers)
        return config.httpx.Response(
            429,
            json={'error': {'message': body_secret, 'code': 'rate_limit_exceeded'}},
            headers={'x-request-id': 'req_429_safe'},
            request=req,
        )

    monkeypatch.setattr(config.httpx, 'post', post_429)
    assert enc.encode(user_secret, source='search') == []

    # 2) Timeout via real resilient_http.post_json
    def post_timeout(*_a, **_kw):
        raise TimeoutError(f'timed out with {secret_key} and {user_secret}')

    monkeypatch.setattr(config.httpx, 'post', post_timeout)
    assert enc.encode_batch([user_secret], source='drain') == []

    # 3) Malformed 200 payload (missing vectors)
    def post_bad(url, *, headers, **kwargs):
        req = config.httpx.Request('POST', url, headers=headers)
        return config.httpx.Response(200, json={'unexpected': body_secret}, request=req)

    monkeypatch.setattr(config.httpx, 'post', post_bad)
    assert enc.encode(user_secret, source='index') == []

    # Old error (> 24h ago) should not be counted in 24h metrics
    record_usage(
        cfg, model='voyage-4-large', total_tokens=0, source='search',
        status='error', error_code='http_429', now=datetime.now().timestamp() - 90_000,
    )

    st = enc.usage_status()
    assert st['used_total_tokens'] == 0
    assert st['estimated_cost_month_usd'] == 0.0
    assert st['error_count_24h'] == 3
    assert st['http_429_count_24h'] == 1
    assert st['last_error'] == 'invalid_response'

    raw_bytes = Path(cfg['usage_db']).read_bytes().decode('utf-8', errors='replace')
    combined = raw_bytes + json.dumps(st) + caplog.text
    for canary in (secret_key, user_secret, body_secret, 'PIMC_TEST_VOYAGE_KEY'):
        assert canary not in combined


def test_ledger_write_failures_corrupt_or_locked_never_break_embeddings(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(config, 'post_json', lambda *_a: {
        'data': [{'embedding': [3.0, 4.0], 'index': 0}], 'usage': {'total_tokens': 10},
    })

    # Case 1: Parent path is a regular file (unwritable path)
    blocker = tmp_path / 'file_not_dir'
    blocker.write_text('blocking file', encoding='utf-8')
    cfg_bad_path = _voyage_cfg(tmp_path, usage_db=str(blocker / 'usage.db'))
    enc1 = Embeddings(cfg_bad_path)
    assert enc1.encode('still works') == pytest.approx([0.6, 0.8])
    assert enc1.usage_status()['available'] is False

    # Case 2: Corrupted non-SQLite file
    corrupt = tmp_path / 'corrupt.db'
    corrupt.write_bytes(b'not a sqlite database header at all!')
    cfg_corrupt = _voyage_cfg(tmp_path, usage_db=str(corrupt))
    enc2 = Embeddings(cfg_corrupt)
    assert enc2.encode('still works on corrupt db') == pytest.approx([0.6, 0.8])
    assert enc2.usage_status()['available'] is False

    # Case 3: Exclusively locked SQLite database with tiny timeout monkeypatched
    locked_db = tmp_path / 'locked.db'
    locker = sqlite3.connect(str(locked_db))
    locker.execute('PRAGMA locking_mode=EXCLUSIVE')
    locker.execute('BEGIN EXCLUSIVE')
    locker.execute('CREATE TABLE t(x INT)')
    orig_connect = sqlite3.connect
    monkeypatch.setattr('pimc.usage_store.sqlite3.connect', lambda p, **_kw: orig_connect(p, timeout=0.01))
    try:
        cfg_locked = _voyage_cfg(tmp_path, usage_db=str(locked_db))
        enc3 = Embeddings(cfg_locked)
        assert enc3.encode('still works when locked') == pytest.approx([0.6, 0.8])
    finally:
        locker.rollback()
        locker.close()
    assert 'ledger write failed' in caplog.text


def test_concurrent_thread_and_multiprocess_writes(tmp_path):
    db_file = tmp_path / 'concurrent.db'
    cfg = _voyage_cfg(tmp_path, usage_db=str(db_file))

    def thread_worker(idx):
        for _ in range(12):
            record_usage(cfg, model='voyage-4-large', total_tokens=5, source=f'src_{idx % 3}')

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(thread_worker, range(6)))

    # Also spawn 2 concurrent external Python processes writing to the same WAL DB
    import os
    child_env = os.environ.copy()
    child_env['PYTHONPATH'] = os.pathsep.join(p for p in sys.path if p)
    child_code = (
        'import sys; '
        'from pimc.usage import record_usage; '
        'cfg = {"usage_enabled": True, "usage_db": sys.argv[1]}; '
        '[record_usage(cfg, model="voyage-4-large", total_tokens=10, source="reencode") for _ in range(15)]'
    )
    procs = [
        subprocess.Popen([sys.executable, '-c', child_code, str(db_file)], env=child_env)
        for _ in range(2)
    ]
    for proc in procs:
        assert proc.wait(timeout=20) == 0

    st = usage_status(cfg)
    # 6 * 12 * 5 (=360) + 2 * 15 * 10 (=300) = 660 tokens
    assert st['available'] is True
    assert st['used_total_tokens'] == 660


def test_commands_ctx_status_ctx_embed_and_callsite_sources(tmp_path, monkeypatch):
    usage_db = tmp_path / 'cmd_usage.db'
    monkeypatch.setattr(config, 'post_json', lambda _cfg, _p, payload: {
        'data': [
            {'embedding': [3.0, 4.0], 'index': i}
            for i in range(len(payload['input']) if isinstance(payload['input'], list) else 1)
        ],
        'usage': {'total_tokens': 11},
    })

    engine = PiMagicContextEngine(
        tmp_path / 'ctx.db',
        embedding={
            'provider': 'openai-compatible',
            'base_url': 'https://api.voyageai.com/v1',
            'api_key_env': 'PIMC_TEST_VOYAGE_KEY',
            'model': 'voyage-4-large',
            'dimensions': 2,
            'usage_db': str(usage_db),
        },
        dreamer={'enabled': False},
    )
    try:
        engine.on_session_start('s-usage', scope_key='proj-usage')
        # Preserve legacy Embeddings.status() exact keys
        assert set(engine.store.embeddings.status().keys()) == {'backend', 'embedding_model_id'}

        with engine.store.lock, engine.store.db:
            engine.store.db.execute(
                "INSERT INTO memories(scope_key,category,content,importance,created_at,updated_at) VALUES('proj-usage','fact','alpha memory',0.9,1,1)",
            )

        # Trigger index, search, primer, and drain call sites
        search_index.index_vectors(engine.store, engine.scope, engine.project)
        search.search(engine.store, engine.scope, engine.project, 'alpha', 5)
        primer_vectors(engine.store.embeddings, [
            {'query': 'alpha q1', 'compartment_id': 1},
            {'query': 'alpha q2', 'compartment_id': 2},
        ], project=engine.project)

        with engine.store.lock, engine.store.db:
            engine.store.db.execute("UPDATE memories SET embedding=NULL WHERE scope_key='proj-usage'")
        drain_res = embed_drain.drain(engine)
        assert drain_res['queued'] is True
        engine.runtime.index_pool.submit(lambda: None).result(timeout=10)

        ctx_raw = commands.dispatch(engine, 'ctx-status', '')
        ctx_obj = json.loads(ctx_raw)
        assert 'PIMC_TEST_VOYAGE_KEY' not in ctx_raw
        assert 'api.voyageai.com' not in ctx_raw
        usage_block = ctx_obj['embedding']['usage']
        assert usage_block['available'] is True
        assert usage_block['dashboard_url'] == DASHBOARD_URL
        assert {item['source'] for item in usage_block['by_source']} == {'search', 'index', 'primer', 'drain'}
        assert usage_block['used_total_tokens'] == 44

        embed_raw = commands.dispatch(engine, 'ctx-embed', 'status')
        embed_obj = json.loads(embed_raw)
        for required_key in ('authorized', 'backend', 'fingerprint', 'memories', 'compartments', 'chapter_chunks'):
            assert required_key in embed_obj
        assert embed_obj['usage']['used_total_tokens'] == 44
    finally:
        engine.close()


def test_reencode_script_records_source_and_honors_max_tokens_and_max_cost(tmp_path, monkeypatch, capsys):
    reencode_path = Path(os.getenv('PIMC_REENCODE_SCRIPT', '')).expanduser()
    if not reencode_path.is_file():
        pytest.skip('Set PIMC_REENCODE_SCRIPT to the optional offline re-encoding script')
    spec = importlib.util.spec_from_file_location('reencode_mod', reencode_path)
    reencode_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reencode_mod)

    home = tmp_path / 'hermes_home'
    (home / 'memory').mkdir(parents=True)
    (home / 'config.yaml').write_text('''pimc:
  embedding:
    provider: openai-compatible
    base_url: https://api.voyageai.com/v1
    api_key_env: VOYAGE_API_KEY
    model: voyage-4-large
    dimensions: 2
    free_quota_tokens: 100
''', encoding='utf-8')

    pimc_db = tmp_path / 'pimc_context.db'
    state_db = tmp_path / 'state.db'
    e = PiMagicContextEngine(pimc_db, dreamer={'enabled': False})
    try:
        e.on_session_start('s-re', scope_key='proj-re')
        with e.store.lock, e.store.db:
            for idx in range(5):
                e.store.db.execute(
                    "INSERT INTO memories(scope_key,category,content,importance,created_at,updated_at) VALUES('proj-re','fact',?,0.8,1,1)",
                    (f'secret-memory-row-{idx}',),
                )
    finally:
        e.close()
    sconn = sqlite3.connect(state_db)
    sconn.execute('CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT)')
    sconn.close()

    http_calls = []

    def fake_post(_cfg, _path, payload):
        http_calls.append(payload)
        n = len(payload['input'])
        return {
            'data': [{'embedding': [3.0, 4.0], 'index': i} for i in range(n)],
            'usage': {'total_tokens': 60},
        }

    monkeypatch.setattr(config, 'post_json', fake_post)

    # 1) --max-tokens=60 stops after batch 1 (batch_size=2 -> 1 HTTP call, 60 tokens)
    summary1 = reencode_mod.main([
        '--db', str(pimc_db), '--state-db', str(state_db), '--home', str(home),
        '--tables', 'memories', '--batch-size', '2', '--max-tokens', '60',
    ])
    assert len(http_calls) == 1
    assert summary1['processed'] == 2 and summary1['updated'] == 2
    assert summary1['usage_tokens'] == 60
    assert summary1['stopped_reason'] == 'max_tokens_reached'

    # 2) Next run crosses 100 free_quota_tokens on batch 1 (60 + 60 = 120 -> 20 billable -> $0.0000024)
    #    --max-cost-usd=0.000001 stops immediately after that batch without encoding remaining row!
    summary2 = reencode_mod.main([
        '--db', str(pimc_db), '--state-db', str(state_db), '--home', str(home),
        '--tables', 'memories', '--batch-size', '2', '--max-cost-usd', '0.000001',
    ])
    assert len(http_calls) == 2
    assert summary2['processed'] == 2 and summary2['updated'] == 2
    assert summary2['stopped_reason'] == 'max_cost_usd_reached'
    assert summary2['free_remaining_estimate'] == 0

    out = capsys.readouterr().out
    assert 'secret-memory-row' not in out
    assert 'VOYAGE_API_KEY' not in out

    rep = usage_report(home / 'memory' / 'pimc_embedding_usage.db', model='voyage-4-large', free_quota_tokens=100)
    assert rep['by_source'] == [{'source': 'reencode', 'tokens': 120, 'requests': 2}]
