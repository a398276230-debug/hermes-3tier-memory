"""Production-style PiMC without a memory provider, and profile-isolated provider wiring."""
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

from conftest import HOST
from gateway.api_actor import turn_authority_for
from hermes_3tier import Hermes3TierMemoryProvider


def test_no_l2_installed_in_fresh_interpreter(tmp_path):
    plugin = Path(__file__).resolve().parents[1] / 'plugins' / 'context_engine'
    code = '''
import json, sys
sys.path[:0] = sys.argv[1:4]
from gateway.api_actor import direct_api_actor_scope
from pimc import PiMagicContextEngine
for sid, key in [('old','qq:group:42'), ('new','qq:group:42'), ('other','qq:group:43')]:
    engine = PiMagicContextEngine(sys.argv[4], embedding={'provider': 'off'})
    with direct_api_actor_scope({'x-hermes-session-key': key}):
        engine.on_session_start(sid, platform='api_server', conversation_id=key)
        assert json.loads(engine.project) == [key, False, True]
        if sid == 'old':
            engine.handle_tool_call('ctx_memory', {'action':'write','content':'route42-canary'})
        text = str(engine.select_context([{'role':'user','content':'check'}]))
        assert ('route42-canary' in text) == (sid != 'other')
    engine.close()
assert not any('hermes_3tier' in key for key in sys.modules)
'''
    subprocess.run([sys.executable, '-I', '-c', code, str(HOST), str(HOST / 'packages'),
                    str(plugin), str(tmp_path / 'no-provider.db')], check=True, timeout=30)


def test_provider_session_switch_detaches_and_cannot_cross_profiles(tmp_path):
    a, b = tmp_path / 'alice', tmp_path / 'bob'
    provider = Hermes3TierMemoryProvider(client=Mock())
    provider.initialize('s', hermes_home=a, platform='api_server', agent_context='subagent')
    try:
        assert turn_authority_for('s', home=a) is provider
        assert turn_authority_for('s', home=b) is None
        provider.on_session_switch('t')
        assert turn_authority_for('s', home=a) is None
        assert turn_authority_for('t', home=a) is provider
    finally:
        provider.shutdown()
    assert turn_authority_for('t', home=a) is None
