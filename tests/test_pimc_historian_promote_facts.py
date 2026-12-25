"""Regression tests for pimc.historian.promote_facts independent switch."""
import json
import re
from unittest.mock import Mock

import httpx
import pytest

from pimc import PiMagicContextEngine, config, dreamer as dreamer_mod, historian as hist_mod, tools
from pimc.commands import dispatch
from pimc.facts import promote_chapter_facts_durable, promote_pending
from pimc.store import MARK, Store, dump


HIST_CFG = dict(model='hist-model', base_url='https://historian.invalid/v1')
DREAM_CFG = dict(model='dream-model', base_url='https://dreamer.invalid/v1')
_TAG_RE = re.compile(rf'{re.escape(MARK)}(\d+){re.escape(MARK)}')


def _make_hist_responder(title, fact_text, *, importance=0.85, p1=None):
    def respond(cfg, instruction, data):
        tags = [int(m) for m in _TAG_RE.findall(data['transcript'])]
        lo, hi = tags[0], tags[-1]
        return {
            'chapters': [{
                'start_tag': lo,
                'end_tag': hi,
                'title': title,
                'p1': p1 or f'P1 detailed chapter summary for {title} ({lo}..{hi})',
                'p2': f'P2 recap for {title}',
                'p3': f'P3 gist for {title}',
                'p4': f'P4 index {title}',
                'importance': 0.75,
                'facts': [{'content': fact_text, 'category': 'decision', 'importance': importance}],
            }],
        }

    return respond


def _turns(n_pairs, prefix='turn'):
    msgs = []
    for i in range(n_pairs):
        msgs.append({'role': 'user', 'content': f'{prefix} user question {i} ' + ('detail ' * 40)})
        msgs.append({'role': 'assistant', 'content': f'{prefix} assistant reply {i} ' + ('answer ' * 40)})
    return msgs


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def reject(*args, **kwargs):
        pytest.fail('unexpected real HTTP request')

    monkeypatch.setattr(httpx, 'post', reject)


def test_default_promote_facts_true_preserves_historian_memory_promotion(tmp_path, monkeypatch):
    fact_text = 'Default switch still promotes historian chapter facts'
    monkeypatch.setattr(
        hist_mod,
        'chat_json',
        Mock(side_effect=_make_hist_responder('DefaultChapter', fact_text)),
    )
    engine = PiMagicContextEngine(
        tmp_path / 'default.db',
        embedding={'provider': 'off'},
        historian=HIST_CFG,
        compaction=dict(protect_last_n=2, max_tail_messages=2, tail_tokens=1, stage_tokens=100),
    )
    try:
        engine.on_session_start('s-default', scope_key='proj-default')
        msgs = _turns(3, 'default')
        engine.on_turn_complete(msgs)
        assert engine.historian.future is not None
        engine.historian.future.result(timeout=5)
        engine.compress(msgs, force=True)

        status = json.loads(dispatch(engine, 'ctx-status', ''))
        assert status['historian']['promote_facts'] is True

        db = engine.store.db
        chaps = db.execute('SELECT title, p1, p4, is_fallback, status, facts_promoted_at FROM compartments').fetchall()
        assert chaps and all(c['title'] == 'DefaultChapter' for c in chaps)
        assert all(c['is_fallback'] == 0 and c['status'] == 'materialized' for c in chaps)
        assert all(c['facts_promoted_at'] is not None for c in chaps)

        mem_rows = db.execute('SELECT content, source_kind FROM memories').fetchall()
        assert [(r['content'], r['source_kind']) for r in mem_rows] == [(fact_text, 'historian')]
    finally:
        engine.close()


def test_promote_facts_false_keeps_llm_p1_p4_chapters_across_all_paths_without_historian_memories(
    tmp_path, monkeypatch,
):
    staged_fact = 'Pagination path historian fact must stay out of memories'
    recomp_fact = 'Recomp path historian fact must stay out of memories'
    upgrade_fact = 'Upgrade path historian fact must stay out of memories'
    existing_shared_fact = 'Existing manual memory should not have importance bumped'

    hist_chat = Mock(side_effect=_make_hist_responder('StageChapter', staged_fact, importance=0.95))
    monkeypatch.setattr(hist_mod, 'chat_json', hist_chat)

    engine = PiMagicContextEngine(
        tmp_path / 'no_promote.db',
        embedding={'provider': 'off'},
        historian=HIST_CFG | {'promote_facts': False},
        compaction=dict(protect_last_n=2, max_tail_messages=2, tail_tokens=1, stage_tokens=100),
    )
    try:
        engine.on_session_start('s-nopromote', scope_key='proj-nopromote')
        # Pre-populate a manual memory with matching content at low importance to ensure
        # historian facts neither insert new rows nor bump existing memory importance.
        engine.handle_tool_call(
            'ctx_memory',
            {'action': 'write', 'content': staged_fact, 'category': 'decision', 'importance': 0.2},
        )
        engine.handle_tool_call(
            'ctx_memory',
            {'action': 'write', 'content': existing_shared_fact, 'category': 'fact', 'importance': 0.3},
        )

        # 1) Stage + pagination (compress)
        msgs = _turns(3, 'stage')
        engine.on_turn_complete(msgs)
        assert engine.historian.future is not None
        engine.historian.future.result(timeout=5)
        assert hist_chat.call_count >= 1

        engine.compress(msgs, force=True)
        db = engine.store.db
        chaps = db.execute(
            'SELECT title, p1, p2, p3, p4, facts, is_fallback, status, facts_promoted_at FROM compartments',
        ).fetchall()
        assert chaps
        for chap in chaps:
            assert chap['title'] == 'StageChapter'
            assert 'P1 detailed chapter summary for StageChapter' in chap['p1']
            assert chap['p2'] == 'P2 recap for StageChapter'
            assert chap['p3'] == 'P3 gist for StageChapter'
            assert chap['p4'] == 'P4 index StageChapter'
            assert json.loads(chap['facts'])[0]['content'] == staged_fact
            assert chap['is_fallback'] == 0 and chap['status'] == 'materialized'
            assert chap['facts_promoted_at'] is None

        # <session-history> still renders the LLM chapter summary
        rendered_history = engine.historian.render(engine.scope)
        assert 'StageChapter' in rendered_history

        assert db.execute("SELECT count(*) FROM memories WHERE source_kind='historian'").fetchone()[0] == 0
        low_imp = db.execute('SELECT importance FROM memories WHERE content=?', (staged_fact,)).fetchone()[0]
        assert low_imp == pytest.approx(0.2)

        status = json.loads(dispatch(engine, 'ctx-status', ''))
        assert status['historian']['promote_facts'] is False
        assert status['historian']['llm_successes'] >= 1

        # 2) /ctx-recomp rebuilds P1-P4 via Historian LLM without promoting facts
        hist_chat.side_effect = _make_hist_responder('RecompChapter', recomp_fact)
        out = dispatch(engine, 'ctx-recomp', '')
        assert 'rebuilt 4' in out
        chaps_recomp = db.execute(
            'SELECT title, p1, is_fallback, status, facts_promoted_at FROM compartments',
        ).fetchall()
        assert chaps_recomp and all(c['title'] == 'RecompChapter' for c in chaps_recomp)
        assert all(c['is_fallback'] == 0 and c['status'] == 'materialized' for c in chaps_recomp)
        assert all(c['facts_promoted_at'] is None for c in chaps_recomp)
        assert db.execute("SELECT count(*) FROM memories WHERE source_kind='historian'").fetchone()[0] == 0

        # 3) Fallback async upgrade (upgrade_fallbacks) upgrades to LLM P1-P4 without promoting facts
        more_msgs = msgs + _turns(1, 'fallback')
        hist_chat.side_effect = RuntimeError('temporary LLM outage')
        # compress() normally schedules upgrade_fallbacks in the background; suppress that
        # auto-schedule here so the explicit schedule_upgrade() assertion is deterministic.
        with monkeypatch.context() as patch:
            patch.setattr(engine, '_schedule_consolidation', lambda now: None)
            engine.compress(more_msgs, force=True)
        fb_row = db.execute(
            "SELECT id, start_tag, end_tag, is_fallback FROM compartments WHERE is_fallback=1 AND status='materialized'",
        ).fetchone()
        assert fb_row is not None

        hist_chat.side_effect = _make_hist_responder('UpgradedChapter', upgrade_fact)
        fut = engine.historian.schedule_upgrade(engine.scope)
        assert fut is not None and fut.result(timeout=5) == 1

        upgraded = db.execute('SELECT title, p1, is_fallback, facts_promoted_at FROM compartments WHERE id=?',
                              (fb_row['id'],)).fetchone()
        assert upgraded['title'] == 'UpgradedChapter'
        assert upgraded['is_fallback'] == 0
        assert upgraded['facts_promoted_at'] is None
        assert db.execute("SELECT count(*) FROM memories WHERE source_kind='historian'").fetchone()[0] == 0

        # 4) In-place session reset (/new fold) also materializes without promoting facts
        reset_msgs = more_msgs + _turns(1, 'reset')
        engine.on_turn_complete(reset_msgs)
        if engine.historian.future is not None:
            engine.historian.future.result(timeout=5)
        engine.on_session_reset(mode='fold')
        assert db.execute("SELECT count(*) FROM memories WHERE source_kind='historian'").fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM compartments WHERE facts_promoted_at IS NOT NULL').fetchone()[0] == 0
    finally:
        engine.close()


def test_startup_backfill_skips_when_promote_facts_false_preserves_existing_and_can_backfill_later(tmp_path):
    db_path = tmp_path / 'hermes_home' / 'memory' / 'pimc_context.db'
    db_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_hist_fact = 'Pre-existing historian memory must never be deleted or archived'
    pending_fact = 'Unpromoted chapter fact stays pending while promote_facts is false'

    store = Store(db_path, embeddings=Mock())
    try:
        store.bind('scope-a', 'sess-a')
        with store.db:
            store.db.execute("UPDATE session_meta SET authorized_project='proj-a' WHERE scope_key='scope-a'")
            store.db.execute(
                '''INSERT INTO memories(scope_key, content, category, importance, source_kind, status, created_at, updated_at)
                   VALUES('proj-a', ?, 'fact', 0.7, 'historian', 'active', 10, 10)''',
                (legacy_hist_fact,),
            )
            store.db.execute(
                '''INSERT INTO compartments(scope_key, start_tag, end_tag, title, p1, status, is_fallback, facts, created_at)
                   VALUES('scope-a', 1, 2, 'PendingChap', 'Pending P1', 'materialized', 0, ?, 20)''',
                (dump([{'content': pending_fact, 'category': 'architecture', 'importance': 0.8}]),),
            )
    finally:
        store.close()

    # Configure hermes_home with promote_facts: false and test both start_existing_maintenance and _open
    cfg_yaml = tmp_path / 'hermes_home' / 'config.yaml'
    cfg_yaml.write_text(
        'pimc:\n'
        '  memory:\n'
        '    enabled: true\n'
        '  dreamer:\n'
        '    enabled: true\n'
        '  historian:\n'
        '    enabled: true\n'
        '    promote_facts: false\n',
        encoding='utf-8',
    )

    eng_disabled = PiMagicContextEngine(embedding={'provider': 'off'})
    try:
        eng_disabled.start_existing_maintenance(tmp_path / 'hermes_home')
        eng_disabled.on_session_start('sess-a', scope_key='scope-a', hermes_home=tmp_path / 'hermes_home')
        eng_disabled.historian.pool.submit(lambda: None).result(timeout=5)

        db = eng_disabled.store.db
        rows = db.execute("SELECT content, source_kind, status FROM memories WHERE scope_key='proj-a'").fetchall()
        assert [(r['content'], r['source_kind'], r['status']) for r in rows] == [
            (legacy_hist_fact, 'historian', 'active'),
        ]
        assert db.execute("SELECT facts_promoted_at FROM compartments WHERE scope_key='scope-a'").fetchone()[0] is None
    finally:
        eng_disabled.close()

    # Re-enabling promote_facts: true later allows pending chapters (facts_promoted_at IS NULL) to backfill
    cfg_yaml.write_text(
        'pimc:\n'
        '  historian:\n'
        '    promote_facts: true\n',
        encoding='utf-8',
    )
    eng_enabled = PiMagicContextEngine(embedding={'provider': 'off'})
    try:
        eng_enabled.on_session_start('sess-a', scope_key='scope-a', hermes_home=tmp_path / 'hermes_home')
        eng_enabled.historian.pool.submit(lambda: None).result(timeout=5)

        db = eng_enabled.store.db
        contents = {r['content'] for r in db.execute("SELECT content FROM memories WHERE scope_key='proj-a' AND status='active'")}
        assert contents == {legacy_hist_fact, pending_fact}
        assert db.execute("SELECT facts_promoted_at FROM compartments WHERE scope_key='scope-a'").fetchone()[0] is not None
    finally:
        eng_enabled.close()


def test_manual_ctx_memory_and_dreamer_still_write_when_historian_promote_facts_false(tmp_path, monkeypatch):
    hist_fact = 'Raw historian chapter fact not auto-promoted'
    manual_fact = 'Manual ctx_memory decision stays writable and visible'
    dreamer_fact = 'Dreamer consolidated architectural memory from P1 chapter'

    monkeypatch.setattr(
        hist_mod,
        'chat_json',
        Mock(side_effect=_make_hist_responder('ArchChapter', hist_fact, p1='Adopted SQLite WAL mode for local state')),
    )

    seen_dreamer_chapters = []

    def fake_dreamer_chat(cfg, instruction, data):
        seen_dreamer_chapters.extend(data.get('chapters', []))
        cid = data['chapters'][0]['id']
        return {
            'operations': [{
                'action': 'add',
                'chapter_ids': [cid],
                'content': dreamer_fact,
                'category': 'architecture',
                'importance': 0.9,
            }],
        }

    monkeypatch.setattr(dreamer_mod, 'chat_json', fake_dreamer_chat)

    engine = PiMagicContextEngine(
        tmp_path / 'coexist.db',
        embedding={'provider': 'off'},
        historian=HIST_CFG | {'promote_facts': False},
        dreamer=DREAM_CFG,
        compaction=dict(protect_last_n=2, max_tail_messages=2, tail_tokens=1, stage_tokens=100),
    )
    try:
        engine.on_session_start('s-coexist', scope_key='proj-coexist')

        # Manual ctx_memory write works normally
        write_res = json.loads(engine.handle_tool_call(
            'ctx_memory',
            {'action': 'write', 'content': manual_fact, 'category': 'decision', 'importance': 0.8},
        ))
        assert isinstance(write_res['id'], int)

        # Historian stages & materializes P1-P4 chapter without promoting hist_fact
        msgs = _turns(3, 'coexist')
        engine.on_turn_complete(msgs)
        assert engine.historian.future is not None
        engine.historian.future.result(timeout=5)
        engine.compress(msgs, force=True)

        # Dreamer still receives the materialized Historian P1 chapter (and chapter facts) and writes memories
        dream_out = dispatch(engine, 'ctx-dream', 'consolidate --force')
        assert 'queued' in dream_out
        engine.dreamer.pool.submit(lambda: None).result(timeout=5)

        assert len(seen_dreamer_chapters) >= 1
        assert 'Adopted SQLite WAL mode' in seen_dreamer_chapters[0]['p1']
        assert seen_dreamer_chapters[0]['facts'][0]['content'] == hist_fact

        rows = engine.store.db.execute(
            'SELECT content, source_kind, status FROM memories ORDER BY id',
        ).fetchall()
        assert [(r['content'], r['source_kind'], r['status']) for r in rows] == [
            (manual_fact, 'manual', 'active'),
            (dreamer_fact, 'dreamer', 'active'),
        ]
        board = tools.project_block(engine.store, engine.project, 8000)
        assert manual_fact in board and dreamer_fact in board and hist_fact not in board
    finally:
        engine.close()


def test_direct_facts_helpers_and_historian_reject_promotion_or_bad_bool():
    store = Store(embeddings=Mock())
    try:
        store.bind('sc', 'sid')
        with store.db:
            store.db.execute("UPDATE session_meta SET authorized_project='pr' WHERE scope_key='sc'")
            cid = store.db.execute(
                '''INSERT INTO compartments(scope_key, start_tag, end_tag, status, is_fallback, facts)
                   VALUES('sc', 1, 2, 'materialized', 0, ?)''',
                (dump(['Direct helper fact should stay pending']),),
            ).lastrowid
            assert promote_chapter_facts_durable(store, 'pr', 'sc', cid, None, 100, promote_facts=False) == 0
            assert promote_pending(store, 'sc', 'pr', 100, promote_facts=False) == 0
            assert store.db.execute('SELECT facts_promoted_at FROM compartments WHERE id=?', (cid,)).fetchone()[0] is None
            assert store.db.execute('SELECT count(*) FROM memories').fetchone()[0] == 0

        with pytest.raises(config.ConfigError, match='historian\\.promote_facts'):
            hist = hist_mod.Historian(store, HIST_CFG | {'promote_facts': 'invalid-bool'})
            hist.pool.shutdown(wait=True)
    finally:
        store.close()
