"""Stateless redaction and field extraction helpers for PiMC HTTP diagnostics."""
import json
import re
from urllib.parse import urlsplit

from .facts import unsafe_fact

STAGES = ('transport', 'timeout', 'http', 'decode', 'validate', 'exhausted')
_REQUEST_ID_HEADERS = (
    'x-request-id', 'request-id', 'openai-request-id',
    'anthropic-request-id', 'x-trace-id', 'cf-ray',
)
_SAFE_TOKEN_RE = re.compile(r'^[A-Za-z0-9._:-]{1,96}$')
_SAFE_MODEL_RE = re.compile(r'^[A-Za-z0-9._:/-]{1,96}$')
_SAFE_HOST_RE = re.compile(r'^(?:\[[0-9a-fA-F:]+\]|[a-z0-9._-]{1,128})$')
_SAFE_ROUTE_RE = re.compile(r'^[A-Za-z0-9_.:-]{1,64}$')
_SECRET_SUBSTR_RE = re.compile(
    r'(?i)(?:bearer|secret|token|apikey|api[-_]?key|password|passwd|cookie|'
    r'authorization|never[-_]?show|private|credential|canary|sk-[A-Za-z0-9_-]{6,})'
)
_KNOWN_SCHEMA_KEYS = frozenset({
    'operations', 'chapters', 'title', 'p1', 'p2', 'p3', 'p4', 'importance',
    'facts', 'action', 'id', 'chapter_ids', 'merge_ids', 'content', 'category',
    'classifications', 'memories', 'friction', 'citations', 'path', 'quote',
    'line', 'start_tag', 'end_tag', 'unprocessed_from_tag',
})
_SAFE_ERROR_CODES = frozenset({
    'insufficient_quota', 'insufficient_balance', 'insufficient_credits',
    'quota_exceeded', 'billing_hard_limit_reached', 'billing_not_active',
    'account_deactivated', 'payment_required', 'rate_limit_exceeded',
    'rate_limit_error', 'too_many_requests', 'tokens_exceeded',
    'requests_exceeded', 'concurrency_limit_exceeded', 'invalid_api_key',
    'authentication_error', 'unauthorized', 'permission_error',
    'permission_denied', 'forbidden', 'access_denied', 'model_not_found',
    'not_found_error', 'deployment_not_found', 'endpoint_not_found',
    'invalid_request_error', 'bad_request', 'context_length_exceeded',
    'max_tokens_exceeded', 'invalid_response_format', 'unsupported_parameter',
    'invalid_value', 'invalid_type', 'content_policy_violation',
    'content_filter', 'server_error', 'api_error', 'internal_error',
    'internal_server_error', 'overloaded_error', 'engine_overloaded',
    'service_unavailable', 'bad_gateway', 'gateway_timeout', 'upstream_error',
    'timeout', 'request_timeout', 'unprocessable_entity',
})
_STATUS_CODES = {
    400: 'bad_request', 401: 'unauthorized', 402: 'payment_required',
    403: 'forbidden', 404: 'not_found', 408: 'request_timeout',
    409: 'conflict', 413: 'payload_too_large', 422: 'unprocessable_entity',
    429: 'rate_limited', 500: 'internal_server_error', 502: 'bad_gateway',
    503: 'service_unavailable', 504: 'gateway_timeout',
}
_SAFE_VALIDATION_PATTERNS = (
    (re.compile(r'^invalid (response|plan|operation list|operation|action|evidence or fields|'
                r'snapshot references|merge|importance|memory text|classification|'
                r'gate verdict|corrections|correction|score|workspace response|'
                r'source request|workspace verdict|workspace citation|fact)$'),
     lambda m: 'invalid_' + m[1].replace(' ', '_')),
    (re.compile(r'^(conflicting operations|cross-category merge|incomplete classifications|'
                r'uncited workspace evidence|unsupported memory update|chapter must be an object|'
                r'unknown fact category|expected nonempty batch and JSON object|'
                r'source tags are not strictly increasing|tail not permitted or not a source tag|'
                r'invalid chapter bounds or non-user start)$'),
     lambda m: m[1].lower().replace(' ', '_').replace('-', '_')),
    (re.compile(r'^importance must be a number in \[0,1\]$'), lambda _: 'importance_out_of_range'),
    (re.compile(r'^(title|p1|p2|p3|p4|fact|fact\.content) must be nonempty text$'),
     lambda m: m[1].replace('.', '_') + '_must_be_nonempty_text'),
    (re.compile(r'^(title|p1|p2|p3|p4|fact|fact\.content) exceeds \d+ characters or contains transient context$'),
     lambda m: m[1].replace('.', '_') + '_exceeds_limit_or_transient'),
    (re.compile(r'^facts must be an array of at most 16 items$'), lambda _: 'invalid_facts_array'),
    (re.compile(r'^unprocessed_from_tag must start a user turn in the last 35%$'),
     lambda _: 'invalid_unprocessed_from_tag'),
    (re.compile(r'^expected 1\.\.4 chapters$'), lambda _: 'expected_1_to_4_chapters'),
    (re.compile(r'^chapter must begin at message index \d+ and end on a supplied tag$'),
     lambda _: 'chapter_tag_alignment_mismatch'),
    (re.compile(r'^chapters must cover all messages through tag \d+$'),
     lambda _: 'incomplete_chapter_coverage'),
)


def safe_host(base_url) -> str:
    if not isinstance(base_url, str) or not base_url.strip():
        return 'none'
    try:
        parts = urlsplit(base_url.strip())
        if parts.scheme not in ('http', 'https') or not parts.hostname:
            return 'none'
        host = parts.hostname.lower()
        if ':' in host and not host.startswith('['):
            host = f'[{host}]'
        if not _SAFE_HOST_RE.fullmatch(host) or _SECRET_SUBSTR_RE.search(host):
            return 'redacted_host'
        port = parts.port
    except ValueError:
        return 'invalid_host'
    return f'{host}:{port}' if port else host


def safe_model(model) -> str:
    if not isinstance(model, str) or not model.strip():
        return 'none'
    value = model.strip()
    if ('://' in value or '?' in value or '#' in value or '@' in value
            or unsafe_fact(value) or _SECRET_SUBSTR_RE.search(value)
            or not _SAFE_MODEL_RE.fullmatch(value)):
        return 'redacted_model'
    return value


def safe_project(project) -> str:
    if not isinstance(project, str) or not project.strip():
        return 'none'
    raw = project.strip()
    if raw.startswith('['):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list) and parsed and isinstance(parsed[0], str):
                raw = parsed[0].strip()
        except (ValueError, TypeError, RecursionError):
            return 'redacted_project'
    if not _SAFE_ROUTE_RE.fullmatch(raw) or unsafe_fact(raw) or _SECRET_SUBSTR_RE.search(raw):
        return 'redacted_project'
    return raw


def extract_request_id(response, secret_key: str | None = None) -> str:
    headers = getattr(response, 'headers', None)
    if headers is None or not hasattr(headers, 'items'):
        return 'none'
    try:
        lowered = {str(k).lower(): str(v).strip() for k, v in headers.items() if v is not None}
    except Exception:
        return 'none'
    for name in _REQUEST_ID_HEADERS:
        candidate = lowered.get(name)
        if not candidate:
            continue
        if ((secret_key and secret_key in candidate) or not _SAFE_TOKEN_RE.fullmatch(candidate)
                or unsafe_fact(candidate) or _SECRET_SUBSTR_RE.search(candidate)):
            return 'redacted'
        return candidate
    return 'none'


def default_status_code(status: int | None) -> str:
    if not status:
        return 'transport_error'
    if status in _STATUS_CODES:
        return _STATUS_CODES[status]
    return 'server_error' if 500 <= status < 600 else ('client_error' if 400 <= status < 500 else f'http_{int(status)}')


def _match_error_code(value) -> str | None:
    if type(value) is int and 0 <= abs(value) <= 999999:
        return str(value)
    if isinstance(value, str):
        norm = re.sub(r'[\s-]+', '_', value.strip().lower())
        if norm in _SAFE_ERROR_CODES:
            return norm
    return None


def extract_dict_error_code(body) -> str | None:
    if isinstance(body, dict):
        err = body.get('error')
        if isinstance(err, dict):
            for key in ('code', 'type'):
                if matched := _match_error_code(err.get(key)):
                    return matched
        if matched := _match_error_code(body.get('code')):
            return matched
    return None


def extract_http_error_code(response, status: int | None) -> str:
    if response is not None and hasattr(response, 'json'):
        try:
            body = response.json()
        except Exception:
            body = None
        if matched := extract_dict_error_code(body):
            return matched
    return default_status_code(status)


def classify_transport_code(exc: BaseException, *, timeout: bool = False) -> str:
    name = type(exc).__name__.lower()
    if timeout or 'timeout' in name:
        for kind in ('connect', 'read', 'write', 'pool'):
            if kind in name:
                return f'{kind}_timeout'
        return 'timeout'
    for token, code in (('invalidurl', 'invalid_url'), ('ssl', 'ssl_error'), ('cert', 'ssl_error'),
                        ('proxy', 'proxy_error'), ('reset', 'connection_reset'),
                        ('refused', 'connect_error'), ('connect', 'connect_error'),
                        ('protocol', 'protocol_error'), ('network', 'network_error')):
        if token in name:
            return code
    return 'transport_error'


def safe_validation_reason(exc: BaseException, reply=None) -> str:
    if isinstance(exc, KeyError):
        key = exc.args[0] if len(exc.args) == 1 else None
        return f'missing_key:{key}' if isinstance(key, str) and key in _KNOWN_SCHEMA_KEYS else 'missing_key'
    msg = str(exc).strip() if exc.args and isinstance(exc.args[0], str) else ''
    if msg and len(msg) <= 96 and msg.isascii():
        for pattern, render in _SAFE_VALIDATION_PATTERNS:
            if match := pattern.fullmatch(msg):
                return render(match)
    if not isinstance(reply, dict):
        type_name = reply if isinstance(reply, str) and reply.isidentifier() else type(reply).__name__
        return f'non_object_reply:{type_name}'
    known = sorted(k for k in reply if isinstance(k, str) and k in _KNOWN_SCHEMA_KEYS)
    extra = max(0, len(reply) - len(known))
    return f"schema_validation_failed(keys={'+'.join(known[:4]) or 'none'},extra={extra})"


def response_chars(response) -> int:
    if response is None:
        return 0
    text = getattr(response, 'text', None)
    if isinstance(text, str):
        return len(text)
    content = getattr(response, 'content', None)
    return len(content) if isinstance(content, (bytes, bytearray, memoryview)) else 0


def safe_obj_chars(value) -> int:
    if isinstance(value, str):
        return len(value)
    try:
        return len(json.dumps(value, ensure_ascii=False))
    except Exception:
        return 0


def format_kv(fields: list[tuple[str, object]]) -> str:
    return ' '.join(f'{k}=none' if v is None else f'{k}={v}' for k, v in fields)
