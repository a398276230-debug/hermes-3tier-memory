"""Public context tool contracts and per-call authorization."""
from . import tools
from .store import dump


def get_tool_schemas(self):
    # Discovery has no bound project. The host clones or configures the engine before injection.
    mem_on = bool(self.memory_enabled and not self._template)
    preset = 'full' if self._template else self.prompt_preset
    tool_descs = (self.config.get('prompt_options') or {}).get('tool_descriptions')
    return tools.build_schemas(memory_enabled=mem_on, preset=preset, tool_descriptions=tool_descs)

def handle_tool_call(self, name, args, **kwargs):
    # Tool calls are authorization boundaries too. Bind the ambient verified
    # actor here instead of assuming select_context() already ran in this process.
    self._prepare_turn()
    self.store.replay(self.session_id)
    try:
        clean_args = tools.unwrap_tool_args(name, args)
    except (TypeError, ValueError) as exc:
        return dump({'error': str(exc)})
    if name == 'ctx_search':
        try:
            query = clean_args.get('query')
            limit = clean_args.get('limit', 5)
            if not isinstance(query, str) or isinstance(limit, bool) or not isinstance(limit, int):
                raise ValueError('expected a query string and integer limit')
            sources = clean_args.get('sources')
            if sources is not None:
                if not isinstance(sources, (list, tuple)) or any(
                    s not in ('chapter', 'chapter_chunk', 'message', 'memory', 'note') for s in sources
                ):
                    raise ValueError('invalid search sources')
            result = self.store.search(
                self.scope,
                query,
                limit,
                project=self.project if self.memory_enabled else None,
                note_scope=self.note_scope if self.memory_enabled else None,
                sources=sources, since=clean_args.get('since'), until=clean_args.get('until'),
                from_tag=clean_args.get('from_tag'),
                to_tag=clean_args.get('to_tag'),
                include_visible=bool(clean_args.get('include_visible', False)),
            )
            if self.memory_enabled:
                from .primer_events import record
                record(self, result, query=query)
            return dump(result)
        except (LookupError, TypeError, ValueError) as exc:
            return dump({'error': str(exc)})
    with self.store.lock:
        try:
            if name == 'ctx_memory':
                if not self.memory_enabled:
                    raise ValueError('project memory disabled')
                result = tools.memory(self.store, self.project, **clean_args)
                if clean_args.get('action') in ('write', 'update'):
                    self.queue_vectors()
                return dump(result)
            if name == 'ctx_note':
                if not self.memory_enabled:
                    raise ValueError('project memory disabled')
                from .notes import workspace_for
                result = tools.note(self.store, self.note_scope, now=self.clock(),
                                    workspace=workspace_for(self), **clean_args)
                return dump(result)
            if name == 'ctx_expand':
                budget = max(30000, int(self._effective_window() * 0.35))
                from .channels import resolve_expansion
                target = resolve_expansion(self.store, self.scope, self.project, clean_args)
                result = tools.expand(self.store, target, live_guard=target == self.scope,
                                      single_budget=budget, **clean_args)
                if self.memory_enabled:
                    from .primer_events import record
                    record(self, result, target=target)
                return dump(result)
            if name == 'ctx_reduce':
                return dump(tools.reduce(self.store, self.scope, **clean_args))
            raise KeyError(name)
        except (KeyError, LookupError, TypeError, ValueError) as exc:
            return dump({'error': str(exc)})
