import logging
import sqlite3

from .commands import DESCRIPTIONS, dispatch
from .engine import PiMagicContextEngine, clean_message, safe_cutoff_db_id, strip_imitated_tags
from .prompt import (
    Channel1NudgeState,
    MAGIC_CONTEXT_MARKER,
    build_magic_context_block,
    build_magic_context_section,
    build_reduce_reminder,
    build_sticky_reduce_reminder,
)


def _resume_maintenance(engine):
    try:
        from agent.safe_worker_policy import safe_worker_enabled
        from hermes_cli.config import load_config_readonly
        from hermes_constants import get_hermes_home
        from plugins.context_engine import configured_engine
    except ImportError:
        return
    try:
        if not safe_worker_enabled() and configured_engine(load_config_readonly()) == engine.name:
            engine.start_existing_maintenance(get_hermes_home())
    except (OSError, ValueError, sqlite3.Error):
        logging.getLogger(__name__).warning('PiMC startup maintenance deferred until the engine opens')


def register(ctx):
    engine = PiMagicContextEngine()
    engine._template = True
    ctx.register_context_engine(engine)
    _resume_maintenance(engine)
    if not hasattr(ctx, 'register_command'):
        return

    def command(name):
        def handle(args='', *, context_engine=engine, publish_history=None):
            return dispatch(context_engine, name, args, publish_history=publish_history)
        handle.context_engine_name = engine.name
        handle.publishes_compacted_history = name == 'ctx-wrapup'
        return handle

    for name, description in DESCRIPTIONS.items():
        ctx.register_command(name, command(name), description)
