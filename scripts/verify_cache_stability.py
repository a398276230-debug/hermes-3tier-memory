"""Offline five-slot and privacy checks. No host config or network required."""
import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __name__ == '__main__':
    sys.dont_write_bytecode = True
    host = Path(os.environ.get('PIMC_HOST_ROOT', ROOT.parent / 'hermes-agent-sync')).resolve()
    if host.is_dir():
        sys.path[:0] = [str(host), str(host / 'packages')]
    sys.path[:0] = [str(ROOT / 'plugins' / folder) for folder in ('context_engine', 'memory')]

from hermes_3tier import EntityRegistry, HindsightHub, memory_tools
from hermes_3tier.turn_actor import from_api_headers, from_cli, from_cron, from_gateway_source
from pimc import PiMagicContextEngine


def check(condition, label):
    if not condition:
        raise RuntimeError(label)


def digest(value):
    wire = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(wire).hexdigest()


def verify(root, turns):
    secret = 'sample-privileged-sentence-789'
    seed = {'schema_version': 2, 'owner_person_id': 'person:test',
            'trusted_owner_scopes': ['cli:local', 'tg:private:42', 'qq:private:42'],
            'entities': {'person:test': {'canonical_name':'owner', 'accounts':['tg:42','qq:42','cli:local'],
                         'private_only': {'note':secret}}}}
    (root/'objects.json').write_text(json.dumps(seed), encoding='utf8')
    registry = EntityRegistry(root)
    hub = HindsightHub(registry, None)
    actor = from_gateway_source('sandbox', dict(platform='telegram', chat_type='group', chat_id=-1, user_id=42))
    owner = from_cli('sandbox')
    check(secret in registry.render_directory(owner), 'owner control failed')
    headers = {'X-Hermes-Platform':'qq', 'X-Hermes-Chat-Type':'private', 'X-Hermes-Sender-Id':'42'}
    cases = [actor, from_cron('sandbox', actor.scope_key), from_api_headers('sandbox', headers, False),
             from_gateway_source('sandbox', dict(platform='qq', chat_type='group', chat_id=1, user_id=42))]
    blocked = 0
    for case in cases:
        check(not registry.allow_owner_secrets(case), 'owner access granted outside allowed scope')
        check(secret not in registry.render_directory(case), 'directory exposed private field')
        check(not {hub.private_bank,'hermes_env'}.intersection(hub.read_banks(case)), 'private bank accessible')
        try:
            registry.assert_safe(case, {'messages':[{'role':'user','content':secret}]})
        except PermissionError:
            blocked += 1
    check(blocked == len(cases), 'canary did not fire')
    clock = [1704067190.0]
    engine = PiMagicContextEngine(root/'pimc_context.db', session_id='sandbox', registry=registry, clock=lambda:clock[0])
    messages = [{'role':'system', 'content':'test persona'}]
    schemas = engine.get_tool_schemas() + memory_tools.schemas(False)
    options = {'turn_actor':actor, 'tool_schemas':schemas}
    try:
        initial = engine.select_context(messages, **options)
        prefix = digest([initial[:3], engine.frozen_tools])
        hashes = set()
        for n in range(turns):
            clock[0] += 15
            registry.admin(owner, 'update', 'person:test', {'aliases':[f'revision-{n}']})
            messages.append({'role':'user','content':f'turn {n}'})
            block = f'<hindsight-memories>recall-{n}</hindsight-memories>'
            out = engine.select_context(messages, ephemeral_blocks=[block], **options)
            check(engine.last_pass == 'stable', 'unexpected hot refresh')
            hashes.add(digest([out[:3],engine.frozen_tools]))
            check(secret not in str(out), 'private data reached wire')
            check(block in out[-1]['content'] and '<hindsight-memories>' not in str(out[:-1]), 'ephemeral echo')
            messages.append({'role':'assistant','content':'done'})
        check(hashes == {prefix}, 'prefix drift')
        clock[0] += 300
        cold = engine.select_context(messages, **options)
        check(digest([cold[:3],engine.frozen_tools]) != prefix and f'revision-{turns-1}' in cold[0]['content'],
              'cold pass did not publish changes')
        return {'turns':turns, 'prefix_sha256':prefix, 'unique_prefixes':len(hashes),
                'cold_refresh':True, 'blocked_canaries':blocked, 'privacy_cases':len(cases), 'status':'PASS'}
    finally:
        engine.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--turns', type=int, default=10)
    args = parser.parse_args(argv)
    if args.turns < 10:
        parser.error('at least 10 hot turns are required')
    scratch = ROOT/'scratch'
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='cache-', dir=scratch) as tmp:
        print(json.dumps(verify(Path(tmp), args.turns), sort_keys=True))


if __name__ == '__main__':
    main()
