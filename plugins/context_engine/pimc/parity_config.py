"""Parse parity options after the host/profile service configuration has resolved."""
from collections.abc import Mapping


def extend(result, layers, error, boolean):
    thresholds = {}
    result.update(max_tail_explicit=False, auto_reclaim=True, search_hint={'enabled': True})
    for layer in layers:
        for key in ('thresholds', 'pressure_thresholds'):
            values = layer.get(key) or {}
            for k in ('soft', 'force_materialization', 'emergency'):
                if k not in values:
                    continue
                v = values[k]
                if type(v) not in (int, float) or not 0 < v <= 1:
                    raise error(f'{key}.{k} must be a fraction in (0,1]')
                thresholds[k] = v
        sections = {name: val if isinstance(val, Mapping) else {} for name, val in layer.items()}
        comp = dict(sections.get('compression', {})) | sections.get('compaction', {})
        if 'max_tail_messages' in comp or 'max_tail_messages' in layer:
            result['max_tail_explicit'] = True
        if 'history_budget_tokens' in comp:
            budget = comp['history_budget_tokens']
            if type(budget) is not int or budget < 1:
                raise error('compaction.history_budget_tokens must be positive')
            result['compaction']['history_budget_tokens'] = budget
        if 'auto_reclaim' in comp:
            result['auto_reclaim'] = boolean(comp['auto_reclaim'], 'compaction.auto_reclaim')
        if 'enabled' in sections.get('search_hint', {}):
            result['search_hint']['enabled'] = boolean(layer['search_hint']['enabled'], 'search_hint.enabled')
        hist = sections.get('historian', {})
        if 'fallback_models' in hist:
            models = hist['fallback_models']
            if not isinstance(models, list) or not all(isinstance(m, str) and m.strip() for m in models):
                raise error('historian.fallback_models must be a list of model names')
            result['historian']['fallback_models'] = list(models)
        dream = sections.get('dreamer', {})
        schedules = dream.get('schedules') or {}
        tasks = dream.get('tasks') or {}
        if not isinstance(schedules, Mapping) or not isinstance(tasks, Mapping):
            raise error('dreamer.schedules and dreamer.tasks must be mappings')
        schedules = dict(schedules)
        for task, entry in tasks.items():
            if isinstance(entry, Mapping) and 'schedule' in entry:
                schedules[task] = entry['schedule']
        if schedules:
            result['dreamer'].setdefault('schedules', {}).update(schedules)
        if 'task_timeout_s' in dream:
            result['dreamer']['task_timeout_s'] = dream['task_timeout_s']
    result['pressure_thresholds'] = thresholds
