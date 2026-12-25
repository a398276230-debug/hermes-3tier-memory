"""Hermes memory provider. Discovery never opens files, threads or connections."""
import json
import logging
import time
import uuid
from pathlib import Path

try:
    from gateway.api_actor import register_turn_authority, unregister_turn_authority
except ImportError:  # standalone tools do not have a gateway
    register_turn_authority = unregister_turn_authority = None

try:
    from agent.memory_provider import MemoryProvider
except ModuleNotFoundError as exc:
    if exc.name not in ('agent', 'agent.memory_provider'):
        raise
    MemoryProvider = object

from . import memory_tools, web_admin
from .entity_registry import EntityRegistry
from .hindsight_hub import HindsightClient, HindsightHub, clean_text
from .spooler import HindsightIngestSpooler
from .turn_actor import CURRENT_TURN_ACTOR, from_gateway_source, parse_scope, resolve_ambient_turn_actor

_LOG = logging.getLogger(__name__)
_BLOCKED = 'hermes_3tier:private-content-blocked'


class Hermes3TierMemoryProvider(MemoryProvider):
    name = 'hermes_3tier'

    def __init__(self, client=None):
        self.client = client or HindsightClient()
        self.registry = self.spool = None
        self.session_id = ''
        self.platform = ''
        self._home = None
        self.writable = False

    def is_available(self):
        return True

    def initialize(self, session_id, **kwargs):
        self.shutdown()
        self.platform = kwargs.get('platform') or ''
        self._home = Path(kwargs['hermes_home'])
        root = self._home / 'memory'
        self.registry = EntityRegistry(root / 'entity_registry')
        self.hub = HindsightHub(self.registry, self.client)
        self.on_session_switch(session_id)
        self.writable = kwargs.get('agent_context', 'primary') in ('primary', 'cron')
        if self.writable:
            self.spool = HindsightIngestSpooler(root / 'hindsight_spool', self.registry, self.client)
            self.spool.start()

    def resolve_actor(self, session_id, *, platform, conversation_id):
        if session_id != self.session_id or not self.registry:
            raise PermissionError('detached turn authority')
        actor = resolve_ambient_turn_actor(session_id, platform=platform or self.platform,
                                           conversation_id=conversation_id)
        if (actor and actor.platform == 'cli' and self.platform != 'cli'
                and CURRENT_TURN_ACTOR.get() is None):
            return None
        return actor

    def allow_owner_secrets(self, actor):
        return bool(self.registry and actor.session_id == self.session_id
                    and self.registry.allow_owner_secrets(actor))

    def render_context_blocks(self, actor):
        if not self.registry or actor.session_id != self.session_id:
            raise PermissionError('detached turn authority')
        return self.registry.render_directory(actor), self.registry.render_invariants(actor)

    def _detach(self):
        if self.session_id and unregister_turn_authority:
            unregister_turn_authority(self.session_id, self, home=self._home)

    def on_session_switch(self, new_session_id, **kwargs):
        self._detach()
        self.session_id = new_session_id
        if self.registry and new_session_id and register_turn_authority:
            register_turn_authority(new_session_id, self, home=self._home)

    def shutdown(self):
        self._detach()
        if self.spool:
            self.spool.close()
            self.spool = None
        self.registry = None
        self.writable = False

    def _actor(self, session_id=''):
        sid = session_id or self.session_id
        actor = CURRENT_TURN_ACTOR.get()
        if actor is None:
            try:
                actor = resolve_ambient_turn_actor(sid, platform=self.platform)
                # A local owner requires an explicitly initialized CLI provider.
                if actor and actor.platform == 'cli' and self.platform != 'cli':
                    return None
            except (ImportError, PermissionError, ValueError):
                actor = None
        if (self.registry and actor and actor.session_id == self.session_id
                and sid == self.session_id):
            return actor
        return None

    def prefetch(self, query, *, session_id=''):
        actor = self._actor(session_id)
        if not actor or not self.hub.write_bank(actor):
            return ''
        hint = self.registry.observe(actor) if self.writable else ''
        context = '\n'.join(filter(None, (hint, self.hub.prefetch(actor, query))))
        try:
            self.registry.assert_safe(actor, context)
        except PermissionError:
            return ''
        return context

    def sync_turn(self, user_content, assistant_content, *, session_id='', messages=None, turn_author=None):
        actor = self._actor(session_id)
        if not self.spool or not actor or not self.hub.write_bank(actor):
            return
        source = next((m for m in reversed(messages or []) if m.get('role') == 'user'), {})
        message_id = source.get('message_id') or source.get('platform_message_id')
        event_id = source.get('event_id') or (turn_author or {}).get('event_id')
        if not event_id:
            if message_id:
                event_id = f'{actor.platform}:msg:{actor.chat_id}:{message_id}'
            else:
                row_id = source.get('_db_id') or source.get('_row_id') or uuid.uuid4().hex
                event_id = f'{actor.session_id}:turn:{row_id}'
        event = dict(event_id=event_id, text=clean_text(user_content), assistant_content=clean_text(assistant_content or ''),
                     timestamp=source.get('timestamp') or time.time(), triggered_bot_reply=True)
        self.registry.assert_safe(actor, event)
        self.spool.enqueue(actor, event)

    def ingest_passive_events(self, events):
        """Trusted in-process / post-authentication hook. Only group events are admissible."""
        accepted = 0
        for event in events:
            if not self.spool or not isinstance(event, dict):
                continue
            scope = event.get('scope_key')
            route = parse_scope(scope)
            if not route or route[1] not in ('group', 'channel'):
                continue
            actor = from_gateway_source(self.session_id, dict(event, chat_type=route[1]))
            if not actor.trusted_transport or actor.scope_key != scope:
                continue
            self.registry.observe(actor)
            try:
                self.registry.assert_safe(actor, event.get('text', ''))
            except PermissionError:
                continue
            accepted += self.spool.enqueue(actor, dict(event, triggered_bot_reply=False))
        return {'accepted': accepted, 'skipped': len(events) - accepted}

    def pre_gateway_dispatch(self, event, **kwargs):
        # This host hook runs before authentication. Only use explicitly
        # authorized events. Adapter-filtered messages use ingest_passive_events.
        if not self.spool or getattr(event, 'memory_authorized', False) is not True:
            return
        actor = from_gateway_source(self.session_id, event.source)
        if actor.chat_type not in ('group', 'channel') or not getattr(event, 'message_id', None):
            return
        stamp = getattr(event, 'timestamp', None) or time.time()
        self.ingest_passive_events([dict(platform=actor.platform, scope_key=actor.scope_key, chat_id=actor.chat_id,
            sender_id=actor.sender_id, sender_name=actor.sender_name, sender_card=actor.sender_card,
            event_id=f'{actor.platform}:msg:{actor.chat_id}:{event.message_id}', text=event.text,
            timestamp=stamp.timestamp() if hasattr(stamp, 'timestamp') else stamp)])

    def get_tool_schemas(self):
        actor = self._actor()
        owner = bool(actor and actor.platform != 'cron' and self.registry.allow_owner_secrets(actor))
        schemas = memory_tools.schemas(owner)
        if self.registry and not self.writable:
            return [s for s in schemas if s['name'] in ('memory_search', 'entity_lookup')]
        return schemas

    def handle_tool_call(self, tool_name, args, **kwargs):
        actor = self._actor(kwargs.get('session_id', ''))
        try:
            if not actor or tool_name not in {s['name'] for s in self.get_tool_schemas()}:
                raise PermissionError
            result = memory_tools.dispatch(self.hub, actor, tool_name, args)
            self.registry.assert_safe(actor, result)
            return json.dumps(result, ensure_ascii=False)
        except PermissionError:
            return json.dumps({'error': 'forbidden'})
        except (ValueError, KeyError, TypeError, AttributeError):
            return json.dumps({'error': 'invalid tool request'})
        except OSError:
            return json.dumps({'error': 'memory unavailable'})

    def handle_entity_api(self, method, payload, *, path=None):
        if not self.registry or not self.writable:
            return {'status': 403, 'error': 'forbidden'}
        actor = self._actor()
        if CURRENT_TURN_ACTOR.get() is None and actor and actor.platform == 'cli':
            actor = None
        if actor is None:
            return {'status': 403, 'error': 'forbidden'}
        payload = dict(payload or {})
        path = path or payload.pop('path', '/api/memory/entities')
        return web_admin.handle_request(self.registry, actor, method, path, payload,
                                        health=lambda: {'hindsight': self.client.health()})

    def _blocked(self, request, session_id):
        if self.registry is None or (session_id and session_id != self.session_id):
            return False
        try:
            actor = self._actor(session_id)
            self.registry.assert_safe(actor, request)
            return False
        except Exception:
            # A corrupt registry or non-serializable payload cannot bypass the guard.
            _LOG.error('hermes_3tier blocked outbound request')
            return True

    def request_guard(self, request, session_id='', **kwargs):
        if self._blocked(request, session_id):
            return {'request': {_BLOCKED: True}, 'reason': _BLOCKED, 'source': self.name}

    def execution_guard(self, request, next_call, session_id='', **kwargs):
        # Hermes resumes the chain on callback exceptions. Return without invoking
        # next_call on a denial, and independently check the final request again.
        if request.get(_BLOCKED) or self._blocked(request, session_id):
            return None
        return next_call(request)


def register(ctx):
    provider = Hermes3TierMemoryProvider()
    ctx.register_memory_provider(provider)
    ctx.register_middleware('llm_request', provider.request_guard)
    ctx.register_middleware('llm_execution', provider.execution_guard)
    ctx.register_hook('pre_gateway_dispatch', provider.pre_gateway_dispatch)
