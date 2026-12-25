from .config import load_config


class EngineConfigMixin:
    def _configure(self, home=None):
        if home is not None:
            self._hermes_home = str(home)
        self.config = load_config(self._overrides, hermes_home=self._hermes_home)
        comp = self.config['compaction']
        self.protect_last_n = comp['protect_last_n']
        self._max_tail_messages = comp['max_tail_messages']
        self._tail_tokens = comp['tail_tokens']
        self._stage_tokens = comp['stage_tokens']
        self._keep_reasoning_tokens = self.config.get('keep_reasoning_tokens', 10000)
        self._output_reserve = self.config.get('output_reserve', 0)
        self._apply_cache_ttl()
        if hasattr(self, 'context_length'):
            self._apply_thresholds()

    @property
    def historian_promote_facts(self):
        return bool(self.config['historian'].get('promote_facts', True))

    def _model_lookup_keys(self):
        keys = []
        model = self.model or ''
        provider = self.provider or ''
        if provider and model:
            keys.append(f'{provider}/{model}')
        if model:
            keys.append(model)
            if '/' in model:
                p_part, m_part = model.split('/', 1)
                keys.append(m_part)
                keys.append(f'{p_part}/*')
        if provider:
            keys.append(f'{provider}/*')
        keys.append('default')
        return [key for i, key in enumerate(keys) if key and key not in keys[:i]]

    def _lookup_model_map(self, table, fallback):
        if not isinstance(table, dict):
            return table if table is not None else fallback
        exact_keys = self._model_lookup_keys()
        candidates = [k for k in exact_keys if k != 'default' and not k.endswith('/*')]
        for key in candidates:
            if key in table:
                return table[key]
        patterns = [k for k in table if isinstance(k, str) and k.endswith('*') and not k.endswith('/*')]
        for pattern in sorted(patterns, key=lambda k: ('/' in k, len(k)), reverse=True):
            if any(c.startswith(pattern[:-1]) for c in candidates):
                return table[pattern]
        return next((table[k] for k in exact_keys if k in table), fallback)

    def _threshold_lookup_keys(self):
        return self._model_lookup_keys()

    def _lookup_threshold(self, table, fallback):
        return self._lookup_model_map(table, fallback)

    def _apply_cache_ttl(self):
        raw_ttl = self.config.get('cache_ttl', 300)
        bare = (self.model or '').rsplit('/', 1)[-1].lower()
        family = 1800 if bare.startswith(('gpt-5.6', 'gpt-6')) else 300
        if isinstance(raw_ttl, dict):
            self.cache_ttl = self._lookup_model_map(raw_ttl, family)
        elif self.config.get('cache_ttl_explicit', False):
            self.cache_ttl = raw_ttl
        else:
            self.cache_ttl = family

    def _effective_window(self, budget_tokens=0):
        base = max(1, int(budget_tokens or self.context_length or 128000))
        reserve = max(0, int(getattr(self, '_output_reserve', 0) or 0))
        if reserve and reserve < base:
            return max(1024, base - reserve)
        return base

    def _apply_thresholds(self):
        context = max(1, int(self.context_length or 128000))
        configured_tokens = self.config['execute_threshold_tokens']
        matched_tokens = self._lookup_threshold(configured_tokens, None) if configured_tokens else None
        if matched_tokens is not None:
            effective_tokens = min(float(matched_tokens), context * 0.90)
            self.threshold_percent = effective_tokens / context
            self.threshold_tokens = int(effective_tokens)
        else:
            percentage = self._lookup_threshold(self.config['execute_threshold_percentage'], 65)
            percentage = min(float(percentage), 90.0)
            self.threshold_percent = percentage / 100.0
            self.threshold_tokens = int(context * self.threshold_percent)
        threshold = min(self.threshold_percent, 0.90)
        self.thresholds = dict(
            soft=round(max(0.0, threshold - 0.02), 4),
            force_materialization=round(max(0.85, threshold + 0.02), 4),
            emergency=0.95,
        )
        self.thresholds.update(self.config['pressure_thresholds'])
        if not self.config['max_tail_explicit']:
            self._max_tail_messages = min(80, max(40, self._effective_window() // 4000)) if context >= 256000 else 40
        self.execute_threshold_percentage = round(threshold * 100.0, 4)
        self.execute_threshold_tokens = int(self.threshold_tokens if matched_tokens is not None
                                            else max(0.0, threshold * context))
