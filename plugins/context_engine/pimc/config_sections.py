"""Provider, profile and environment overlays."""
import json
import os
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit
from .config_types import (
    _SECTIONS, _SERVICE, _COMPACTION, _PI_SECTIONS, _PI_FIELDS, _EXTRA_FIELDS,
    _ENV_NAME, ConfigError,
)
from .config_primitives import (
    _mapping, _text,
)
from .config_validation import (
    _bool,
)


def _env_name(value, *, catalog=False, dotenv=None):
    value = _text(value) or ''
    if catalog:
        if value.startswith('${') and value.endswith('}'):
            value = value[2:-1]
        elif value.startswith('$'):
            value = value[1:]
        elif value.startswith('env:'):
            value = value[4:]
        elif value not in _profile_env() and value not in (dotenv or {}):
            # Pi apiKey can be a literal or command too; never keep either.
            return None
    return value if _ENV_NAME.fullmatch(value) else None


def _url(value):
    value = _text(value)
    if not value or any(c.isspace() or c in '\\?#' for c in value):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme in ('http', 'https') and parts.hostname and '@' not in parts.netloc:
            return value.rstrip('/')
    except ValueError:
        pass
    return None


def _choice(section, providers):
    model, provider = _text(section.get('model')), _text(section.get('provider'))
    prefix, sep, suffix = (model or '').partition('/')
    if prefix and sep and suffix:
        if prefix in providers or prefix == provider or (not provider and _url(section.get('base_url'))):
            return prefix, suffix
    return provider, model


def _catalog_defaults(entry, *, dotenv=None):
    values = {}
    for keys, name, convert in (
        (('base_url', 'baseUrl'), 'base_url', _url),
        (('api_key_env', 'apiKeyEnv', 'apiKey'), 'api_key_env', _env_name),
    ):
        for key in keys:
            if key in entry:
                if key == 'apiKey':
                    values[name] = convert(entry[key], catalog=True, dotenv=dotenv)
                else:
                    values[name] = convert(entry[key])
                break
    return values


def _connection(providers, provider, model, *, dotenv=None):
    entry = _mapping(providers.get(provider))
    values = _catalog_defaults(entry, dotenv=dotenv)
    models = entry.get('models')
    if isinstance(models, list):
        match = next((item for item in map(_mapping, models) if item.get('id') == model), {})
    else:
        match = _mapping(_mapping(models).get(model))
    extra = _catalog_defaults(match, dotenv=dotenv)
    if 'base_url' in extra and extra['base_url'] != values.get('base_url'):
        values.pop('api_key_env', None)
    return values | extra


def _section_patch(layer, name):
    if isinstance(layer.get(name), bool):
        return {'enabled': layer[name]}
    section = _mapping(layer.get(name))
    if name in _PI_SECTIONS:
        pi = _mapping(section.get('pi'))
        patch = {k: pi[k] for k in (*_PI_FIELDS, 'enabled') if k in pi}
        if 'disable' in pi and 'enabled' not in pi:
            patch['enabled'] = not _bool(pi['disable'], f'{name}.pi.disable')
        if isinstance(patch.get('model'), Mapping):
            nested = patch['model']
            if 'provider' in nested:
                patch.setdefault('provider', nested['provider'])
            patch['model'] = nested.get('model')
        extra = ('promote_facts',) if name == 'historian' else ()
        direct = {k: section[k] for k in (*_SERVICE, 'provider', *extra) if k in section}
        if 'disable' in section and 'enabled' not in section:
            direct['enabled'] = not _bool(section['disable'], f'{name}.disable')
        return patch | direct
    patch = {k: section[k] for k in (*_SERVICE, *_EXTRA_FIELDS[name]) if k in section}
    if 'disable' in section and 'enabled' not in section:
        patch['enabled'] = not _bool(section['disable'], f'{name}.disable')
    if name == 'embedding' and 'endpoint' in patch:
        endpoint = patch.pop('endpoint')
        if 'base_url' not in patch:
            patch['base_url'] = endpoint
    return patch


def _merge_section(current, patch, providers=None):
    merged = current | patch
    if providers is not None:
        if 'model' in patch and 'provider' not in patch:
            prefix, sep, _ = (_text(patch['model']) or '').partition('/')
            if sep and prefix in providers:
                merged.pop('provider', None)
        old_provider, _ = _choice(current, providers)
        new_provider, _ = _choice(merged, providers)
        if old_provider != new_provider and ('model' in patch or 'provider' in patch):
            for key in ('base_url', 'api_key_env'):
                if key not in patch:
                    merged.pop(key, None)
    if 'base_url' in patch and _url(patch['base_url']) != _url(current.get('base_url')):
        if 'api_key_env' not in patch:
            merged.pop('api_key_env', None)
    return merged


def _profile_env(home=None):
    """Never overlay a routed profile with the gateway launcher's environment."""
    try:
        from agent import secret_scope
    except ImportError:  # standalone PiMC without a multiplex-capable host
        return os.environ
    if not secret_scope.serves_routed_profile():
        return os.environ
    bound = secret_scope.current_secret_scope_home()
    if bound and home and Path(bound).resolve() != Path(home).resolve():
        return {}
    return secret_scope.current_secret_scope() or {}


def _env_layer(dotenv=None, *, prefer_dotenv=False, home=None):
    dotenv = dotenv or {}
    env = dict(_profile_env(home))
    env_map = (env | dotenv) if prefer_dotenv else (dotenv | env)

    def fields(prefix, names):
        return {k: env_map[env] for k in names if (env := prefix + k.upper()) in env_map}

    layer = fields('PIMC_', ('cache_ttl',))
    if 'PIMC_EXECUTE_THRESHOLD_PERCENTAGE' in env_map:
        layer['execute_threshold_percentage'] = env_map['PIMC_EXECUTE_THRESHOLD_PERCENTAGE']
    if 'PIMC_EXECUTE_THRESHOLD_TOKENS' in env_map:
        raw = env_map['PIMC_EXECUTE_THRESHOLD_TOKENS']
        try:
            layer['execute_threshold_tokens'] = json.loads(raw)
        except ValueError:
            raise ConfigError('Invalid PIMC execute_threshold_tokens') from None
    if 'PIMC_PROMPT_SURFACE' in env_map:
        raw = env_map['PIMC_PROMPT_SURFACE'].strip()
        if raw.startswith('{'):
            try:
                layer['prompt_surface'] = json.loads(raw)
            except ValueError:
                raise ConfigError('Invalid PIMC prompt_surface') from None
        else:
            layer['prompt_surface'] = raw
    layer['compaction'] = fields('PIMC_COMPACTION_', (*_COMPACTION, 'keep_reasoning_tokens'))
    if 'PIMC_OUTPUT_RESERVE' in env_map:
        layer['output_reserve'] = env_map['PIMC_OUTPUT_RESERVE']
    for name in _SECTIONS:
        prefix = f'PIMC_{name.upper()}_'
        if name in _PI_SECTIONS:
            extra = ('promote_facts',) if name == 'historian' else ()
            layer[name] = fields(prefix, ('enabled', *extra)) | {
                'pi': fields(prefix, _PI_FIELDS) | fields(prefix + 'PI_', _PI_FIELDS),
            }
        else:
            layer[name] = fields(prefix, (*_SERVICE, *_EXTRA_FIELDS[name]))
    return layer
