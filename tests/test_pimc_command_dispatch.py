"""Run the actual CLI/Gateway command sinks against two clones of one plugin."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

import pimc


@pytest.fixture
def dispatch(tmp_path, monkeypatch):
    import cli
    from gateway.run_inbound import GatewayInboundMixin
    from hermes_cli import plugins

    commands = {}
    ctx = NS(register_context_engine=lambda e: setattr(ctx, 'template', e),
             register_command=lambda name, fn, *a, **kw: commands.update({name: fn}))
    pimc.register(ctx)
    monkeypatch.setattr(plugins, 'get_plugin_command_handler', commands.get)
    agents = {}
    for sid in ('first', 'other'):
        engine = deepcopy(ctx.template)
        engine.on_session_start(sid, hermes_home=tmp_path)
        agents[sid] = NS(session_id=sid, context_compressor=engine)
    output = Mock()
    monkeypatch.setattr(cli, '_cprint', output)

    def send(channel, sid, command, args='', cached=None):
        agent = agents[cached or sid]
        if channel == 'cli':
            cli.HermesCLI._run_plugin_slash_command(NS(agent=agent, session_id=sid), '/' + command, args)
            return output.call_args.args[0]
        runner = NS(_draining=False, _hm_quick_commands=lambda: {}, _session_key_for_source=lambda s: s,
                    _cached_agent_for=lambda key: agents[cached or key],
                    async_session_store=NS(lookup_by_session_key=AsyncMock(return_value=NS(session_id=sid))))
        handled, text, _ = asyncio.run(GatewayInboundMixin._hm_dispatch_quick_and_plugin_commands(
            runner, NS(get_command_args=lambda: args), sid, command.replace('-', '_')))
        assert handled
        return text

    try:
        yield send, agents, ctx.template
    finally:
        ctx.template.close()


@pytest.mark.parametrize('channel', ['cli', 'gateway'])
def test_flush_hits_running_session_only(dispatch, channel):
    send, agents, template = dispatch
    first, other = [a.context_compressor for a in agents.values()]
    messages = [{'role': 'user', 'content': str(i)} for i in range(50)]
    first.select_context(messages)
    assert not first.should_compress()
    assert 'queued' in send(channel, 'first', 'ctx-flush')
    assert first.should_compress() and not other.should_compress() and not template.flush_requested
    assert len(first.compress(messages)) == 40 and not first.flush_requested
    assert not other.compression_count
    assert 'unavailable' in send(channel, 'first', 'ctx-flush', cached='other')
    assert not other.flush_requested
