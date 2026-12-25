"""Regression tests for redacted quantitative PiMC Dreamer / ResilientHTTP diagnostics."""
import logging
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from pimc import config, dreamer, resilient_http
from pimc.embeddings import Embeddings
from pimc.http_diagnostics import DiagnosticThrottle
from pimc.http_sanitize import extract_request_id, safe_host, safe_model, safe_project
from pimc.store import Store, dump


QQ_GROUP_PROJECT = '["qq:group:100000002",false,true]'
QQ_GROUP_SCOPE = 'qq:group:100000002'
SECRET_KEY = 'sk-' + 'dummy-canary-' + 'x' * 16
PROMPT_CANARY = 'PROMPT_SYSTEM_CANARY_DO_NOT_LOG'
USER_CANARY = '群聊用户隐私正文_绝不可落盘_100000002'
RAW_BODY_CANARY = 'RAW_UPSTREAM_RESPONSE_BODY_CANARY_9911'


def _kv_map(line: str) -> dict[str, str]:
    _, _, tail = line.partition('|')
    result = {}
    for token in tail.strip().split():
        if '=' in token:
            k, v = token.split('=', 1)
            result[k] = v
    return result


@pytest.fixture
def qq_dreamer(monkeypatch):
    monkeypatch.setenv('PIMC_DIAG_TEST_KEY', SECRET_KEY)
    monkeypatch.setattr(resilient_http.time, 'sleep', lambda _d: None)
    store = Store(embeddings=Embeddings({'provider': 'off'}))
    store.bind(QQ_GROUP_SCOPE, 'sid-qq-100000002')
    with store.db:
        store.db.execute(
            'UPDATE session_meta SET authorized_project=? WHERE scope_key=?',
            (QQ_GROUP_PROJECT, QQ_GROUP_SCOPE),
        )
        store.db.execute(
            '''INSERT INTO compartments(scope_key,start_tag,end_tag,title,p1,status,facts,created_at)
               VALUES(?,848,900,?,?,'materialized',?,1000)''',
            (QQ_GROUP_SCOPE, f'章节标题 {USER_CANARY}', f'章节摘要 {USER_CANARY}',
             dump([f'群聊事实 {USER_CANARY}'])),
        )
    cfg = {
        'model': 'dream-primary',
        'base_url': 'https://api.provider.invalid/v1',
        'api_key_env': 'PIMC_DIAG_TEST_KEY',
        'timeout_s': 5.0,
    }
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            yield dreamer.Dreamer(store, cfg, pool), store
    finally:
        store.close()


def _assert_no_canaries(caplog, *extra_canaries):
    combined = caplog.text + ' '.join(r.getMessage() for r in caplog.records)
    for rec in caplog.records:
        assert rec.exc_info is None
    for secret in (
        SECRET_KEY, 'PIMC_DIAG_TEST_KEY', 'Bearer', PROMPT_CANARY,
        USER_CANARY, RAW_BODY_CANARY, 'Consolidate durable project memories',
        *extra_canaries,
    ):
        assert secret not in combined


def test_dreamer_http_402_logs_redacted_warning_at_info_level(qq_dreamer, monkeypatch, caplog):
    worker, store = qq_dreamer

    def fake_post(url, **kwargs):
        assert kwargs['headers']['Authorization'] == f'Bearer {SECRET_KEY}'
        return httpx.Response(
            402,
            headers={'X-Request-Id': 'req_402_acct_9f8e'},
            json={
                'error': {
                    'code': 'insufficient_balance',
                    'message': f'Account balance exhausted for {SECRET_KEY}; echo={USER_CANARY} {RAW_BODY_CANARY}',
                },
            },
            request=httpx.Request('POST', url, headers=kwargs['headers']),
        )

    monkeypatch.setattr(config.httpx, 'post', fake_post)
    with caplog.at_level(logging.INFO):
        result = worker.run_task('consolidate', QQ_GROUP_PROJECT, manual=False)

    assert result['state'] == 'skipped' and result['reason'] == 'llm_unavailable'
    assert not store.meta(QQ_GROUP_SCOPE)['last_dreamed_tag']
    assert len(caplog.records) == 3
    assert all(r.levelno == logging.WARNING for r in caplog.records)

    attempt_line, exhausted_line, dream_line = [r.getMessage() for r in caplog.records]
    assert attempt_line.startswith('PiMC LLM request failed |')
    assert exhausted_line.startswith('PiMC LLM models exhausted |')
    assert dream_line.startswith('PiMC dream diagnostic |')

    attempt_kv = _kv_map(attempt_line)
    assert attempt_kv['caller'] == 'dreamer'
    assert attempt_kv['task'] == 'consolidate'
    assert attempt_kv['project'] == 'qq:group:100000002'
    assert attempt_kv['stage'] == 'http'
    assert attempt_kv['model'] == 'dream-primary'
    assert attempt_kv['host'] == 'api.provider.invalid'
    assert attempt_kv['attempt'] == '1'
    assert attempt_kv['http_status'] == '402'
    assert attempt_kv['error_code'] == 'insufficient_balance'
    assert attempt_kv['request_id'] == 'req_402_acct_9f8e'
    assert int(attempt_kv['elapsed_ms']) >= 0
    assert int(attempt_kv['payload_chars']) > 100
    assert int(attempt_kv['response_chars']) > 20
    assert attempt_kv['retry'] == 'give_up'
    assert attempt_kv['fallback'] == 'exhausted(1/1)'

    dream_kv = _kv_map(dream_line)
    assert dream_kv['skip_reason'] == 'llm_unavailable'
    assert dream_kv['stage'] == 'exhausted'
    assert dream_kv['last_stage'] == 'http'
    assert dream_kv['http_status'] == '402'
    assert dream_kv['error_code'] == 'insufficient_balance'
    assert dream_kv['request_id'] == 'req_402_acct_9f8e'
    _assert_no_canaries(caplog)


@pytest.mark.parametrize('status_code,provider_code,expected_code', [
    (429, 'rate_limit_exceeded', 'rate_limit_exceeded'),
    (500, 'UNTRUSTED_SECRET_CODE_sk-' + 'example1', 'internal_server_error'),
    (502, None, 'bad_gateway'),
    (503, 'overloaded_error', 'overloaded_error'),
])
def test_http_429_and_5xx_retries_log_each_backoff_and_exhaustion(
    qq_dreamer, monkeypatch, caplog, status_code, provider_code, expected_code,
):
    worker, _ = qq_dreamer
    sleeps = []
    monkeypatch.setattr(resilient_http.time, 'sleep', sleeps.append)

    def fake_post(url, **kwargs):
        err_obj = {'message': f'{RAW_BODY_CANARY} {SECRET_KEY}'}
        if provider_code is not None:
            err_obj['code'] = provider_code
        return httpx.Response(
            status_code,
            headers={'openai-request-id': f'req_{status_code}_trace'},
            json={'error': err_obj},
            request=httpx.Request('POST', url),
        )

    monkeypatch.setattr(config.httpx, 'post', fake_post)
    with caplog.at_level(logging.INFO):
        result = worker.run_task('consolidate', QQ_GROUP_PROJECT, manual=True)

    assert result['state'] == 'skipped' and result['reason'] == 'llm_unavailable'
    assert sleeps == [1.5, 4.0]
    attempt_lines = [r.getMessage() for r in caplog.records if 'PiMC LLM request failed' in r.getMessage()]
    assert len(attempt_lines) == 3
    parsed = [_kv_map(line) for line in attempt_lines]
    assert [p['attempt'] for p in parsed] == ['1', '2', '3']
    assert [p['retry'] for p in parsed] == ['backoff_1.5s', 'backoff_4.0s', 'give_up']
    assert all(p['stage'] == 'http' and p['http_status'] == str(status_code) for p in parsed)
    assert all(p['error_code'] == expected_code for p in parsed)
    assert all(p['request_id'] == f'req_{status_code}_trace' for p in parsed)
    _assert_no_canaries(caplog, 'UNTRUSTED_SECRET_CODE')


@pytest.mark.parametrize('exc_factory,expected_stage,expected_exc,expected_code', [
    (lambda: httpx.ReadTimeout(f'read timed out {SECRET_KEY} {USER_CANARY}'),
     'timeout', 'ReadTimeout', 'read_timeout'),
    (lambda: httpx.ConnectTimeout(f'connect timed out {SECRET_KEY}'),
     'timeout', 'ConnectTimeout', 'connect_timeout'),
    (lambda: httpx.ConnectError(f'connection refused {SECRET_KEY} {USER_CANARY}'),
     'transport', 'ConnectError', 'connect_error'),
    (lambda: ConnectionResetError(f'peer reset {SECRET_KEY} {RAW_BODY_CANARY}'),
     'transport', 'ConnectionResetError', 'connection_reset'),
])
def test_transport_and_timeout_errors_log_class_and_stage_without_exception_text(
    qq_dreamer, monkeypatch, caplog, exc_factory, expected_stage, expected_exc, expected_code,
):
    worker, _ = qq_dreamer

    def fake_post(url, **kwargs):
        raise exc_factory()

    monkeypatch.setattr(config.httpx, 'post', fake_post)
    with caplog.at_level(logging.INFO):
        result = worker.run_task('consolidate', QQ_GROUP_PROJECT, manual=True)

    assert result['state'] == 'skipped' and result['reason'] == 'llm_unavailable'
    attempt_kvs = [
        _kv_map(r.getMessage()) for r in caplog.records
        if r.getMessage().startswith('PiMC LLM request failed')
    ]
    assert len(attempt_kvs) == 3
    assert [k['attempt'] for k in attempt_kvs] == ['1', '2', '3']
    for kv in attempt_kvs:
        assert kv['stage'] == expected_stage
        assert kv['http_status'] == 'none'
        assert kv['exc'] == expected_exc
        assert kv['error_code'] == expected_code

    dream_kv = _kv_map(caplog.records[-1].getMessage())
    assert dream_kv['stage'] == 'exhausted'
    assert dream_kv['last_stage'] == expected_stage
    assert dream_kv['exc'] == expected_exc
    assert dream_kv['error_code'] == expected_code
    _assert_no_canaries(caplog)


@pytest.mark.parametrize('raw_mode', ['malformed_content', 'non_json_http_body'])
def test_malformed_json_logs_only_malformed_json_and_response_chars(
    qq_dreamer, monkeypatch, caplog, raw_mode,
):
    worker, _ = qq_dreamer
    bad_text = f'<think>{USER_CANARY}</think>not-json {RAW_BODY_CANARY} {SECRET_KEY}'

    def fake_post(url, **kwargs):
        if raw_mode == 'non_json_http_body':
            return httpx.Response(200, text=bad_text, headers={'cf-ray': '8899aabbcc-TPE'},
                                  request=httpx.Request('POST', url))
        return httpx.Response(
            200,
            headers={'x-request-id': 'req_decode_77'},
            json={'choices': [{'message': {'content': bad_text}}]},
            request=httpx.Request('POST', url),
        )

    monkeypatch.setattr(config.httpx, 'post', fake_post)
    with caplog.at_level(logging.INFO):
        result = worker.run_task('consolidate', QQ_GROUP_PROJECT, manual=True)

    assert result['state'] == 'skipped' and result['reason'] == 'llm_unavailable'
    attempt_kvs = [
        _kv_map(r.getMessage()) for r in caplog.records
        if r.getMessage().startswith('PiMC LLM request failed')
    ]
    assert len(attempt_kvs) == 2
    assert [k['retry'] for k in attempt_kvs] == ['repair_1/1', 'repair_exhausted']
    for kv in attempt_kvs:
        assert kv['stage'] == 'decode'
        assert kv['http_status'] == '200'
        assert kv['exc'] == '_Malformed'
        assert kv['error_code'] == 'malformed_json'
        assert kv['response_chars'] == str(len(bad_text))
    _assert_no_canaries(caplog)


def test_validation_error_logs_safe_type_and_reason_without_user_or_response_body(
    qq_dreamer, monkeypatch, caplog,
):
    # Part 1: Validator inside chat_json_resilient (repair + hostile dynamic ValueError / KeyError).
    cfg = {
        'model': 'val-model',
        'base_url': 'https://validator.invalid/v1',
        'api_key_env': 'PIMC_DIAG_TEST_KEY',
    }
    monkeypatch.setattr(
        config.httpx, 'post',
        lambda url, **kw: httpx.Response(
            200,
            headers={'x-request-id': 'req_val_01'},
            json={'choices': [{'message': {'content': dump({
                'operations': [],
                'leaked_field': f'{USER_CANARY} {RAW_BODY_CANARY}',
            })}}]},
            request=httpx.Request('POST', url),
        ),
    )
    calls = 0

    def strict_validate(reply):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ValueError('expected 1..4 chapters')
        raise ValueError(f'Dynamic failure echoing {USER_CANARY} {RAW_BODY_CANARY} {SECRET_KEY}')

    with caplog.at_level(logging.INFO):
        with pytest.raises(config.APIError):
            resilient_http.chat_json_resilient(
                cfg, PROMPT_CANARY, {'user': USER_CANARY}, strict_validate,
            )

    val_kvs = [
        _kv_map(r.getMessage()) for r in caplog.records
        if r.getMessage().startswith('PiMC LLM request failed')
    ]
    assert len(val_kvs) == 2
    assert val_kvs[0]['stage'] == 'validate'
    assert val_kvs[0]['exc'] == 'ValueError'
    assert val_kvs[0]['error_code'] == 'expected_1_to_4_chapters'
    assert val_kvs[0]['retry'] == 'repair_1/1'
    assert val_kvs[1]['stage'] == 'validate'
    assert val_kvs[1]['exc'] == 'ValueError'
    assert val_kvs[1]['error_code'] == 'schema_validation_failed(keys=operations,extra=1)'
    assert val_kvs[1]['retry'] == 'repair_exhausted'
    _assert_no_canaries(caplog, 'leaked_field')

    # Part 2: KeyError with untrusted key vs known schema key.
    caplog.clear()
    with caplog.at_level(logging.INFO):
        with pytest.raises(config.APIError):
            resilient_http.chat_json_resilient(
                cfg, PROMPT_CANARY, {'user': USER_CANARY},
                lambda _r: (_ for _ in ()).throw(KeyError(f'untrusted_{USER_CANARY}')),
            )
    key_kvs = [
        _kv_map(r.getMessage()) for r in caplog.records
        if r.getMessage().startswith('PiMC LLM request failed')
    ]
    assert all(k['exc'] == 'KeyError' and k['error_code'] == 'missing_key' for k in key_kvs)
    _assert_no_canaries(caplog, 'untrusted_')

    # Part 3: Dreamer post-ask plan validation failure (skipped / invalid_response).
    caplog.clear()
    worker, _ = qq_dreamer
    monkeypatch.setattr(
        config.httpx, 'post',
        lambda url, **kw: httpx.Response(
            200,
            headers={'x-request-id': 'req_dream_plan_bad'},
            json={'choices': [{'message': {'content': dump({
                'operations': [{'action': 'delete', 'content': USER_CANARY}],
            })}}]},
            request=httpx.Request('POST', url),
        ),
    )
    with caplog.at_level(logging.INFO):
        outcome = worker.run_task('consolidate', QQ_GROUP_PROJECT, manual=True)

    assert outcome['state'] == 'skipped' and outcome['reason'] == 'invalid_response'
    assert len(caplog.records) == 1
    dream_kv = _kv_map(caplog.records[0].getMessage())
    assert dream_kv['skip_reason'] == 'invalid_response'
    assert dream_kv['stage'] == 'validate'
    assert dream_kv['exc'] == 'ValueError'
    assert dream_kv['error_code'] == 'invalid_action'
    assert dream_kv['request_id'] == 'req_dream_plan_bad'
    _assert_no_canaries(caplog)


def test_all_fallbacks_exhausted_across_mixed_stages_and_recovery(qq_dreamer, monkeypatch, caplog):
    worker, _ = qq_dreamer
    worker.update_config(dict(worker.cfg, fallback_models=['dream-backup-1', 'dream-backup-2']))

    def fake_post(url, **kwargs):
        model = kwargs['json']['model']
        if model == 'dream-primary':
            return httpx.Response(
                402,
                headers={'x-request-id': 'req_m1_402'},
                json={'error': {'code': 'payment_required', 'message': SECRET_KEY}},
                request=httpx.Request('POST', url),
            )
        if model == 'dream-backup-1':
            return httpx.Response(
                200,
                headers={'x-request-id': 'req_m2_badjson'},
                json={'choices': [{'message': {'content': f'broken json {RAW_BODY_CANARY}'}}]},
                request=httpx.Request('POST', url),
            )
        raise httpx.ReadTimeout(f'backup-2 timed out {SECRET_KEY}')

    monkeypatch.setattr(config.httpx, 'post', fake_post)
    with caplog.at_level(logging.INFO):
        outcome = worker.run_task('consolidate', QQ_GROUP_PROJECT, manual=True)

    assert outcome['state'] == 'skipped' and outcome['reason'] == 'llm_unavailable'
    attempt_kvs = [
        _kv_map(r.getMessage()) for r in caplog.records
        if r.getMessage().startswith('PiMC LLM request failed')
    ]
    # m1: 1 (402), m2: 2 (decode + repair), m3: 3 (timeout + 2 retries) => 6 total attempts
    assert len(attempt_kvs) == 6
    assert [k['attempt'] for k in attempt_kvs] == ['1', '2', '3', '4', '5', '6']
    assert [k['model'] for k in attempt_kvs] == [
        'dream-primary',
        'dream-backup-1', 'dream-backup-1',
        'dream-backup-2', 'dream-backup-2', 'dream-backup-2',
    ]
    assert attempt_kvs[0]['fallback'] == 'next_model(1/3)'
    assert attempt_kvs[1]['fallback'] == 'active(2/3)'
    assert attempt_kvs[2]['fallback'] == 'next_model(2/3)'
    assert attempt_kvs[5]['fallback'] == 'exhausted(3/3)'

    exhausted_kv = _kv_map(caplog.records[-2].getMessage())
    assert exhausted_kv['stage'] == 'exhausted'
    assert exhausted_kv['last_stage'] == 'timeout'
    assert exhausted_kv['model'] == 'dream-backup-2'
    assert exhausted_kv['attempt'] == '6'
    assert exhausted_kv['models_tried'] == '3/3'
    assert exhausted_kv['fallback'] == 'exhausted(3/3)'

    dream_kv = _kv_map(caplog.records[-1].getMessage())
    assert dream_kv['skip_reason'] == 'llm_unavailable'
    assert dream_kv['stage'] == 'exhausted'
    assert dream_kv['last_stage'] == 'timeout'
    assert dream_kv['model'] == 'dream-backup-2'
    _assert_no_canaries(caplog)


def test_60s_idle_background_retries_are_rate_limited_without_hiding_new_errors(
    qq_dreamer, monkeypatch, caplog,
):
    worker, _ = qq_dreamer
    now = [1000.0]
    worker._diag_throttle = DiagnosticThrottle(window_s=300.0, clock=lambda: now[0])
    mode = ['402']

    def fake_post(url, **kwargs):
        if mode[0] == '402':
            return httpx.Response(
                402, json={'error': {'code': 'insufficient_quota', 'message': SECRET_KEY}},
                request=httpx.Request('POST', url),
            )
        raise httpx.ConnectError(f'network unreachable {SECRET_KEY}')

    monkeypatch.setattr(config.httpx, 'post', fake_post)

    with caplog.at_level(logging.INFO):
        # t=1000s: initial background failure logs full diagnostics (3 records).
        r1 = worker.run_task('consolidate', QQ_GROUP_PROJECT, manual=False)
        assert r1['reason'] == 'llm_unavailable' and len(caplog.records) == 3

        # t=1060s & t=1120s: identical 60s idle retries are suppressed (no log spam).
        caplog.clear()
        now[0] = 1060.0
        assert worker.run_task('consolidate', QQ_GROUP_PROJECT, manual=False)['reason'] == 'llm_unavailable'
        now[0] = 1120.0
        assert worker.run_task('consolidate', QQ_GROUP_PROJECT, manual=False)['reason'] == 'llm_unavailable'
        assert len(caplog.records) == 0

        # t=1150s: manual /ctx-dream always logs immediately even during cooldown.
        now[0] = 1150.0
        assert worker.run_task('consolidate', QQ_GROUP_PROJECT, manual=True)['reason'] == 'llm_unavailable'
        assert len(caplog.records) == 3

        # t=1180s: background failure changes from HTTP 402 to ConnectError -> flushes immediately with suppressed_repeats=2!
        caplog.clear()
        now[0] = 1180.0
        mode[0] = 'connect_error'
        assert worker.run_task('consolidate', QQ_GROUP_PROJECT, manual=False)['reason'] == 'llm_unavailable'
        assert len(caplog.records) == 5  # 3 connect retries + 1 exhausted + 1 dream diagnostic
        dream_kv = _kv_map(caplog.records[-1].getMessage())
        assert dream_kv['last_stage'] == 'transport'
        assert dream_kv['exc'] == 'ConnectError'
        assert dream_kv['suppressed_repeats'] == '2'

        # t=1240s: identical ConnectError within new 300s window is suppressed.
        caplog.clear()
        now[0] = 1240.0
        assert worker.run_task('consolidate', QQ_GROUP_PROJECT, manual=False)['reason'] == 'llm_unavailable'
        assert len(caplog.records) == 0

        # t=1485s (>300s since 1180s): window elapsed -> logs again with suppressed_repeats=1.
        now[0] = 1485.0
        assert worker.run_task('consolidate', QQ_GROUP_PROJECT, manual=False)['reason'] == 'llm_unavailable'
        assert len(caplog.records) == 5
        assert _kv_map(caplog.records[-1].getMessage())['suppressed_repeats'] == '1'

    _assert_no_canaries(caplog)


def test_url_header_model_and_project_sanitizers_strip_all_secrets():
    assert safe_host('https://user:secret-pass@Api.OpenAI.com:8443/v1/sk-' + 'example1?key=secret#tok') == 'api.openai.com:8443'
    assert safe_host('ftp://api.openai.com/v1') == 'none'
    assert safe_host('') == 'none'
    assert safe_model('deepseek/deepseek-chat-v3') == 'deepseek/deepseek-chat-v3'
    assert safe_model(f'Bearer {SECRET_KEY}') == 'redacted_model'
    assert safe_project(QQ_GROUP_PROJECT) == 'qq:group:100000002'
    assert safe_project(f'["qq:private:{SECRET_KEY}",true,true]') == 'redacted_project'

    clean_resp = httpx.Response(429, headers={'X-Request-Id': 'req_clean_12345'})
    assert extract_request_id(clean_resp, SECRET_KEY) == 'req_clean_12345'
    poisoned_resp = httpx.Response(429, headers={'X-Request-Id': f'req_{SECRET_KEY}'})
    assert extract_request_id(poisoned_resp, SECRET_KEY) == 'redacted'


def test_http_400_format_downgrade_missing_base_url_and_curate_task_diagnostics(
    qq_dreamer, monkeypatch, caplog,
):
    worker, store = qq_dreamer
    # Seed two same-category non-personal memories so curate calls worker.ask().
    with store.db:
        store.db.executemany(
            '''INSERT INTO memories(scope_key,content,category,importance,status,created_at,updated_at)
               VALUES(?,?,'architecture',0.6,'active',1,1)''',
            [(QQ_GROUP_PROJECT, 'Service layer uses SQLite WAL'),
             (QQ_GROUP_PROJECT, 'SQLite WAL backs service layer')],
        )

    calls = 0

    def fake_post(url, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            assert 'response_format' in kwargs['json']
            return httpx.Response(
                400,
                headers={'x-request-id': 'req_400_fmt'},
                json={'error': {'code': 'invalid_response_format', 'message': SECRET_KEY}},
                request=httpx.Request('POST', url),
            )
        assert 'response_format' not in kwargs['json']
        return httpx.Response(
            200,
            headers={'x-request-id': 'req_200_proxy_err'},
            json={'error': {'code': 'insufficient_quota', 'message': f'{RAW_BODY_CANARY} {SECRET_KEY}'}},
            request=httpx.Request('POST', url),
        )

    monkeypatch.setattr(config.httpx, 'post', fake_post)
    with caplog.at_level(logging.INFO):
        res = worker.run_task('curate', QQ_GROUP_PROJECT, manual=True)

    assert res['state'] == 'skipped' and res['reason'] == 'llm_unavailable'
    attempt_kvs = [
        _kv_map(r.getMessage()) for r in caplog.records
        if r.getMessage().startswith('PiMC LLM request failed')
    ]
    # Try 1: 400 drop_response_format -> Try 2: 200 wrapped quota error (repair_1/1) -> Try 3: repair also 200 wrapped quota error
    assert len(attempt_kvs) == 3
    assert attempt_kvs[0]['task'] == 'curate'
    assert attempt_kvs[0]['http_status'] == '400'
    assert attempt_kvs[0]['error_code'] == 'invalid_response_format'
    assert attempt_kvs[0]['retry'] == 'drop_response_format'
    assert attempt_kvs[1]['stage'] == 'decode'
    assert attempt_kvs[1]['error_code'] == 'insufficient_quota'
    _assert_no_canaries(caplog)

    # Preflight missing base_url diagnostic (model set without valid base_url).
    caplog.clear()
    worker.update_config({'model': 'unmapped-provider/dream-x', 'base_url': None})
    with caplog.at_level(logging.INFO):
        res_offline = worker.run_task('consolidate', QQ_GROUP_PROJECT, manual=True)
    assert res_offline['state'] == 'skipped' and res_offline['reason'] == 'llm_unavailable'
    dream_kv = _kv_map(caplog.records[-1].getMessage())
    assert dream_kv['last_stage'] == 'transport'
    assert dream_kv['error_code'] == 'missing_base_url'
    assert dream_kv['model'] == 'unmapped-provider/dream-x'
    assert dream_kv['host'] == 'none'
    _assert_no_canaries(caplog)
