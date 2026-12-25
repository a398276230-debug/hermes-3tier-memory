"""One owner per database, shared by all per-request clones."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .dreamer import Dreamer
from .embeddings import Embeddings
from .historian import Historian
from .scheduler import DreamScheduler
from .store import Store


def _embedding_cfg(path, config):
    cfg = config['embedding'].copy()
    if not cfg.get('usage_db') and getattr(cfg, 'hermes_home', None):
        if str(path) == ':memory:':
            cfg.hermes_home = None
        else:
            expected = (Path(cfg.hermes_home) / 'memory' / 'pimc_context.db').resolve()
            if Path(path).resolve() != expected:
                cfg.hermes_home = None
    return cfg


class RuntimeBundle:
    def __init__(self, path, state_path, session_db, config):
        self._path = path
        self.store = Store(path, state_path, session_db, embeddings=Embeddings(_embedding_cfg(path, config)))
        self.historian = Historian(self.store, config['historian'], stage_tokens=config['compaction']['stage_tokens'])
        self.dreamer_pool = ThreadPoolExecutor(1, thread_name_prefix='pimc-dream')
        self.index_pool = ThreadPoolExecutor(1, thread_name_prefix='pimc-index')
        self.historian.index_pool = self.index_pool
        self.dreamer = Dreamer(self.store, config['dreamer'], self.dreamer_pool, historian=self.historian,
                               index_pool=self.index_pool)
        self.scheduler = DreamScheduler(self.store, self.dreamer, config)
        self.update(config)
        if self.historian.memory_enabled and self.historian.promote_facts:
            self.historian.pool.submit(self._backfill)
        if str(path) != ':memory:':
            self.scheduler.start()

    def _backfill(self):
        import time
        from .facts import promote_pending
        if not (self.historian.memory_enabled and self.historian.promote_facts):
            return
        with self.store.lock:
            projects = self.store.db.execute('''SELECT DISTINCT c.scope_key,m.authorized_project
                FROM compartments c JOIN session_meta m USING(scope_key)
                WHERE m.authorized_project IS NOT NULL AND c.status='materialized'
                  AND c.facts_promoted_at IS NULL AND coalesce(c.is_fallback,0)=0''').fetchall()
        for scope, project in projects:
            with self.store.lock, self.store.db:
                promote_pending(
                    self.store, scope, project, time.time(),
                    memory_enabled=self.historian.memory_enabled,
                    promote_facts=self.historian.promote_facts,
                )

    def update(self, config):
        self.historian.update_config(config['historian'], stage_tokens=config['compaction']['stage_tokens'])
        self.dreamer.update_config(config['dreamer'])
        self.scheduler.update_config(config)
        self.historian.memory_enabled = self.dreamer.memory_enabled = config['memory']['enabled']
        self.dreamer.memory_budget = config['memory']['budget_tokens']
        emb_cfg = _embedding_cfg(self._path, config)
        if (self.store.embeddings._cfg != emb_cfg
                or getattr(self.store.embeddings._cfg, 'hermes_home', None) != getattr(emb_cfg, 'hermes_home', None)):
            with self.store.lock:
                self.store.embeddings = Embeddings(emb_cfg)

    def close(self):
        self.scheduler.stop()
        self.historian.pool.shutdown(wait=True)
        self.dreamer_pool.shutdown(wait=True)
        self.index_pool.shutdown(wait=True)
        self.store.close()
