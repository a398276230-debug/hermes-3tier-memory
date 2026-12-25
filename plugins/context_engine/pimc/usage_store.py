"""SQLite ledger writer and redaction rules for PiMC remote embedding usage."""
from collections.abc import Mapping
from datetime import datetime
import logging
import math
from pathlib import Path
import re
import sqlite3
from threading import Lock
import time

from .facts import unsafe_fact
from .http_sanitize import _SAFE_TOKEN_RE, _SECRET_SUBSTR_RE, safe_model

log = logging.getLogger(__name__)

DEFAULT_FREE_QUOTA_TOKENS = 200_000_000
LEDGER_FILENAME = 'pimc_embedding_usage.db'
DASHBOARD_URL = 'https://dashboard.voyageai.com/organization/usage?tab=free-token'
DISCLAIMER_TEXT = '本地账本估算，最终以 Voyage Dashboard Free Usage 为准'

PRICES_PER_MILLION = {
    'voyage-4-large': 0.12,
    'voyage-4': 0.06,
    'voyage-4-lite': 0.02,
    'voyage-context-4': 0.12,
    'voyage-code-4': 0.12,
}

_SAFE_SOURCE_RE = re.compile(r'^[a-z0-9_-]{1,32}$')
_SAFE_ERRCODE_RE = re.compile(r'^[a-z0-9_:-]{1,48}$')
_TRANSPORT_CODES = frozenset({
    'service_disabled', 'missing_httpx', 'missing_base_url', 'missing_model',
    'unsupported_endpoint', 'connect_error', 'ssl_error', 'network_error',
    'proxy_error', 'connection_reset', 'protocol_error', 'invalid_url',
    'transport_error', 'transport',
})

SCHEMA_SQL = '''
CREATE TABLE IF NOT EXISTS embedding_usage (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts INTEGER NOT NULL,
  day TEXT NOT NULL,
  month TEXT NOT NULL,
  model TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'unknown',
  scope_key TEXT,
  project TEXT,
  total_tokens INTEGER NOT NULL DEFAULT 0,
  estimated_tokens INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'ok',
  error_code TEXT,
  price_per_million_usd REAL,
  estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
  request_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_embedding_usage_ts ON embedding_usage(ts);
CREATE INDEX IF NOT EXISTS idx_embedding_usage_day_model ON embedding_usage(day, model);
CREATE INDEX IF NOT EXISTS idx_embedding_usage_month_model ON embedding_usage(month, model);
'''

_LOCKS_GUARD = Lock()
_WRITE_LOCKS: dict[str, Lock] = {}


def _lock_for(path: Path) -> Lock:
    key = str(path.resolve())
    with _LOCKS_GUARD:
        if len(_WRITE_LOCKS) > 128:
            _WRITE_LOCKS.clear()
        return _WRITE_LOCKS.setdefault(key, Lock())


def usage_path(cfg) -> Path | None:
    """Resolve the standalone usage SQLite path without touching disk."""
    if isinstance(cfg, (str, Path)):
        text = str(cfg).strip()
        return Path(text).expanduser() if text else None
    if not isinstance(cfg, Mapping):
        return None
    raw = cfg.get('usage_db')
    home = getattr(cfg, 'hermes_home', None) or cfg.get('hermes_home')
    if isinstance(raw, Path):
        raw = str(raw)
    if isinstance(raw, str) and raw.strip():
        candidate = Path(raw.strip()).expanduser()
        if not candidate.is_absolute() and home:
            return Path(home).expanduser() / candidate
        return candidate
    if home:
        return Path(home).expanduser() / 'memory' / LEDGER_FILENAME
    return None


def resolve_price_per_million(model: str | None, configured_price=None) -> float | None:
    if configured_price is not None and not isinstance(configured_price, bool):
        try:
            override = float(configured_price)
            if math.isfinite(override) and override > 0:
                return override
        except (TypeError, ValueError, OverflowError):
            pass
    if not isinstance(model, str) or not model.strip():
        return None
    return PRICES_PER_MILLION.get(model.strip().lower())


def local_time_parts(now=None) -> tuple[int, str, str]:
    """Return ``(utc_epoch_seconds, local_YYYY_MM_DD, local_YYYY_MM)``."""
    if now is None:
        ts_float = time.time()
        local_dt = datetime.fromtimestamp(ts_float).astimezone()
        return int(ts_float), local_dt.strftime('%Y-%m-%d'), local_dt.strftime('%Y-%m')
    if isinstance(now, datetime):
        local_dt = now.astimezone()
        return int(local_dt.timestamp()), local_dt.strftime('%Y-%m-%d'), local_dt.strftime('%Y-%m')
    ts_float = float(now)
    local_dt = datetime.fromtimestamp(ts_float).astimezone()
    return int(ts_float), local_dt.strftime('%Y-%m-%d'), local_dt.strftime('%Y-%m')


def estimate_input_tokens(payload_input) -> int:
    items = payload_input if isinstance(payload_input, (list, tuple)) else [payload_input]
    total = 0
    for item in items:
        if isinstance(item, str) and item:
            total += max(1, (len(item.encode('utf-8', 'replace')) + 3) // 4)
    return max(1, total)


def safe_source(source) -> str:
    if isinstance(source, str):
        norm = source.strip().lower()
        if _SAFE_SOURCE_RE.fullmatch(norm) and not _SECRET_SUBSTR_RE.search(norm):
            return norm
    return 'unknown'


def safe_scope(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if (len(text) > 256 or '\n' in text or '\r' in text
            or _SECRET_SUBSTR_RE.search(text) or unsafe_fact(text)):
        return 'redacted'
    return text


def safe_error_code(code) -> str:
    if isinstance(code, str):
        norm = re.sub(r'[\s]+', '_', code.strip().lower())
        if (_SAFE_ERRCODE_RE.fullmatch(norm)
                and not _SECRET_SUBSTR_RE.search(norm)
                and not unsafe_fact(norm)):
            return norm
    return 'transport'


def safe_request_id(request_id) -> str | None:
    if not isinstance(request_id, str):
        return None
    text = request_id.strip()
    if not text or text in ('none', 'redacted'):
        return None
    if (_SAFE_TOKEN_RE.fullmatch(text)
            and not _SECRET_SUBSTR_RE.search(text)
            and not unsafe_fact(text)):
        return text
    return None


def classify_remote_error(exc: BaseException, fallback_diag: Mapping | None = None) -> tuple[str, str | None]:
    """Derive a sanitized ``(error_code, request_id)`` without inspecting raw exception messages."""
    diag = getattr(exc, 'diagnostics', None)
    if not isinstance(diag, Mapping):
        diag = fallback_diag if isinstance(fallback_diag, Mapping) else {}
    req_id = safe_request_id(diag.get('request_id'))
    status = diag.get('http_status')
    raw_code = str(diag.get('error_code') or '').strip().lower()
    stage = str(diag.get('stage') or '').strip().lower()

    if status == 429 or raw_code in ('rate_limited', 'rate_limit_exceeded', 'rate_limit_error',
                                     'too_many_requests', 'http_429'):
        return 'http_429', req_id
    if isinstance(status, int) and status >= 400 and stage == 'http':
        return f'http_{status}', req_id
    if stage == 'decode' or raw_code in ('malformed_json', 'invalid_response'):
        return 'invalid_response', req_id
    if (stage == 'timeout' or 'timeout' in raw_code
            or isinstance(exc, TimeoutError) or 'timeout' in type(exc).__name__.lower()):
        return 'timeout', req_id
    if isinstance(exc, (ValueError, KeyError, TypeError, IndexError)):
        return 'invalid_response', req_id
    if raw_code in _TRANSPORT_CODES:
        return ('transport' if raw_code == 'transport_error' else raw_code), req_id
    return 'transport', req_id


def record_usage(
    cfg, *, model, total_tokens, source='unknown', scope_key=None, project=None,
    status='ok', error_code=None, estimated_tokens=False, now=None, request_id=None,
) -> None:
    """Persist one remote embedding event; never raise to callers or log sensitive text."""
    try:
        if isinstance(cfg, Mapping) and not cfg.get('usage_enabled', True):
            return
        path = usage_path(cfg)
        if path is None:
            return
        ts, day_str, month_str = local_time_parts(now)
        clean_model = safe_model(model)
        clean_source = safe_source(source)
        clean_scope = safe_scope(scope_key)
        clean_project = safe_scope(project)
        clean_status = 'ok' if status == 'ok' else 'error'
        clean_req_id = safe_request_id(request_id)
        cfg_price = cfg.get('price_per_million_usd') if isinstance(cfg, Mapping) else None
        price = resolve_price_per_million(clean_model, cfg_price)

        if clean_status == 'ok':
            toks = max(0, int(total_tokens or 0))
            est_flag = 1 if estimated_tokens else 0
            clean_err = None
            cost_usd = round((toks * price) / 1_000_000.0, 8) if price is not None else 0.0
        else:
            toks = 0
            est_flag = 0
            clean_err = safe_error_code(error_code or 'transport')
            cost_usd = 0.0

        lock = _lock_for(path)
        with lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(path), timeout=5.0)
            try:
                conn.execute('PRAGMA busy_timeout=5000')
                try:
                    conn.execute('PRAGMA journal_mode=WAL')
                except sqlite3.Error:
                    pass
                conn.executescript(SCHEMA_SQL)
                with conn:
                    conn.execute(
                        '''INSERT INTO embedding_usage(
                            ts, day, month, model, source, scope_key, project,
                            total_tokens, estimated_tokens, status, error_code,
                            price_per_million_usd, estimated_cost_usd, request_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                        (ts, day_str, month_str, clean_model, clean_source, clean_scope,
                         clean_project, toks, est_flag, clean_status, clean_err,
                         price, cost_usd, clean_req_id),
                    )
            finally:
                conn.close()
    except Exception:
        log.warning('PiMC embedding usage ledger write failed; skipping ledger update')


def _bind_usage_kwargs(fn, *, source, scope_key=None, project=None) -> dict:
    import inspect
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return {}
    candidate = {'source': source, 'scope_key': scope_key, 'project': project}
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return candidate
    return {k: v for k, v in candidate.items() if k in params}


def call_encode(model, text, *, source='unknown', scope_key=None, project=None):
    from .embeddings import Embeddings
    if type(model) is Embeddings and 'encode' not in vars(model):
        return model.encode(text, source=source, scope_key=scope_key, project=project)
    return model.encode(text, **_bind_usage_kwargs(
        model.encode, source=source, scope_key=scope_key, project=project,
    ))


def call_encode_batch(model, texts, *, source='unknown', scope_key=None, project=None):
    from .embeddings import Embeddings
    if type(model) is Embeddings and 'encode_batch' not in vars(model):
        return model.encode_batch(texts, source=source, scope_key=scope_key, project=project)
    return model.encode_batch(texts, **_bind_usage_kwargs(
        model.encode_batch, source=source, scope_key=scope_key, project=project,
    ))
