"""Structured diagnostic emission and background anti-spam gating for PiMC."""
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from time import monotonic as _monotonic

from .config_types import APIError
from .http_sanitize import (
    classify_transport_code, format_kv, safe_host, safe_model, safe_project,
    safe_validation_reason,
)

DEFAULT_THROTTLE_WINDOW_S = 300.0
_SEND_DIAG: ContextVar[dict | None] = ContextVar('pimc_send_diag', default=None)
_CALL_SCOPE: ContextVar[dict | None] = ContextVar('pimc_llm_call_scope', default=None)
_RESILIENT_STATE: ContextVar[dict | None] = ContextVar('pimc_resilient_state', default=None)


class DiagnosticThrottle:
    """Suppress identical background Dreamer spam across 60s idle loops without hiding new failures."""

    def __init__(self, window_s: float = DEFAULT_THROTTLE_WINDOW_S, clock=_monotonic):
        self.window_s = float(window_s)
        self.clock = clock
        self._lock = Lock()
        self._entries: dict[tuple[str, str], list] = {}

    def in_cooldown(self, project: str, task: str) -> bool:
        now = self.clock()
        with self._lock:
            entry = self._entries.get((project, task))
            return bool(entry is not None and (now - entry[1]) < self.window_s)

    def decide(self, project: str, task: str, signature: tuple) -> tuple[bool, int]:
        now = self.clock()
        with self._lock:
            key = (project, task)
            entry = self._entries.get(key)
            if entry is None:
                self._entries[key] = [signature, now, 0]
                return True, 0
            prev_sig, last_at, suppressed = entry
            if prev_sig != signature or (now - last_at) >= self.window_s:
                self._entries[key] = [signature, now, 0]
                return True, suppressed
            entry[2] = suppressed + 1
            return False, entry[2]

    def clear(self, project: str, task: str) -> None:
        with self._lock:
            self._entries.pop((project, task), None)


@contextmanager
def llm_call_scope(*, caller: str, task: str | None = None, project: str | None = None,
                   manual: bool = True, throttle: DiagnosticThrottle | None = None):
    parent = _CALL_SCOPE.get()
    if parent is not None and parent.get('caller') == caller and parent.get('task') not in (None, 'ask'):
        yield parent
        return
    buffering = bool(not manual and throttle is not None and project and task
                     and throttle.in_cooldown(project, task))
    scope = dict(
        caller=caller, task=task or 'request',
        project=safe_project(project) if project else 'none',
        raw_project=project, manual=manual, throttle=throttle,
        buffering=buffering, buffer=[], last_reply_meta=None,
        last_reply_shape=None, unhandled_attempt=None, dream_diag_emitted=False,
    )
    token = _CALL_SCOPE.set(scope)
    try:
        yield scope
    finally:
        _CALL_SCOPE.reset(token)


def reset_attempt_buffer(scope: dict | None) -> None:
    if scope is not None:
        scope['buffer'].clear()
        scope['unhandled_attempt'] = None


def emit_or_buffer(logger, message: str) -> None:
    scope = _CALL_SCOPE.get()
    if scope is not None and scope.get('buffering'):
        scope['buffer'].append((logger, message))
    else:
        logger.warning(message)


def fallback_label(rstate: dict | None, *, terminal: bool) -> str:
    if rstate is None:
        return 'none(1/1)'
    idx, total = rstate['model_idx'], rstate['total_models']
    if not terminal:
        return f'active({idx}/{total})'
    return f'next_model({idx}/{total})' if idx < total else f'exhausted({idx}/{total})'


def log_attempt(logger, cfg, *, stage: str, attempt: int, http_status: int | None,
                exc_class: str | None, error_code: str, request_id: str | None,
                elapsed_ms: int, payload_chars: int, resp_chars: int,
                retry: str, fallback: str, auth: str | None = None) -> dict:
    scope = _CALL_SCOPE.get() or {}
    rstate = _RESILIENT_STATE.get()
    if rstate is not None:
        rstate['attempt_seq'] += 1
        attempt = rstate['attempt_seq']
    record = dict(
        caller=scope.get('caller', 'direct'), task=scope.get('task', 'request'),
        project=scope.get('project', 'none'), stage=stage,
        model=safe_model((cfg or {}).get('model')), host=safe_host((cfg or {}).get('base_url')),
        attempt=attempt, model_attempt=f"{rstate['repair_idx']}/2" if rstate is not None else '1/1',
        http_status=http_status, exc_class=exc_class, error_code=error_code,
        request_id=request_id or 'none', elapsed_ms=elapsed_ms,
        payload_chars=payload_chars, response_chars=resp_chars,
        retry=retry, fallback=fallback, auth=auth or 'unknown',
    )
    if rstate is not None:
        rstate['history'].append(record)
    kv = format_kv([
        ('caller', record['caller']), ('task', record['task']), ('project', record['project']),
        ('stage', record['stage']), ('model', record['model']), ('host', record['host']),
        ('attempt', record['attempt']), ('model_attempt', record['model_attempt']),
        ('http_status', record['http_status']), ('exc', record['exc_class']),
        ('error_code', record['error_code']), ('request_id', record['request_id']),
        ('elapsed_ms', record['elapsed_ms']), ('payload_chars', record['payload_chars']),
        ('response_chars', record['response_chars']), ('retry', record['retry']),
        ('fallback', record['fallback']),
    ])
    emit_or_buffer(logger, f'PiMC LLM request failed | {kv}')
    return record


def log_diag_attempt(logger, cfg, diag: dict, *, attempt: int, payload_chars: int,
                     elapsed_ms: int, retry: str, rstate: dict | None, terminal: bool,
                     default_stage: str = 'transport', default_exc: str | None = None,
                     default_code: str = 'transport_error', status_override: int | None = None,
                     resp_chars_override: int | None = None) -> dict:
    status = status_override if status_override is not None else diag.get('http_status')
    r_chars = resp_chars_override if resp_chars_override is not None else int(diag.get('response_chars') or 0)
    return log_attempt(
        logger, cfg,
        stage=diag.get('stage') or default_stage,
        attempt=attempt,
        http_status=status,
        exc_class=diag.get('exc_class', default_exc),
        error_code=diag.get('error_code') or default_code,
        request_id=diag.get('request_id'),
        elapsed_ms=diag['elapsed_ms'] if diag.get('elapsed_ms') is not None else elapsed_ms,
        payload_chars=diag['payload_chars'] if diag.get('payload_chars') is not None else payload_chars,
        resp_chars=r_chars,
        retry=retry,
        fallback=fallback_label(rstate, terminal=terminal),
        auth=diag.get('auth'),
    )


def log_exhausted(logger, cfg, rstate: dict, *, models_tried: int, elapsed_ms: int) -> dict:
    last = rstate['history'][-1] if rstate['history'] else {}
    scope = _CALL_SCOPE.get() or {}
    total = rstate['total_models']
    summary = dict(
        caller=scope.get('caller', 'direct'), task=scope.get('task', 'request'),
        project=scope.get('project', 'none'), stage='exhausted',
        last_stage=last.get('stage', 'transport'),
        model=last.get('model', safe_model((cfg or {}).get('model'))),
        host=last.get('host', safe_host((cfg or {}).get('base_url'))),
        attempt=len(rstate['history']), models_tried=models_tried, total_models=total,
        http_status=last.get('http_status'), exc_class=last.get('exc_class', 'APIError'),
        error_code=last.get('error_code', 'models_exhausted'),
        request_id=last.get('request_id', 'none'), elapsed_ms=elapsed_ms,
        payload_chars=last.get('payload_chars', 0), response_chars=last.get('response_chars', 0),
        retry='exhausted', fallback=f'exhausted({models_tried}/{total})',
        history=tuple(rstate['history']),
    )
    kv = format_kv([
        ('caller', summary['caller']), ('task', summary['task']), ('project', summary['project']),
        ('stage', 'exhausted'), ('last_stage', summary['last_stage']),
        ('model', summary['model']), ('host', summary['host']),
        ('attempt', summary['attempt']), ('models_tried', f'{models_tried}/{total}'),
        ('http_status', summary['http_status']), ('exc', summary['exc_class']),
        ('error_code', summary['error_code']), ('request_id', summary['request_id']),
        ('elapsed_ms', summary['elapsed_ms']), ('payload_chars', summary['payload_chars']),
        ('response_chars', summary['response_chars']), ('retry', summary['retry']),
        ('fallback', summary['fallback']),
    ])
    emit_or_buffer(logger, f'PiMC LLM models exhausted | {kv}')
    return summary


def log_dream_unavailable(logger, scope: dict, cfg, exc: BaseException, *,
                          elapsed_ms: int, payload_chars: int) -> dict:
    if isinstance(exc, APIError) and isinstance(getattr(exc, 'diagnostics', None), dict):
        diag = exc.diagnostics
    elif isinstance(scope.get('unhandled_attempt'), dict):
        rec = scope.pop('unhandled_attempt')
        diag = dict(rec, last_stage=rec['stage'])
    else:
        is_to = isinstance(exc, TimeoutError) or 'timeout' in type(exc).__name__.lower()
        st = 'timeout' if is_to else 'transport'
        diag = dict(
            stage=st, last_stage=st, model=safe_model((cfg or {}).get('model')),
            host=safe_host((cfg or {}).get('base_url')), attempt=1, http_status=None,
            exc_class=type(exc).__name__, error_code=classify_transport_code(exc, timeout=is_to),
            request_id='none', elapsed_ms=elapsed_ms, payload_chars=payload_chars,
            response_chars=0, retry='give_up', fallback='none(1/1)',
        )
    sig = (diag.get('last_stage') or diag.get('stage'), diag.get('model'),
           diag.get('http_status'), diag.get('exc_class'), diag.get('error_code'))
    throttle = scope.get('throttle')
    raw_proj = scope.get('raw_project')
    task = scope.get('task', 'request')
    suppressed = 0
    if not scope.get('manual', True) and throttle is not None and raw_proj:
        should_emit, suppressed = throttle.decide(raw_proj, task, sig)
        if not should_emit:
            scope['buffer'].clear()
            scope['dream_diag_emitted'] = True
            return diag
    for buf_logger, buf_msg in scope.get('buffer', ()):
        buf_logger.warning(buf_msg)
    scope['buffer'].clear()
    fields = [
        ('task', task), ('project', scope.get('project', 'none')),
        ('skip_reason', 'llm_unavailable'), ('stage', diag.get('stage', 'exhausted')),
        ('last_stage', diag.get('last_stage', diag.get('stage', 'transport'))),
        ('model', diag.get('model')), ('host', diag.get('host')),
        ('attempt', diag.get('attempt', 1)), ('http_status', diag.get('http_status')),
        ('exc', diag.get('exc_class')), ('error_code', diag.get('error_code')),
        ('request_id', diag.get('request_id', 'none')),
        ('elapsed_ms', diag.get('elapsed_ms', elapsed_ms)),
        ('payload_chars', diag.get('payload_chars', payload_chars)),
        ('response_chars', diag.get('response_chars', 0)),
        ('retry', diag.get('retry', 'exhausted')), ('fallback', diag.get('fallback', 'none(1/1)')),
    ]
    if suppressed > 0:
        fields.append(('suppressed_repeats', suppressed))
    logger.warning(f'PiMC dream diagnostic | {format_kv(fields)}')
    scope['dream_diag_emitted'] = True
    return diag


def log_dream_validation_failure(logger, scope: dict, cfg, exc: BaseException | None = None,
                                 *, reason_override: str | None = None) -> None:
    meta = scope.get('last_reply_meta') or {}
    err_code = reason_override or (
        safe_validation_reason(exc, scope.get('last_reply_shape')) if exc is not None else 'invalid_response'
    )
    fields = [
        ('task', scope.get('task', 'request')), ('project', scope.get('project', 'none')),
        ('skip_reason', 'invalid_response'), ('stage', 'validate'),
        ('model', meta.get('model', safe_model((cfg or {}).get('model')))),
        ('host', meta.get('host', safe_host((cfg or {}).get('base_url')))),
        ('attempt', meta.get('attempt', 1)), ('http_status', meta.get('http_status', 200)),
        ('exc', type(exc).__name__ if exc is not None else 'Skip'),
        ('error_code', err_code), ('request_id', meta.get('request_id', 'none')),
        ('elapsed_ms', meta.get('elapsed_ms', 0)), ('payload_chars', meta.get('payload_chars', 0)),
        ('response_chars', meta.get('response_chars', 0)),
        ('retry', 'none'), ('fallback', 'none(1/1)'),
    ]
    logger.warning(f'PiMC dream diagnostic | {format_kv(fields)}')
    scope['dream_diag_emitted'] = True
