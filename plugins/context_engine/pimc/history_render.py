"""Render materialized history independently of the size of the live request."""
from bisect import bisect_right
from datetime import datetime
from html import escape
import re

from .store import MARK, tokens


# pi-magic-context v0.49.125: decay-curve.ts, not the cost of the live tail.
_Z = (.201, .729, 1.322, 2.587)
_TIER_COST = (0, 322, 109, 35, 20, 0)


def compute_effective_half_life(importance, *, pressure=1.0):
    value = 50 if importance is None else float(importance)
    if value <= 1:
        value *= 100
    return 24 * 2 ** ((max(1, min(100, value)) - 50) / 25) / max(.1, pressure)


def decay_tier_for_age(age, importance, *, pressure=1.0):
    half = compute_effective_half_life(importance, pressure=pressure)
    return 1 + bisect_right(_Z, max(0, age) / half)


def adaptive_history_budget(context_length=128000, threshold_percent=None):
    return min(60000, max(12000, int(.35 * context_length)))


def budget_pressure(rows, budget):
    cost = sum(_TIER_COST[decay_tier_for_age(age, row['importance'])]
               for age, row in enumerate(rows))
    return max(.1, cost / budget) if budget > 0 else 1.


def _line(row, tier):
    coord = f"{MARK}{row['start_tag']}{MARK}-{MARK}{row['end_tag']}{MARK}"
    start = datetime.fromtimestamp(row['t0'] or 0)
    end = datetime.fromtimestamp(row['t1'] or row['t0'] or 0)
    date = start.strftime('%Y-%m-%d')
    title = escape(' '.join((row['title'] or '').split()), quote=False)
    text = escape(str(row[f'p{tier}'] or ''), quote=False)
    if tier == 4:
        return f'- {coord} · {date} · {title} P4 ' + ' '.join(text.split())
    until = end.strftime('%H:%M' if start.date() == end.date() else '%Y-%m-%d %H:%M')
    body = re.sub(r'^## ', ' ## ', text, flags=re.M)
    return f'## {coord} · {date} {start:%H:%M}..{until} · {title} [P{tier}]\n{body}'


def render_history(store, scope, budget, *, fold_tag=None):
    meta = store.meta(scope)
    fold = meta['fold_tag'] if fold_tag is None else fold_tag
    rows = store.db.execute('''SELECT c.*,coalesce(c.start_ts,a.created_at,c.created_at) t0,
        coalesce(c.end_ts,b.created_at,c.created_at) t1 FROM compartments c
        LEFT JOIN tags a ON a.scope_key=c.scope_key AND a.tag_number=c.start_tag
        LEFT JOIN tags b ON b.scope_key=c.scope_key AND b.tag_number=c.end_tag
        WHERE c.scope_key=? AND c.status='materialized' AND c.start_tag>=? ORDER BY c.end_tag DESC''',
        (scope, meta['history_floor_tag'])).fetchall()
    pressure = budget_pressure((r for r in rows if r['end_tag'] > fold), budget)
    store.history_pressure[scope] = pressure
    remaining = budget - 96
    lines, omitted = [], []
    for age, row in enumerate(rows):
        level = 4 if row['end_tag'] <= fold else decay_tier_for_age(age, row['importance'], pressure=pressure)
        for tier in range(level, 5):
            line = _line(row, tier)
            cost = tokens(line) + 1
            if cost <= remaining:
                lines.append(line)
                remaining -= cost
                break
        else:
            omitted.append(row)
    if omitted:
        lo, hi = omitted[-1]['start_tag'], omitted[0]['end_tag']
        lines.append(f'<!-- {len(omitted)} archived chapter(s) ({MARK}{lo}{MARK}-{MARK}{hi}{MARK}) '
                     'omitted; use ctx_search or ctx_expand -->')
    return '<session-history>\n' + '\n'.join(reversed(lines)) + '\n</session-history>'
