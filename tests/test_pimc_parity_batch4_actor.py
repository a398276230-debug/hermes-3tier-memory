"""Batch 4: use the host's real ContextVars to resolve the four actor lanes."""
import contextvars
import json

import pytest

from gateway import session_context as host
from gateway.api_actor import direct_api_actor_scope
from hermes_3tier.entity_registry import EntityRegistry
from hermes_3tier.turn_actor import resolve_ambient_turn_actor


@pytest.fixture
def registry(tmp_path):
    (tmp_path / 'objects.json').write_text(json.dumps({
        'owner_person_id': 'person:owner',
        'trusted_owner_scopes': ['cli:local', 'qq:private:42', 'tg:private:42'],
        'system_invariants': ['public rule', '[private] BATCH4CANARY'],
        'entities': {'person:owner': {'accounts': ['cli:local', 'qq:42', 'tg:42', 'cron:system']}},
    }), encoding='utf-8')
    return EntityRegistry(tmp_path)


@pytest.mark.parametrize('key,sender,kind,account,private', [
    ('qq:private:42', None, 'private', 'qq:42', True),
    ('qq_private_42', None, 'private', 'qq:42', True),
    ('qq:group:42', None, 'group', 'qq:unknown', False),
    ('qq:group:42', '42', 'group', 'qq:42', False),
    ('qq:private:42', '43', 'private', 'api:anonymous', False),
])
def test_verified_bridge_key_is_scoped_to_this_turn(registry, key, sender, kind, account, private):
    def run():
        host.set_session_vars(platform='api_server', session_id='s')
        headers = {'x-hermes-session-key': key}
        if sender is not None:
            headers['x-hermes-sender-id'] = sender
        with direct_api_actor_scope(headers):
            actor = resolve_ambient_turn_actor('s', platform='api_server', conversation_id=key)
            assert actor.sender_account == account
            assert actor.chat_type == kind
            if actor.trusted_transport:
                assert actor.scope_key == f'qq:{kind}:42'
            assert registry.allow_owner_secrets(actor) is private
            assert ('BATCH4CANARY' in registry.render_invariants(actor)) is private
            if not private:
                with pytest.raises(PermissionError):
                    registry.assert_safe(actor, 'BATCH4CANARY')
        without_proof = resolve_ambient_turn_actor('s', platform='api_server', conversation_id=key)
        assert without_proof.sender_account == 'api:anonymous' and not without_proof.trusted_transport

    contextvars.Context().run(run)


def test_resolved_api_actor_partitions_pimc_context_and_tags(registry, tmp_path):
    from pimc import PiMagicContextEngine

    def run():
        projects = set()
        for kind, sender, private in [('private', '42', True), ('group', '42', False)]:
            sid = f'api-{kind}'
            host.set_session_vars(platform='api_server', session_id=sid)
            with direct_api_actor_scope({'x-hermes-session-key': f'qq:{kind}:42', 'x-hermes-sender-id': sender}):
                actor = resolve_ambient_turn_actor(sid, platform='api_server')
                engine = PiMagicContextEngine(tmp_path / 'pimc_context.db', session_id=sid, registry=registry)
                try:
                    wire = engine.select_context([{'role': 'user', 'content': 'hello'}], turn_actor=actor)
                    assert '<entity-directory>' in str(wire)
                    assert ('BATCH4CANARY' in str(wire)) is private
                    assert engine.scope == actor.scope_key
                    projects.add(engine.project)
                    tagged = engine.store.db.execute(
                        'SELECT sender_account FROM tags WHERE scope_key=?', (engine.scope,),
                    ).fetchone()
                    assert tagged[0] == 'qq:42'
                finally:
                    engine.close(force=True)
        assert len(projects) == 2
    contextvars.Context().run(run)


def test_scope_claim_or_stale_environment_cannot_make_an_owner(registry, monkeypatch):
    monkeypatch.setenv('HERMES_SESSION_PLATFORM', 'telegram')
    monkeypatch.setenv('HERMES_SESSION_ACTOR_ID', '42')
    def run():
        host.set_session_vars(platform='api_server', session_id='s')
        with direct_api_actor_scope({'x-hermes-scope-key': 'qq:private:42'}):
            actor = resolve_ambient_turn_actor('s', conversation_id='qq:private:42')
            assert actor.sender_account == 'api:anonymous'
            assert not registry.allow_owner_secrets(actor)
            other = resolve_ambient_turn_actor('other', conversation_id='qq:private:42')
            assert other.scope_key != actor.scope_key and not other.trusted_transport
    contextvars.Context().run(run)


@pytest.mark.parametrize('kind,chat,actor_id,account,private', [
    ('dm', '42', None, 'tg:42', True),
    ('dm', '42', '', 'api:anonymous', False),
    ('group', '-42', '17', 'tg:17', False),
    ('group', '-42', '42', 'tg:42', False),
    ('group', '-42', '', 'tg:unknown', False),
])
def test_native_actor_separate_from_shared_route_user(registry, kind, chat, actor_id, account, private):
    def run():
        host.set_session_vars(platform='telegram', chat_type=kind, chat_id=chat, user_id='42', actor_id=actor_id)
        actor = resolve_ambient_turn_actor('s', platform='telegram', conversation_id='qq:private:42')
        assert actor.sender_account == account
        assert registry.allow_owner_secrets(actor) is private
        if actor.trusted_transport:
            assert actor.scope_key == f'tg:{"private" if kind == "dm" else "group"}:{chat}'
    contextvars.Context().run(run)


def test_cli_requires_a_local_unengaged_context(registry, monkeypatch):
    monkeypatch.setattr(host, '_session_context_engaged', False)
    cli = resolve_ambient_turn_actor('local', platform='cli')
    assert cli.scope_key == 'cli:local' and registry.allow_owner_secrets(cli)
    assert not registry.allow_owner_secrets(resolve_ambient_turn_actor('local', conversation_id='qq:private:42'))
    host.engage_session_context()
    assert not registry.allow_owner_secrets(resolve_ambient_turn_actor('local', platform='cli'))


@pytest.mark.parametrize('chat', ['42', '-42'])
def test_cron_auto_deliver_target_is_not_sender_or_audience_proof(registry, chat):
    from cron.scheduler import _CronRunScope

    def run():
        scope = _CronRunScope({'id': 'job'}, 'job', 'fire')
        scope.enter()
        try:
            host._VAR_MAP['HERMES_CRON_AUTO_DELIVER_PLATFORM'].set('telegram')
            host._VAR_MAP['HERMES_CRON_AUTO_DELIVER_CHAT_ID'].set(chat)
            actor = resolve_ambient_turn_actor('job', platform='cron', conversation_id='tg:private:42')
            assert actor.platform == 'cron' and actor.sender_account == 'cron:system'
            assert actor.scope_key.startswith('cron:run:')
            assert not registry.allow_owner_secrets(actor)
        finally:
            scope.exit()
    contextvars.Context().run(run)
