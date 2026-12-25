from threading import Event

import pytest

from pimc import PiMagicContextEngine
from pimc.history_render import (adaptive_history_budget, budget_pressure,
                                 compute_effective_half_life, decay_tier_for_age, render_history)


def test_official_costs_and_exact_boundaries():
    assert adaptive_history_budget(128000) == 44800
    assert adaptive_history_budget(400000) == 60000
    assert compute_effective_half_life(.5, pressure=.1) == 240
    assert [decay_tier_for_age(i, .5, pressure=.1) for i in (48, 49, 174, 175, 317, 318, 620, 621)] == [1,2,2,3,3,4,4,5]
    rows = [{'importance': .5}] * 80
    # v0.49.125 computeBudgetPressure: 5 P1, 13 P2, 14 P3, 31 P4; tier 5 costs zero.
    assert budget_pressure(rows, 10000) == pytest.approx((5*322 + 13*109 + 14*35 + 31*20) / 10000)


def test_cold_render_and_resource_isolation(tmp_path):
    path = tmp_path / 'index.db'
    engine = PiMagicContextEngine(path, config={'thresholds': {'emergency': .94}})
    hold = Event()
    try:
        engine._open()
        assert engine.thresholds['emergency'] == .94
        for pool in (engine.runtime.dreamer_pool, engine.runtime.index_pool):
            pool.submit(hold.wait, 10)
        assert engine.historian.pool.submit(lambda: True).result(timeout=.1)
        store = engine.store
        with store.db:
            store.db.executemany('''INSERT INTO compartments(scope_key,start_tag,end_tag,title,p1,importance,status,created_at)
              VALUES (?,?,?,'Title <x>',?,.5,'materialized',1700000000)''',
              [(engine.scope,i,i,'x'*300) for i in range(1,46)])
        doc = render_history(store, engine.scope, 44800)
        assert doc.count('[P1]') == 45 and 'omitted' not in doc and 'Title &lt;x&gt;' in doc
        assert store.history_pressure[engine.scope] == .1
    finally:
        hold.set()
        engine.close()
    reopened = PiMagicContextEngine(path)
    try:
        reopened._open()
        assert reopened.store.db.execute('pragma user_version').fetchone()[0] == 2
        assert reopened.store.db.execute('select count(*) from compartments').fetchone()[0] == 45
    finally:
        reopened.close()
