"""Resolve host provenance and maintain the per-session authorization partition."""
import json
from weakref import ref

from .store import dump


class ActorBinding:
    @property
    def _authority(self):
        # Retaining a stale port would outlive its session owner.
        port = getattr(self, '_authority_ref', None)
        return port() if port else None

    def _prepare_turn(self, actor=None, *, clear=False):
        """Bind the same authorized project before preflight, commands, and model selection."""
        actor = self._bind_actor(actor)
        self._open()
        bound = 0
        with self.store.lock, self.store.db:
            meta = self.store.meta(self.scope)
            persisted = meta['authorized_project'] if meta else None
            authority = self._authority or self.registry
            private = bool(actor and authority and authority.allow_owner_secrets(actor))
            candidate = dump([actor.scope_key, private, actor.trusted_transport]) if actor else None

            if actor and authority is None and persisted and actor.trusted_transport:
                try:
                    saved = json.loads(persisted)
                except (ValueError, TypeError):
                    saved = None
                same_session = bool(meta and meta['session_id'] == self.session_id)
                same_route = (isinstance(saved, list) and len(saved) == 3
                              and saved[0] == actor.scope_key
                              and saved[2] is True)
                # A cold command may reuse only the saved private bit from the
                # exact same persisted session and verified route. Otherwise a
                # missing registry can never invent or carry private authority.
                private = same_session and same_route and saved[1] is True
                candidate = dump([actor.scope_key, private, actor.trusted_transport])
            if (actor and self.platform == 'cli' and self._project
                    and getattr(actor, 'platform', None) == 'cli' and actor.trusted_transport):
                candidate = self._project
            if actor or clear:
                self._private = private
                self._actor_scope = candidate

            # A downgraded cold command must neither read nor overwrite the
            # authenticated maintenance partition when the registry is absent.
            preserve = bool(persisted and actor
                            and not actor.trusted_transport and candidate != persisted)
            if not actor and self.platform in ('telegram', 'tg', 'discord', 'slack', 'qq'):
                return None  # wait for bound transport metadata, not a bare conversation ID
            if (actor or not persisted) and not preserve:
                from .channels import git_root
                channel = (self._project if actor and candidate == self._project
                           else actor.scope_key if actor else self._project or self.scope)
                workspace = str(git_root()) if getattr(self, 'platform', None) == 'cli' else None
                project = candidate if candidate is not None else self.project
                bound = self.store.db.execute('''UPDATE session_meta SET authorized_project=?,channel_key=?,workspace_cwd=?
                    WHERE scope_key=? AND (authorized_project IS NOT ? OR channel_key IS NOT ? OR workspace_cwd IS NOT ?)''',
                    (project, channel, workspace, self.scope, project, channel, workspace)).rowcount
        if bound:
            self.runtime.scheduler.register(self.project)
        return actor

    def _bind_actor(self, actor):
        self._authority_ref = None
        try:
            from gateway.api_actor import turn_authority_for
            from gateway.turn_identity import resolve_ambient_turn_actor
        except ImportError as exc:
            if self.platform and self.platform != 'cli':
                raise PermissionError('host turn authority unavailable') from exc
        else:
            port = turn_authority_for(self.session_id, home=self._hermes_home)
            self._authority_ref = ref(port) if port else None
            if actor is None and (port or self.platform is not None or self.conversation_id):
                resolve = port.resolve_actor if port else resolve_ambient_turn_actor
                actor = resolve(self.session_id, platform=self.platform or '',
                                conversation_id=self.conversation_id or '')
        if actor:
            if actor.session_id != self.session_id:
                raise PermissionError('session mismatch')
            if self.scope == dump(['session', actor.scope_key, self.session_id]):
                return actor
            if self.store and self.scope != actor.scope_key:
                with self.store.lock, self.store.db:
                    if self.store.meta(self.scope)['last_served_at'] is not None:
                        raise PermissionError('scope mismatch')
                    self.store.db.execute('DELETE FROM session_meta WHERE scope_key=? AND last_served_at IS NULL', (self.scope,))
                    self.scope = actor.scope_key
                    if self.store.meta(self.scope) is not None:
                        self.scope = dump(['session', actor.scope_key, self.session_id])
            else:
                self.scope = actor.scope_key
        return actor
