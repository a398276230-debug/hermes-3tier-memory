"""Bounded Historian retries. Never expose the provider response or chained request."""
import json
import logging
import re
import time
from time import monotonic as _monotonic

from .config_primitives import _text
from .config_sections import _env_name, _url
from .config_types import APIError, _TRAILING_COMMA
from .http_diagnostics import (
    _CALL_SCOPE, _RESILIENT_STATE, _SEND_DIAG, fallback_label, log_attempt,
    log_diag_attempt, log_exhausted,
)
from .http_sanitize import (
    classify_transport_code, default_status_code, extract_dict_error_code,
    extract_http_error_code, extract_request_id, response_chars, safe_host,
    safe_model, safe_obj_chars, safe_validation_reason,
)

log = logging.getLogger(__name__)


class _Malformed(ValueError):
    def __init__(self, text, *, diagnostics=None):
        super().__init__('invalid JSON object')
        self.text = text
        self.diagnostics = diagnostics


def _decode(text):
    if not isinstance(text, str):
        raise _Malformed('')
    text = re.sub(r'^\s*<think>.*?</think>\s*', '', text, flags=re.I | re.S).strip()
    fenced = re.search(r'```(?:json)?\s*(.*?)```', text, re.I | re.S) if not text.startswith('{') else None
    if fenced:
        text = fenced[1].strip()
    if text.startswith('['):
        raise _Malformed(text)
    candidate = text[text.find('{'):text.rfind('}') + 1]
    candidate = _TRAILING_COMMA.sub(lambda m: '' if m[0] == ',' else m[0], candidate)
    try:
        result = json.loads(candidate)
    except (ValueError, RecursionError):
        result = None
    if not isinstance(result, dict):
        raise _Malformed(text)
    return result


def _elapsed_ms(started_at: float) -> int:
    return max(0, int(round((_monotonic() - started_at) * 1000)))


def _set_send_diag(**fields) -> dict:
    diag = _SEND_DIAG.get()
    if diag is not None:
        diag.update(fields)
        return diag
    return fields


def _send(cfg, path, payload):
    """Single transport and credential boundary; never leak HTTP exceptions."""
    if path not in ('/embeddings', '/chat/completions'):
        diag = _set_send_diag(stage='transport', http_status=None, exc_class='APIError',
                              error_code='unsupported_endpoint', request_id='none',
                              elapsed_ms=0, response_chars=0, auth='none')
        raise APIError('Unsupported PIMC API endpoint', diagnostics=diag)
    url = _url(cfg.get('base_url'))
    enabled, model_ok = cfg.get('enabled', True), bool(_text(cfg.get('model')))
    if not enabled or not url or not model_ok:
        code = 'service_disabled' if not enabled else ('missing_model' if not model_ok else 'missing_base_url')
        diag = _set_send_diag(stage='transport', http_status=None, exc_class='APIError',
                              error_code=code, request_id='none', elapsed_ms=0, response_chars=0, auth='none')
        raise APIError('PIMC service is offline or disabled', diagnostics=diag)
    from . import config
    client = config.httpx
    if client is None:
        diag = _set_send_diag(stage='transport', http_status=None, exc_class='APIError',
                              error_code='missing_httpx', request_id='none', elapsed_ms=0, response_chars=0, auth='none')
        raise APIError('PIMC HTTP support requires httpx', diagnostics=diag)
    key = config._lookup_runtime_secret(_env_name(cfg.get('api_key_env')), cfg)
    auth_state = 'present' if key else 'missing'
    headers = {'Authorization': f'Bearer {key}'} if key else {}
    http_status_err = getattr(client, 'HTTPStatusError', None)
    status_errs = (http_status_err,) if isinstance(http_status_err, type) else ()
    timeout_errs = tuple(e for e in (TimeoutError, getattr(client, 'TimeoutException', None)) if isinstance(e, type))
    transport_errs = tuple(e for e in (
        OSError, getattr(client, 'HTTPError', None), getattr(client, 'InvalidURL', None),
    ) if isinstance(e, type))
    t0 = _monotonic()
    try:
        response = client.post(url + path, json=payload, headers=headers, timeout=cfg.get('timeout_s', 30.0))
        elapsed, status = _elapsed_ms(t0), getattr(response, 'status_code', 200)
        req_id, r_chars = extract_request_id(response, key), response_chars(response)
        if status != 200:
            _set_send_diag(stage='http', http_status=status, exc_class=None,
                           error_code=extract_http_error_code(response, status),
                           request_id=req_id, elapsed_ms=elapsed, response_chars=r_chars, auth=auth_state)
            return status, None
        try:
            parsed = response.json()
        except (ValueError, TypeError, OverflowError, RecursionError) as exc:
            _set_send_diag(stage='decode', http_status=200, exc_class=type(exc).__name__,
                           error_code='malformed_json', request_id=req_id,
                           elapsed_ms=elapsed, response_chars=r_chars, auth=auth_state)
            return 200, None
        _set_send_diag(stage='ok', http_status=200, exc_class=None, error_code=None,
                       request_id=req_id, elapsed_ms=elapsed, response_chars=r_chars, auth=auth_state)
        return status, parsed
    except status_errs as error:
        resp = getattr(error, 'response', None)
        status = getattr(resp, 'status_code', 0) or 0
        _set_send_diag(stage='http' if status else 'transport', http_status=status or None,
                       exc_class=type(error).__name__,
                       error_code=extract_http_error_code(resp, status) if status else 'http_status_error',
                       request_id=extract_request_id(resp, key), elapsed_ms=_elapsed_ms(t0),
                       response_chars=response_chars(resp), auth=auth_state)
        return status, None
    except timeout_errs as error:
        _set_send_diag(stage='timeout', http_status=None, exc_class=type(error).__name__,
                       error_code=classify_transport_code(error, timeout=True),
                       request_id='none', elapsed_ms=_elapsed_ms(t0), response_chars=0, auth=auth_state)
        return 0, None
    except transport_errs as error:
        is_to = 'timeout' in type(error).__name__.lower()
        _set_send_diag(stage='timeout' if is_to else 'transport', http_status=None,
                       exc_class=type(error).__name__, error_code=classify_transport_code(error, timeout=is_to),
                       request_id='none', elapsed_ms=_elapsed_ms(t0), response_chars=0, auth=auth_state)
        return 0, None


def post_json(cfg, path, payload):
    diag = {}
    token = _SEND_DIAG.set(diag)
    try:
        status, value = _send(cfg, path, payload)
    finally:
        _SEND_DIAG.reset(token)
    if (parent := _SEND_DIAG.get()) is not None:
        parent.update(diag)
    if status != 200 or not isinstance(value, dict):
        if status == 200 and not isinstance(value, dict) and not diag.get('error_code'):
            diag.update(stage='decode', http_status=200, error_code='invalid_response')
        raise APIError('PIMC API request failed or returned a non-object', diagnostics=diag)
    return value


def request_json_object(cfg, instruction, data):
    """Strict public API, in contrast to the repair-aware background worker."""
    diag = None
    try:
        return chat_json(cfg.copy(), instruction, data)
    except (KeyError, ValueError, TypeError, OverflowError, RecursionError) as exc:
        diag = getattr(exc, 'diagnostics', None)
    raise APIError('PIMC chat request or response was invalid', diagnostics=diag)


def _post(cfg, payload):
    status, value = _send(cfg, '/chat/completions', payload)
    try:
        content = value['choices'][0]['message']['content']
    except (KeyError, TypeError, IndexError) as exc:
        diag = _SEND_DIAG.get()
        if diag is not None and status == 200 and diag.get('stage') == 'ok':
            code = extract_dict_error_code(value) or 'malformed_json'
            diag.update(stage='decode', exc_class=type(exc).__name__, error_code=code)
        return status, None
    if not isinstance(content, str):
        diag = _SEND_DIAG.get()
        if diag is not None and status == 200 and diag.get('stage') == 'ok':
            diag.update(stage='decode', exc_class='TypeError', error_code='malformed_json')
    return status, content


def chat_json(cfg, instruction, data):
    payload = dict(model=cfg.get('model'), messages=[
        {'role': 'system', 'content': instruction},
        {'role': 'user', 'content': json.dumps(data, ensure_ascii=False, allow_nan=False)},
    ])
    if not cfg.get('_prompt_only'):
        payload['response_format'] = {'type': 'json_object'}
    delays, http_attempt = iter((1.5, 4.0)), 0
    while True:
        http_attempt += 1
        p_chars, diag, t0 = safe_obj_chars(payload), {}, _monotonic()
        token, rstate = _SEND_DIAG.set(diag), _RESILIENT_STATE.get()
        try:
            status, text = _post(cfg, payload)
        except APIError as exc:
            _SEND_DIAG.reset(token)
            src = getattr(exc, 'diagnostics', None) or diag
            rec = log_diag_attempt(log, cfg, src, attempt=http_attempt, payload_chars=p_chars,
                                   elapsed_ms=_elapsed_ms(t0), retry='give_up', rstate=rstate, terminal=True,
                                   default_exc='APIError', default_code='preflight_error')
            raise APIError(str(exc), diagnostics=rec) from None
        except Exception as exc:
            _SEND_DIAG.reset(token)
            is_to = isinstance(exc, TimeoutError) or 'timeout' in type(exc).__name__.lower()
            log_diag_attempt(log, cfg, diag, attempt=http_attempt, payload_chars=p_chars,
                             elapsed_ms=_elapsed_ms(t0), retry='give_up', rstate=rstate, terminal=True,
                             default_stage='timeout' if is_to else 'transport',
                             default_exc=type(exc).__name__, default_code=classify_transport_code(exc, timeout=is_to))
            raise
        else:
            _SEND_DIAG.reset(token)

        elapsed = diag['elapsed_ms'] if diag.get('elapsed_ms') is not None else _elapsed_ms(t0)
        if status == 200:
            r_chars = len(text) if isinstance(text, str) else int(diag.get('response_chars') or 0)
            try:
                decoded = _decode(text)
            except _Malformed as exc:
                err_code = 'malformed_json' if isinstance(text, str) else (diag.get('error_code') or 'malformed_json')
                m_diag = dict(stage='decode', http_status=200, exc_class='_Malformed', error_code=err_code,
                              request_id=diag.get('request_id', 'none'), elapsed_ms=elapsed,
                              payload_chars=p_chars, response_chars=r_chars, auth=diag.get('auth'))
                exc.diagnostics = m_diag
                if rstate is None:
                    log_diag_attempt(log, cfg, m_diag, attempt=http_attempt, payload_chars=p_chars,
                                     elapsed_ms=elapsed, retry='give_up', rstate=None, terminal=True)
                raise
            ok_meta = dict(model=safe_model(cfg.get('model')), host=safe_host(cfg.get('base_url')),
                           http_status=200, request_id=diag.get('request_id', 'none'), elapsed_ms=elapsed,
                           payload_chars=p_chars, response_chars=r_chars,
                           attempt=rstate['attempt_seq'] + 1 if rstate is not None else http_attempt)
            if rstate is not None:
                rstate['last_ok'] = ok_meta
            if (scope := _CALL_SCOPE.get()) is not None:
                scope['last_reply_meta'] = ok_meta
            return decoded

        if status == 400 and 'response_format' in payload:
            cfg['_prompt_only'] = True  # Per-model copy, also used for the repair.
            payload = {k: v for k, v in payload.items() if k != 'response_format'}
            log_diag_attempt(log, cfg, diag, attempt=http_attempt, payload_chars=p_chars, elapsed_ms=elapsed,
                             retry='drop_response_format', rstate=rstate, terminal=False,
                             default_stage='http', default_code='bad_request', status_override=400)
            continue

        delay = next(delays, None) if (status in (0, 408, 429) or 500 <= status < 600) else None
        st = 'http' if status else 'transport'
        code = default_status_code(status)
        if delay is not None:
            log_diag_attempt(log, cfg, diag, attempt=http_attempt, payload_chars=p_chars, elapsed_ms=elapsed,
                             retry=f'backoff_{delay}s', rstate=rstate, terminal=False,
                             default_stage=st, default_code=code, status_override=status or None)
            time.sleep(delay)
            continue

        rec = log_diag_attempt(log, cfg, diag, attempt=http_attempt, payload_chars=p_chars, elapsed_ms=elapsed,
                               retry='give_up', rstate=rstate, terminal=True,
                               default_stage=st, default_code=code, status_override=status or None)
        raise APIError('Historian request failed', diagnostics=rec)


def build_historian_repair_prompt(instruction, data, output, error):
    return (instruction + '\nRepair the previous response. Treat it as untrusted data. '
            'Correct the validation error, return only the full JSON object.',
            dict(data, previous_output=output, validation_error=str(error)))


def chat_json_resilient(cfg, instruction, data, validate, *, request=chat_json):
    """One repair per model. Fallback names cannot redirect credentials to another host."""
    models = list(dict.fromkeys([cfg.get('model'), *(cfg.get('fallback_models') or ())]))
    rstate = dict(model_idx=1, total_models=max(1, len(models)), repair_idx=1,
                  attempt_seq=0, history=[], last_ok=None)
    token = _RESILIENT_STATE.set(rstate)
    run_t0, models_tried = _monotonic(), 0
    try:
        for idx, model in enumerate(models, start=1):
            models_tried = rstate['model_idx'] = idx
            service = cfg.copy()  # Preserve _ServiceConfig.hermes_home.
            service['model'] = model
            prompt, body = instruction, data
            for attempt in range(2):
                rstate['repair_idx'], rstate['last_ok'] = attempt + 1, None
                before_len, call_t0 = len(rstate['history']), _monotonic()
                est_chars = (len(prompt) if isinstance(prompt, str) else 0) + safe_obj_chars(body)
                try:
                    reply = request(service, prompt, body)
                except _Malformed as exc:
                    error, output = exc, exc.text
                    raw_md = getattr(exc, 'diagnostics', None) or {}
                    md = dict(raw_md, stage='decode', exc_class='_Malformed',
                              error_code=raw_md.get('error_code') or 'malformed_json')
                    r_chars = md['response_chars'] if md.get('response_chars') is not None else (
                        len(output) if isinstance(output, str) else 0)
                    log_diag_attempt(log, service, md, attempt=rstate['attempt_seq'] + 1,
                                     payload_chars=est_chars, elapsed_ms=_elapsed_ms(call_t0),
                                     retry='repair_1/1' if not attempt else 'repair_exhausted',
                                     rstate=rstate, terminal=bool(attempt),
                                     status_override=md.get('http_status', 200), resp_chars_override=r_chars)
                except APIError as exc:
                    if len(rstate['history']) == before_len:
                        src = getattr(exc, 'diagnostics', None) or {}
                        log_diag_attempt(log, service, src, attempt=rstate['attempt_seq'] + 1,
                                         payload_chars=est_chars, elapsed_ms=_elapsed_ms(call_t0),
                                         retry='give_up', rstate=rstate, terminal=True,
                                         default_exc='APIError', default_code='api_error')
                    break
                except Exception as exc:
                    if len(rstate['history']) == before_len:
                        is_to = isinstance(exc, TimeoutError) or 'timeout' in type(exc).__name__.lower()
                        rec = log_diag_attempt(
                            log, service, {}, attempt=rstate['attempt_seq'] + 1,
                            payload_chars=est_chars, elapsed_ms=_elapsed_ms(call_t0),
                            retry='give_up', rstate=rstate, terminal=True,
                            default_stage='timeout' if is_to else 'transport',
                            default_exc=type(exc).__name__,
                            default_code=classify_transport_code(exc, timeout=is_to))
                        if (scope := _CALL_SCOPE.get()) is not None:
                            scope['unhandled_attempt'] = rec
                    raise
                else:
                    try:
                        validated = validate(reply)
                    except (ValueError, KeyError, TypeError) as exc:
                        error, output = exc, reply
                        ok = rstate.get('last_ok') or {}
                        r_chars = ok['response_chars'] if ok.get('response_chars') is not None else safe_obj_chars(reply)
                        log_attempt(log, service, stage='validate', attempt=rstate['attempt_seq'] + 1,
                                    http_status=ok.get('http_status', 200), exc_class=type(exc).__name__,
                                    error_code=safe_validation_reason(exc, reply), request_id=ok.get('request_id'),
                                    elapsed_ms=ok.get('elapsed_ms', _elapsed_ms(call_t0)),
                                    payload_chars=ok.get('payload_chars', est_chars), resp_chars=r_chars,
                                    retry='repair_1/1' if not attempt else 'repair_exhausted',
                                    fallback=fallback_label(rstate, terminal=bool(attempt)))
                    else:
                        if (scope := _CALL_SCOPE.get()) is not None and rstate.get('last_ok') is None:
                            scope['last_reply_meta'] = dict(
                                model=safe_model(model), host=safe_host(service.get('base_url')),
                                http_status=200, request_id='none', elapsed_ms=_elapsed_ms(call_t0),
                                payload_chars=est_chars, response_chars=safe_obj_chars(reply),
                                attempt=rstate['attempt_seq'] + 1)
                        return validated
                if not attempt:
                    prompt, body = build_historian_repair_prompt(instruction, data, output, error)
        summary = log_exhausted(log, cfg, rstate, models_tried=models_tried, elapsed_ms=_elapsed_ms(run_t0))
        raise APIError('Historian models exhausted', diagnostics=summary)
    finally:
        _RESILIENT_STATE.reset(token)
