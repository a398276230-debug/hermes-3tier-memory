import json
from contextvars import copy_context


class EngineMaintenanceMixin:
    def queue_vectors(self, *, project=None):
        if self.store.embeddings.backend == 'disabled':
            return
        with self.store.lock:
            job = self._usage.vector_job
            if job is None or job.done():
                self._usage.vector_job = self.runtime.index_pool.submit(
                    copy_context().run, self.store.index_vectors, self.scope,
                    (project or self.project) if self.memory_enabled else None)

    def dream_project(self):
        """Cold slash commands may have no resident registry or turn actor.

        Reuse the last authenticated maintenance target. Never grant a caller
        read access or owner privileges from the previous audience.
        """
        if not self._actor_scope:
            with self.store.lock:
                audience = json.loads(self.store.meta(self.scope)['audience'] or '[]')
            if (isinstance(audience, list) and len(audience) >= 4 and audience[0] == self.scope
                    and audience[2] is True and isinstance(audience[3], str)):
                return audience[3]
        return self.project

    def _schedule_consolidation(self, now):
        # Capture the authorized target: a request clone can detach before the worker finishes.
        target = self.store, self.dreamer, self.scope, self.dream_project()
        future = self.historian.schedule_upgrade(self.scope)
        if future is not None:
            ctx = copy_context()

            def resume(job):
                if not job.cancelled() and not job.exception() and job.result():
                    ctx.run(self._maybe_schedule_dreamer, self.clock(), target)

            future.add_done_callback(resume)
        self._maybe_schedule_dreamer(now, target)

    def _maybe_schedule_dreamer(self, now: float, target=None):
        """Trigger incremental background Dreamer consolidation when enough new chapters materialize."""
        store, dreamer, scope, project = target or (self.store, self.dreamer, self.scope, self.project)
        if not self.memory_enabled:
            return
        dcfg = self.config.get('dreamer') or {}
        if not dcfg.get('enabled', True) or not dcfg.get('model') or not dcfg.get('base_url'):
            return
        auto_cfg = self.config.get('dreamer_auto') or {}
        min_chapters = max(1, int(auto_cfg.get('min_chapters', 3)))
        cooldown_s = float(auto_cfg.get('cooldown_s', 1800.0))
        with store.lock:
            meta = store.meta(scope)
            if not meta:
                return
            last_at = meta['last_dreamed_at']
            undreamed = len(dreamer.pending_chapters(scope, limit=min_chapters))
        if undreamed <= 0:
            return
        elapsed = None if last_at is None else (now - float(last_at))
        # Trigger immediately once >= min_chapters undreamed chapters accumulate (with 60s burst guard),
        # or when >=1 new chapter exists and >= cooldown_s has elapsed since the previous dream run.
        should_dream = (
            (undreamed >= min_chapters and (elapsed is None or elapsed >= min(60.0, cooldown_s)))
            or (undreamed >= 1 and elapsed is not None and elapsed >= cooldown_s)
        )
        if should_dream:
            dreamer.schedule(scope, project, incremental=True)
