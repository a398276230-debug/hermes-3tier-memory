"""Read-only aggregation, alert thresholds, and monthly budget brake for PiMC embeddings."""
from collections.abc import Mapping
from datetime import datetime, timedelta
import logging
from pathlib import Path
import sqlite3

from .http_sanitize import safe_model
from .usage_store import (
    DASHBOARD_URL, DEFAULT_FREE_QUOTA_TOKENS, DISCLAIMER_TEXT, PRICES_PER_MILLION,
    call_encode, call_encode_batch, classify_remote_error, estimate_input_tokens,
    local_time_parts, record_usage, resolve_price_per_million, usage_path,
)

__all__ = [
    'DASHBOARD_URL', 'DEFAULT_FREE_QUOTA_TOKENS', 'DISCLAIMER_TEXT', 'PRICES_PER_MILLION',
    'budget_reached', 'call_encode', 'call_encode_batch', 'classify_remote_error',
    'estimate_input_tokens', 'record_usage', 'resolve_price_per_million',
    'usage_path', 'usage_report', 'usage_status',
]

log = logging.getLogger(__name__)
_DEFAULT_LOCAL_MODEL = 'Xenova/all-MiniLM-L6-v2'
_HTTP_429_CODES = ('http_429', 'rate_limited', 'rate_limit_exceeded', 'rate_limit_error', 'too_many_requests')


def _normalize_provider(cfg: Mapping) -> str:
    if not cfg.get('enabled', True):
        return 'disabled'
    raw = str(cfg.get('provider') or '').strip().lower()
    if raw in ('off', 'disabled', 'none'):
        return 'disabled'
    if raw in ('openai-compatible', 'openai', 'synapse', 'remote'):
        return 'openai-compatible'
    if raw in ('local', 'local-onnx', 'onnx'):
        return 'local'
    model = str(cfg.get('model') or '').strip().lower()
    if (model in PRICES_PER_MILLION or cfg.get('base_url') or cfg.get('endpoint')
            or cfg.get('price_per_million_usd') or cfg.get('monthly_budget_usd')):
        return 'openai-compatible'
    return 'local'


def _open_readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA query_only=ON')
    conn.execute('PRAGMA busy_timeout=5000')
    return conn


def _compute_alerts(used_model_tokens: int, free_quota: int, budget_blocked: bool) -> tuple[str, list[str]]:
    alerts, level = [], 'normal'
    if free_quota > 0:
        for threshold, code, next_level in (
            (25, 'free_quota_25', 'notice'),
            (50, 'free_quota_50', 'warn'),
            (90, 'free_quota_90', 'critical'),
        ):
            if used_model_tokens * 100 >= threshold * free_quota:
                alerts.append(code)
                level = next_level
    if budget_blocked:
        alerts.append('budget_blocked')
        level = 'critical'
    return level, alerts


def _empty_status(*, enabled: bool, ledger_path: str | None, provider: str, model: str | None,
                  price: float | None, free_quota: int, budget_usd: float, hard_stop: bool) -> dict:
    default_cost = 0.0 if (price is not None or provider == 'local') else None
    return dict(
        enabled=enabled, available=False, ledger_path=ledger_path, provider=provider, model=model,
        price_per_million_usd=price, free_quota_tokens=free_quota, usage_exact=True,
        used_total_tokens=0, used_model_tokens=0, used_today_tokens=0, used_month_tokens=0,
        free_remaining_estimate=free_quota, free_used_percent=0.0, billable_tokens_month=0,
        estimated_cost_total_usd=default_cost, estimated_cost_month_usd=default_cost,
        budget_monthly_usd=budget_usd, hard_stop=hard_stop, budget_blocked=False,
        alert_level='normal', alerts=[], last_request_at=None, last_source=None, last_error=None,
        error_count_24h=0, http_429_count_24h=0, by_source=[],
        disclaimer=DISCLAIMER_TEXT, dashboard_url=DASHBOARD_URL,
    )


def _query_ledger(conn: sqlite3.Connection, *, now_ts: int, max_ts: int | None,
                  today_str: str, month_str: str, provider: str, model: str | None,
                  cfg_price, price: float | None, free_quota: int,
                  budget_usd: float, hard_stop: bool) -> tuple[dict, list[dict]]:
    params = {'day': today_str, 'month': month_str, 'max_ts': max_ts, 'win_lo': now_ts - 86400}
    used_total, used_today, used_month, est_rows = conn.execute(
        '''SELECT
            COALESCE(SUM(CASE WHEN status='ok' THEN total_tokens ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN status='ok' AND day=:day THEN total_tokens ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN status='ok' AND month=:month THEN total_tokens ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN status='ok' AND estimated_tokens!=0 THEN 1 ELSE 0 END), 0)
           FROM embedding_usage WHERE (:max_ts IS NULL OR ts <= :max_ts)''',
        params,
    ).fetchone()

    model_rows = conn.execute(
        '''SELECT model,
            COALESCE(SUM(total_tokens), 0) AS total_tok,
            COALESCE(SUM(CASE WHEN month < :month THEN total_tokens ELSE 0 END), 0) AS prior_tok,
            COALESCE(SUM(CASE WHEN month = :month THEN total_tokens ELSE 0 END), 0) AS month_tok,
            COUNT(*) AS requests, MAX(price_per_million_usd) AS row_price
           FROM embedding_usage WHERE status='ok' AND (:max_ts IS NULL OR ts <= :max_ts)
           GROUP BY model ORDER BY total_tok DESC, model ASC''',
        params,
    ).fetchall()

    used_model = billable_month_total = 0
    cost_month_acc = cost_total_acc = 0.0
    any_unpriced_active = (provider == 'openai-compatible' and price is None)
    by_model: list[dict] = []

    for r in model_rows:
        m_name = r['model']
        m_total, m_prior, m_month = int(r['total_tok'] or 0), int(r['prior_tok'] or 0), int(r['month_tok'] or 0)
        if m_name == model:
            used_model = m_total
        m_bill_month = max(0, m_month - max(0, free_quota - m_prior))
        m_bill_total = max(0, m_total - free_quota)
        billable_month_total += m_bill_month

        m_price = price if m_name == model else resolve_price_per_million(m_name, cfg_price)
        if m_price is None and m_name != model and r['row_price'] is not None:
            m_price = float(r['row_price'])
        if m_price is None:
            any_unpriced_active = True
            m_cost_month = m_cost_total = None
        else:
            m_cost_month = round((m_bill_month * m_price) / 1_000_000.0, 6)
            m_cost_total = round((m_bill_total * m_price) / 1_000_000.0, 6)
            cost_month_acc += (m_bill_month * m_price) / 1_000_000.0
            cost_total_acc += (m_bill_total * m_price) / 1_000_000.0
        by_model.append(dict(
            model=m_name, tokens=m_total, month_tokens=m_month, requests=int(r['requests'] or 0),
            billable_tokens_month=m_bill_month, price_per_million_usd=m_price,
            estimated_cost_month_usd=m_cost_month, estimated_cost_total_usd=m_cost_total,
        ))

    est_cost_month = None if any_unpriced_active else round(max(0.0, cost_month_acc), 6)
    est_cost_total = None if any_unpriced_active else round(max(0.0, cost_total_acc), 6)
    free_rem = max(0, free_quota - used_model)
    free_pct = round(min(100.0, (used_model * 100.0) / free_quota), 8) if free_quota > 0 else 0.0
    budget_blocked = bool(
        provider == 'openai-compatible' and hard_stop and budget_usd > 0
        and est_cost_month is not None and est_cost_month >= budget_usd
    )
    alert_level, alerts = _compute_alerts(used_model, free_quota, budget_blocked)

    source_rows = conn.execute(
        '''SELECT source, COALESCE(SUM(total_tokens), 0) AS tokens, COUNT(*) AS requests
           FROM embedding_usage WHERE status='ok' AND (:max_ts IS NULL OR ts <= :max_ts)
           GROUP BY source ORDER BY tokens DESC, requests DESC, source ASC''',
        params,
    ).fetchall()
    by_source = [dict(source=r['source'], tokens=int(r['tokens'] or 0), requests=int(r['requests'] or 0))
                 for r in source_rows]
    last_row = conn.execute(
        'SELECT ts, source FROM embedding_usage WHERE (:max_ts IS NULL OR ts <= :max_ts) ORDER BY ts DESC, id DESC LIMIT 1',
        params,
    ).fetchone()
    last_err = conn.execute(
        "SELECT error_code FROM embedding_usage WHERE status='error' AND (:max_ts IS NULL OR ts <= :max_ts) ORDER BY ts DESC, id DESC LIMIT 1",
        params,
    ).fetchone()
    err_24h, err_429 = conn.execute(
        f'''SELECT COUNT(*), COALESCE(SUM(CASE WHEN error_code IN ({",".join("?" for _ in _HTTP_429_CODES)}) THEN 1 ELSE 0 END), 0)
            FROM embedding_usage WHERE status='error' AND ts >= ? AND (? IS NULL OR ts <= ?)''',
        (*_HTTP_429_CODES, params['win_lo'], max_ts, max_ts),
    ).fetchone()

    summary = dict(
        usage_exact=(int(est_rows or 0) == 0), used_total_tokens=int(used_total or 0),
        used_model_tokens=used_model, used_today_tokens=int(used_today or 0),
        used_month_tokens=int(used_month or 0), free_remaining_estimate=free_rem,
        free_used_percent=free_pct, billable_tokens_month=billable_month_total,
        estimated_cost_total_usd=est_cost_total, estimated_cost_month_usd=est_cost_month,
        budget_blocked=budget_blocked, alert_level=alert_level, alerts=alerts,
        last_request_at=(int(last_row['ts']) if last_row else None),
        last_source=(last_row['source'] if last_row else None),
        last_error=(last_err['error_code'] if last_err else None),
        error_count_24h=int(err_24h or 0), http_429_count_24h=int(err_429 or 0),
        by_source=by_source,
    )
    return summary, by_model


def usage_status(cfg, *, now=None) -> dict:
    """Return a JSON-safe usage summary without creating or mutating any database."""
    mapping = cfg if isinstance(cfg, Mapping) else {}
    enabled = bool(mapping.get('usage_enabled', True))
    provider = _normalize_provider(mapping)
    raw_model = mapping.get('model')
    model = safe_model(raw_model) if raw_model else (_DEFAULT_LOCAL_MODEL if provider == 'local' else None)
    free_quota = max(1, int(mapping.get('free_quota_tokens') or DEFAULT_FREE_QUOTA_TOKENS))
    cfg_price = mapping.get('price_per_million_usd', 0.0)
    price = resolve_price_per_million(model, cfg_price) if provider == 'openai-compatible' else None
    budget_usd = max(0.0, float(mapping.get('monthly_budget_usd') or 0.0))
    hard_stop = bool(mapping.get('hard_stop', True))
    path = usage_path(cfg)
    base = _empty_status(
        enabled=enabled, ledger_path=(str(path) if path is not None else None),
        provider=provider, model=model, price=price, free_quota=free_quota,
        budget_usd=budget_usd, hard_stop=hard_stop,
    )
    if not enabled or path is None or not path.is_file():
        return base
    try:
        now_ts, today_str, month_str = local_time_parts(now)
        max_ts = now_ts if now is not None else None
        conn = _open_readonly(path)
        try:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='embedding_usage'").fetchone():
                return base
            summary, _ = _query_ledger(
                conn, now_ts=now_ts, max_ts=max_ts, today_str=today_str, month_str=month_str,
                provider=provider, model=model, cfg_price=cfg_price, price=price,
                free_quota=free_quota, budget_usd=budget_usd, hard_stop=hard_stop,
            )
        finally:
            conn.close()
        return base | dict(available=True) | summary
    except Exception:
        log.warning('PiMC embedding usage ledger read failed; reporting unavailable')
        return base


def budget_reached(cfg, *, now=None) -> bool:
    """Return True when monthly hard-stop budget is active and reached."""
    if not isinstance(cfg, Mapping) or not cfg.get('usage_enabled', True) or not cfg.get('hard_stop', True):
        return False
    try:
        budget = float(cfg.get('monthly_budget_usd') or 0.0)
    except (TypeError, ValueError):
        return False
    return budget > 0 and bool(usage_status(cfg, now=now).get('budget_blocked'))


def usage_report(
    db_path, *, days=30, model=None, provider='openai-compatible',
    free_quota_tokens=DEFAULT_FREE_QUOTA_TOKENS, price_per_million_usd=None,
    monthly_budget_usd=0.0, hard_stop=True, usage_enabled=True, now=None,
) -> dict:
    """Extended read-only usage report with daily trend and per-model breakdown."""
    cfg = dict(
        usage_enabled=usage_enabled, usage_db=(str(db_path) if db_path is not None else ''),
        provider=provider, model=model, free_quota_tokens=free_quota_tokens,
        price_per_million_usd=(0.0 if price_per_million_usd is None else price_per_million_usd),
        monthly_budget_usd=monthly_budget_usd, hard_stop=hard_stop,
    )
    status = usage_status(cfg, now=now)
    status['daily'], status['by_model'] = [], []
    if not status['available'] or not status['ledger_path']:
        return status
    try:
        now_ts, today_str, month_str = local_time_parts(now)
        max_ts = now_ts if now is not None else None
        cutoff_day = (datetime.strptime(today_str, '%Y-%m-%d') - timedelta(days=max(1, int(days)) - 1)).strftime('%Y-%m-%d')
        conn = _open_readonly(Path(status['ledger_path']))
        try:
            _, by_model = _query_ledger(
                conn, now_ts=now_ts, max_ts=max_ts, today_str=today_str, month_str=month_str,
                provider=status['provider'], model=status['model'],
                cfg_price=cfg['price_per_million_usd'], price=status['price_per_million_usd'],
                free_quota=status['free_quota_tokens'], budget_usd=status['budget_monthly_usd'],
                hard_stop=status['hard_stop'],
            )
            daily_rows = conn.execute(
                '''SELECT day,
                    COALESCE(SUM(CASE WHEN status='ok' THEN total_tokens ELSE 0 END), 0) AS tokens,
                    COALESCE(SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END), 0) AS requests,
                    COALESCE(SUM(CASE WHEN status='error' THEN 1 ELSE 0 END), 0) AS errors
                   FROM embedding_usage
                   WHERE day >= ? AND day <= ? AND (? IS NULL OR ts <= ?)
                   GROUP BY day ORDER BY day ASC''',
                (cutoff_day, today_str, max_ts, max_ts),
            ).fetchall()
        finally:
            conn.close()
        status['by_model'] = by_model
        status['daily'] = [dict(day=r['day'], tokens=int(r['tokens'] or 0),
                                requests=int(r['requests'] or 0), errors=int(r['errors'] or 0))
                           for r in daily_rows]
    except Exception:
        log.warning('PiMC embedding usage report read failed; returning partial status')
    return status
