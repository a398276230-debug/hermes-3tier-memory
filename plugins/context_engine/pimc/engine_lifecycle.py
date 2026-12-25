from pathlib import Path

from .config import load_config
from .runtime import RuntimeBundle
from .store import dump
from . import usage_state


class EngineLifecycleMixin:
    def start_existing_maintenance(self, home):
        """Resume the profile's clock before any conversation opens the engine."""
        root = Path(home).resolve()
        path = root / 'memory' / 'pimc_context.db'
        if not path.is_file():
            return
        config = load_config(self._overrides, hermes_home=root)
        if not config['dreamer']['enabled'] or not config['memory']['enabled']:
            return
        with self._lock:
            if path not in self._resources:
                state = root / 'state.db'
                self._resources[path] = RuntimeBundle(path, state if state.is_file() else None, None, config)

    def _open(self):
        with self._lock:
            fresh = False
            path = Path(self.db_path).resolve() if self.db_path and self.db_path != ':memory:' else ':memory:'
            if self.store is None:
                if path not in self._resources:
                    self._resources[path] = RuntimeBundle(path, self.state_path, self.session_db, self.config)
                else:
                    self._resources[path].update(self.config)
                self.runtime = self._resources[path]
                self.store = self.runtime.store
                self.historian = self.runtime.historian
                self.dreamer = self.runtime.dreamer
                session_key = (path, self.session_id)
                fresh = session_key not in self._sessions
                self._usage = self._sessions.setdefault(session_key, self._usage)
                self._prune_sessions_cache(session_key)
                with self.store.lock:
                    existing = self.store.db.execute('SELECT scope_key FROM session_meta WHERE session_id=?',
                                                     (self.session_id,)).fetchone()
                    if existing:
                        self.scope = existing[0]
                    elif self.store.meta(self.scope) is not None:
                        # Project knowledge can be shared; the transcript and its tag space cannot.
                        self.scope = dump(['session', self.scope, self.session_id])
            self.store.bind_backend(self.session_db)
            self.store.bind(self.scope, self.session_id)
            if fresh:
                usage_state.load(self)

    def on_session_start(self, session_id, *, persistence=None, defer_replay=False, **kwargs):
        path = self.db_path
        home = kwargs.get('hermes_home')
        if home:
            self._configure(home)
            root = Path(home) / 'memory'
            root.mkdir(parents=True, exist_ok=True)
            path = root / 'pimc_context.db'
            if path != self.db_path:
                self.state_path = None
                self.session_db = None
        if persistence is not None:
            self.session_db = persistence
        else:
            self.session_db = kwargs.get('session_db', self.session_db)
        if home and self.session_db is None:
            state = Path(home) / 'state.db'
            self.state_path = state if state.is_file() else None
        if model := kwargs.get('model'):
            ctx_len = kwargs.get('context_length') or self.context_length
            self.update_model(model, ctx_len, provider=kwargs.get('provider', self.provider))
        self.db_path, self.session_id = path, session_id
        self._template = False
        self._actor_scope = None
        self._private = False
        self._project = kwargs.get('scope_key') or kwargs.get('conversation_id')
        self.platform = kwargs.get('platform')
        self.conversation_id = kwargs.get('conversation_id')
        self.scope = self._project or session_id
        if not self._project and kwargs.get('platform') in (None, 'cli'):
            self._project = self.config['memory']['scope_key']
            if not self._project and kwargs.get('platform') == 'cli':
                from .channels import git_root
                self._project = 'cli:' + str(git_root())
        self.store, self._usage = None, type(self._usage)()
        self._open()
        if not defer_replay:
            self.store.replay(session_id)
        if self.platform in ('api_server', 'telegram', 'tg', 'discord', 'slack', 'qq'):
            # Register only the normalized project, never the gateway routing key.
            self._prepare_turn()
            return
        # No transcript yet. Register only a first, non-privileged routing scope;
        # a previous authenticated partition must survive cold slash commands.
        with self.store.lock, self.store.db:
            bound = self.store.db.execute('''UPDATE session_meta SET authorized_project=?,channel_key=?
                WHERE scope_key=? AND authorized_project IS NULL AND last_served_at IS NULL''',
                (self.project, self._project or self.scope, self.scope)).rowcount
        if bound:
            self.runtime.scheduler.register(self.project)

    def close(self, *, force=False):
        with self._lock:
            if self._is_clone and not force:
                # Cloned per-request / per-session engines share _resources with the template;
                # closing one clone must never tear down pools or SQLite handles for other sessions.
                self.store = None
                return
            for bundle in self._resources.values():
                bundle.close()
            self._resources.clear()
            self.store = None

    def on_session_end(self, session_id, messages):
        if self.store and session_id == self.session_id:
            self.store.bind_backend(self.session_db)
            self.store.replay(session_id)
