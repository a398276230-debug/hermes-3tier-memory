"""PiMC configuration and public service API."""
import os
import sys
from pathlib import Path
from .config_types import (
    _SECTIONS, _SERVICE, _DEFAULT_CACHE_TTL, _DEFAULT_FREE_QUOTA_TOKENS,
    _DEFAULT_EXECUTE_THRESHOLD, _COMPACTION, _PI_SECTIONS, ConfigError,
    APIError as APIError, _ServiceConfig,
)
from .config_primitives import (
    _mapping, _read, _read_dotenv, _resolve_default_hermes_home,
    _text,
)
from .config_sections import (
    _env_name, _url, _choice, _connection, _section_patch, _merge_section,
    _profile_env, _env_layer,
)
from .config_validation import (
    _bool, _number, _parse_cache_ttl, _merge_cache_ttl, _normalize_embedding_provider,
    _threshold_percentage, _threshold_tokens, _merge_threshold,
    _merge_prompt_surface, _extract_prompt_options,
)

try:
    import httpx
except ImportError:  # Offline users do not need the HTTP client.
    httpx = None


def load_config(overrides=None, *, home=None, hermes_home=None) -> dict:
    """Load a fresh, credential-free configuration, with no network requests.

    Layers (later wins): defaults, ~/.config/cortexkit/magic-context.jsonc,
    $HERMES_HOME/config.yaml's top-level pimc section, PIMC_* environment,
    then overrides. Historian and dreamer read a nested pi block and return
    flattened settings. Only Pi's models.json is used for provider defaults
    (PI_CODING_AGENT_DIR, or ~/.pi/agent).
    """
    explicit_home = home is not None
    user = Path.home() if home is None else Path(home)
    if hermes_home is not None:
        hermes = Path(hermes_home)
        prefer_dotenv = True
    else:
        hermes, prefer_dotenv = _resolve_default_hermes_home(user, explicit_home=explicit_home)
    dotenv = _read_dotenv(hermes / '.env')
    layers = (
        _read(user / '.config' / 'cortexkit' / 'magic-context.jsonc'),
        _mapping(_read(hermes / 'config.yaml').get('pimc')),
        _env_layer(dotenv, prefer_dotenv=prefer_dotenv, home=hermes),
        _mapping(overrides),
    )
    patches = [{name: _section_patch(layer, name) for name in _SECTIONS} for layer in layers]
    providers = {}
    if any('/' in (_text(patch[name].get('model')) or '') or _text(patch[name].get('provider'))
           for patch in patches for name in _PI_SECTIONS):
        pi = Path(os.environ.get('PI_CODING_AGENT_DIR') or user / '.pi' / 'agent')
        providers = _mapping(_read(pi / 'models.json').get('providers'))

    ttl = _DEFAULT_CACHE_TTL
    cache_ttl_explicit = False
    compaction = _COMPACTION.copy()
    keep_reasoning_tokens = 10000
    output_reserve = 0
    dreamer_auto_min_chapters = 3
    dreamer_auto_cooldown_s = 1800.0
    execute_percentage = _DEFAULT_EXECUTE_THRESHOLD
    execute_tokens = {}
    prompt_surface = 'full'
    services = {name: {} for name in _SECTIONS}
    for layer, patch in zip(layers, patches):
        if 'cache_ttl' in layer and layer['cache_ttl'] is not None:
            ttl = _merge_cache_ttl(ttl if cache_ttl_explicit else None, layer['cache_ttl'])
            cache_ttl_explicit = True
        if 'execute_threshold_percentage' in layer:
            execute_percentage = _merge_threshold(execute_percentage, layer['execute_threshold_percentage'])
        if 'execute_threshold_tokens' in layer:
            execute_tokens = _merge_threshold(execute_tokens, layer['execute_threshold_tokens'])
        if 'prompt_surface' in layer:
            prompt_surface = _merge_prompt_surface(prompt_surface, layer['prompt_surface'])
        comp = _mapping(layer.get('compression')) | _mapping(layer.get('compaction'))
        compaction.update({k: layer[k] for k in compaction if k in layer})
        compaction.update({k: comp[k] for k in compaction if k in comp})
        if 'keep_reasoning_tokens' in layer and layer['keep_reasoning_tokens'] is not None:
            keep_reasoning_tokens = layer['keep_reasoning_tokens']
        if 'keep_reasoning_tokens' in comp and comp['keep_reasoning_tokens'] is not None:
            keep_reasoning_tokens = comp['keep_reasoning_tokens']
        if 'output_reserve' in layer and layer['output_reserve'] is not None:
            output_reserve = layer['output_reserve']
        raw_dreamer = _mapping(layer.get('dreamer'))
        if 'auto_min_chapters' in raw_dreamer and raw_dreamer['auto_min_chapters'] is not None:
            dreamer_auto_min_chapters = raw_dreamer['auto_min_chapters']
        if 'auto_cooldown_s' in raw_dreamer and raw_dreamer['auto_cooldown_s'] is not None:
            dreamer_auto_cooldown_s = raw_dreamer['auto_cooldown_s']
        for name in _SECTIONS:
            catalog = providers if name in _PI_SECTIONS else None
            services[name] = _merge_section(services[name], patch[name], catalog)

    execute_percentage = _threshold_percentage(execute_percentage)
    execute_tokens = _threshold_tokens(execute_tokens) if execute_tokens else {}
    compaction = {
        k: _number(v, f'compaction.{k}', integer=True, positive=(k != 'protect_last_n'))
        for k, v in compaction.items()
    }
    if compaction['max_tail_messages'] < max(1, compaction['protect_last_n']):
        raise ConfigError('PIMC compaction.max_tail_messages must be at least protect_last_n')
    parsed_ttl = _parse_cache_ttl(ttl, 'cache_ttl')
    prompt_options = _extract_prompt_options(layers, user)
    result = dict(
        cache_ttl=parsed_ttl,
        cache_ttl_explicit=cache_ttl_explicit,
        execute_threshold_percentage=execute_percentage,
        execute_threshold_tokens=execute_tokens,
        prompt_surface=prompt_surface,
        prompt_options=prompt_options,
        keep_reasoning_tokens=_number(keep_reasoning_tokens, 'keep_reasoning_tokens', integer=True),
        output_reserve=_number(output_reserve, 'output_reserve', integer=True),
        dreamer_auto=dict(
            min_chapters=_number(dreamer_auto_min_chapters, 'dreamer.auto_min_chapters', integer=True, positive=True),
            cooldown_s=_number(dreamer_auto_cooldown_s, 'dreamer.auto_cooldown_s'),
        ),
        compaction=compaction,
    )
    bound_home = str(hermes) if prefer_dotenv else None
    for name, section in services.items():
        if name in _PI_SECTIONS:
            provider, model = _choice(section, providers)
            defaults = _SERVICE | _connection(providers, provider, model, dotenv=dotenv)
        else:
            default_model = 'Xenova/all-MiniLM-L6-v2' if name == 'embedding' else None
            model = _text(section.get('model', default_model))
            defaults = _SERVICE
        base_url = _url(section.get('base_url', defaults['base_url']))
        key_env = _env_name(section.get('api_key_env', defaults['api_key_env']))
        if 'api_key_env' not in section and base_url != defaults['base_url']:
            key_env = None  # Never inherit a catalog credential for a different URL.
        svc_enabled = _bool(section.get('enabled', defaults['enabled']), f'{name}.enabled')
        svc = _ServiceConfig(
            model=model,
            enabled=svc_enabled,
            base_url=base_url,
            api_key_env=key_env,
            timeout_s=_number(section.get('timeout_s', defaults['timeout_s']), f'{name}.timeout_s', positive=True),
            hermes_home=bound_home,
        )
        if name == 'historian':
            svc['promote_facts'] = _bool(section.get('promote_facts', True), 'historian.promote_facts')
        if name == 'embedding':
            mode, forced_enabled = _normalize_embedding_provider(section.get('provider', 'local'))
            if forced_enabled is False:
                svc['enabled'] = False
            dimensions = section.get('dimensions')
            raw_usage_db = section.get('usage_db', '')
            if raw_usage_db is None:
                usage_db = ''
            elif isinstance(raw_usage_db, Path):
                usage_db = str(raw_usage_db).strip()
            elif isinstance(raw_usage_db, str):
                usage_db = raw_usage_db.strip()
            else:
                raise ConfigError('Invalid PIMC embedding.usage_db')
            svc.update(
                provider=mode,
                model_dir=_text(str(section.get('model_dir') or '')),
                cache_dir=_text(str(section.get('cache_dir') or '')),
                dimensions=None if dimensions is None else _number(
                    dimensions, 'embedding.dimensions', integer=True, positive=True),
                usage_enabled=_bool(section.get('usage_enabled', True), 'embedding.usage_enabled'),
                usage_db=usage_db,
                free_quota_tokens=_number(
                    section.get('free_quota_tokens', _DEFAULT_FREE_QUOTA_TOKENS),
                    'embedding.free_quota_tokens', integer=True, positive=True,
                ),
                price_per_million_usd=_number(
                    section.get('price_per_million_usd', 0.0), 'embedding.price_per_million_usd',
                ),
                monthly_budget_usd=_number(
                    section.get('monthly_budget_usd', 0.0), 'embedding.monthly_budget_usd',
                ),
                hard_stop=_bool(section.get('hard_stop', True), 'embedding.hard_stop'),
            )
        if name == 'memory':
            svc.update(
                budget_tokens=_number(section.get('budget_tokens', 8000), 'memory.budget_tokens', integer=True),
                scope_key=_text(section.get('scope_key')),
            )
        result[name] = svc
    from .parity_config import extend
    extend(result, layers, ConfigError, _bool)
    return result


def _lookup_runtime_secret(env_name: str | None, cfg) -> str | None:
    """Resolve an API key env var, preferring the bound profile's .env over os.environ."""
    if not env_name:
        return None
    profile_home = getattr(cfg, 'hermes_home', None)
    if not profile_home:
        hc = sys.modules.get('hermes_constants')
        override_fn = getattr(hc, 'get_hermes_home_override', None) if hc is not None else None
        profile_home = override_fn() if callable(override_fn) else None
    if profile_home:
        dotenv = _read_dotenv(Path(profile_home) / '.env')
        if env_name in dotenv:
            return dotenv[env_name] or None
    env = _profile_env(profile_home)
    if env is not os.environ:
        return env.get(env_name)
    try:
        from agent.secret_scope import get_secret
    except ImportError:
        return env.get(env_name)
    return get_secret(env_name)


# Import the public request API after loading config; the client only resolves
# profile credentials at request time, never during plugin discovery.
from .resilient_http import post_json as post_json, request_json_object as chat_json
