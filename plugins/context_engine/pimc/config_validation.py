"""Pure limits and prompt configuration validation."""
import math
from collections.abc import Mapping
from pathlib import Path
from .config_types import (
    _NEVER_CACHE_TTL, _MIN_EXECUTE_THRESHOLD, _MAX_EXECUTE_THRESHOLD,
    _MIN_THRESHOLD_TOKENS, _MAX_THRESHOLD_TOKENS, _PROMPT_PRESETS,
    _PROMPT_OPTION_KEYS, _DURATION_RE, ConfigError,
)
from .config_primitives import (
    _text,
)


def _bool(value, field):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, str)):
        text = str(value).strip().lower()
        if text in ('1', 'true', 'yes', 'on'):
            return True
        if text in ('0', 'false', 'no', 'off'):
            return False
    raise ConfigError(f'Invalid PIMC {field}')


def _number(value, field, *, integer=False, positive=False):
    if not isinstance(value, bool):
        try:
            n = float(value)
            if math.isfinite(n) and n >= 0 and (not positive or n > 0):
                if not integer or n.is_integer():
                    return int(n) if integer else n
        except (TypeError, ValueError, OverflowError):
            pass
    raise ConfigError(f'Invalid PIMC {field}')


def _parse_cache_ttl_scalar(value, field='cache_ttl'):
    if isinstance(value, str):
        stripped = value.strip().lower()
        if stripped in ('never', 'infinite', 'inf', 'forever'):
            return _NEVER_CACHE_TTL
        match = _DURATION_RE.match(stripped)
        if match:
            amount = float(match.group(1))
            unit = (match.group(2) or 's').lower()
            factor = {
                'ms': 0.001,
                's': 1.0, 'sec': 1.0, 'secs': 1.0,
                'm': 60.0, 'min': 60.0, 'mins': 60.0,
                'h': 3600.0, 'hr': 3600.0, 'hrs': 3600.0,
                'd': 86400.0, 'day': 86400.0, 'days': 86400.0,
            }[unit]
            seconds = amount * factor
            if math.isfinite(seconds) and seconds >= 0:
                return int(seconds) if seconds.is_integer() else seconds
        raise ConfigError(f'Invalid PIMC {field}')
    n = _number(value, field)
    return int(n) if isinstance(value, int) or (isinstance(n, float) and n.is_integer()) else n


def _parse_cache_ttl(value, field='cache_ttl'):
    if isinstance(value, Mapping):
        if not value:
            raise ConfigError(f'Invalid PIMC {field}')
        normalized = {}
        for key, raw in value.items():
            if not isinstance(key, str) or not key.strip():
                raise ConfigError(f'Invalid PIMC {field}')
            normalized[key.strip()] = _parse_cache_ttl_scalar(raw, f'{field}.{key}')
        return normalized
    return _parse_cache_ttl_scalar(value, field)


def _merge_cache_ttl(current, patch):
    if isinstance(patch, Mapping):
        base = dict(current) if isinstance(current, Mapping) else ({} if current is None else {'default': current})
        base.update(patch)
        return base
    return patch


def _normalize_embedding_provider(raw):
    mode = (_text(raw) or 'local').lower()
    if mode in ('local', 'local-onnx', 'onnx'):
        return 'local', None
    if mode in ('openai-compatible', 'openai', 'synapse', 'remote'):
        return 'openai-compatible', None
    if mode in ('off', 'disabled', 'none'):
        return 'local', False
    raise ConfigError('Invalid PIMC embedding.provider')


def _threshold_percentage(value, field='execute_threshold_percentage'):
    def one(raw, label):
        n = _number(raw, label)
        if not _MIN_EXECUTE_THRESHOLD <= n <= _MAX_EXECUTE_THRESHOLD:
            raise ConfigError(
                f'Invalid PIMC {label}: must be between {_MIN_EXECUTE_THRESHOLD} and {_MAX_EXECUTE_THRESHOLD}'
            )
        return int(n) if n.is_integer() and isinstance(raw, int) else n

    if isinstance(value, Mapping):
        if not value:
            raise ConfigError(f'Invalid PIMC {field}')
        normalized = {}
        for key, raw in value.items():
            if not isinstance(key, str) or not key.strip():
                raise ConfigError(f'Invalid PIMC {field}')
            normalized[key] = one(raw, f'{field}.{key}')
        return normalized
    return one(value, field)


def _threshold_tokens(value, field='execute_threshold_tokens'):
    if isinstance(value, Mapping):
        if not value:
            raise ConfigError(f'Invalid PIMC {field}')
        raw_items = value.items()
    else:
        raw_items = (('default', value),)
    normalized = {}
    for key, raw in raw_items:
        if not isinstance(key, str) or not key.strip():
            raise ConfigError(f'Invalid PIMC {field}')
        n = _number(raw, f'{field}.{key}', integer=True)
        if not _MIN_THRESHOLD_TOKENS <= n <= _MAX_THRESHOLD_TOKENS:
            raise ConfigError(
                f'Invalid PIMC {field}: must be between {_MIN_THRESHOLD_TOKENS} and {_MAX_THRESHOLD_TOKENS}'
            )
        normalized[key] = n
    return normalized


def _merge_threshold(current, patch):
    if isinstance(patch, Mapping):
        base = dict(current) if isinstance(current, Mapping) else {'default': current}
        base.update(patch)
        return base
    return patch


def _preset_value(raw, label):
    if isinstance(raw, str):
        preset = raw.strip()
        if preset in _PROMPT_PRESETS:
            return preset
    raise ConfigError(f'Invalid PIMC {label}')


def _prompt_surface_patch(value, field='prompt_surface'):
    if isinstance(value, str):
        return _preset_value(value, field)
    if not isinstance(value, Mapping) or not value:
        raise ConfigError(f'Invalid PIMC {field}')
    normalized = {}
    if 'default' in value and value['default'] is not None:
        normalized['default'] = _preset_value(value['default'], f'{field}.default')
    if 'models' in value and value['models'] is not None:
        models = value['models']
        if not isinstance(models, Mapping):
            raise ConfigError(f'Invalid PIMC {field}.models')
        for key, raw in models.items():
            if not isinstance(key, str) or not key.strip():
                raise ConfigError(f'Invalid PIMC {field}.models')
            normalized[key.strip()] = _preset_value(raw, f'{field}.models.{key}')
    for key, raw in value.items():
        if key in ('default', 'models', *_PROMPT_OPTION_KEYS):
            continue
        if not isinstance(key, str) or not key.strip():
            raise ConfigError(f'Invalid PIMC {field}')
        normalized[key.strip()] = _preset_value(raw, f'{field}.{key}')
    return normalized


def _merge_prompt_surface(current, patch):
    parsed = _prompt_surface_patch(patch)
    if isinstance(parsed, str):
        return parsed
    base = dict(current) if isinstance(current, Mapping) else {'default': current}
    base.update(parsed)
    return base


def _extract_prompt_options(layers, user: Path) -> dict:
    guidance_path = None
    tool_descriptions = {}
    injection_enabled = True
    skip_signatures = []
    temporal_awareness = True
    language = None
    caveman_compression = False

    for layer in layers:
        ps = layer.get('prompt_surface')
        if isinstance(ps, Mapping):
            if 'guidance_override_path' in ps:
                raw_path = ps['guidance_override_path']
                if raw_path is None or raw_path == '':
                    guidance_path = None
                elif isinstance(raw_path, str):
                    p = raw_path.strip()
                    if p.startswith('~/') or p.startswith('~\\'):
                        guidance_path = str(user / p[2:])
                    else:
                        guidance_path = str(Path(p).expanduser())
                else:
                    raise ConfigError('Invalid PIMC prompt_surface.guidance_override_path')
            if 'tool_descriptions' in ps and ps['tool_descriptions'] is not None:
                td = ps['tool_descriptions']
                if not isinstance(td, Mapping):
                    raise ConfigError('Invalid PIMC prompt_surface.tool_descriptions')
                for tname, desc in td.items():
                    if not isinstance(tname, str) or not isinstance(desc, str):
                        raise ConfigError('Invalid PIMC prompt_surface.tool_descriptions')
                    if desc.strip():
                        tool_descriptions[tname.strip()] = desc.strip()
                    else:
                        tool_descriptions.pop(tname.strip(), None)
        inj = layer.get('system_prompt_injection')
        if isinstance(inj, bool):
            injection_enabled = inj
        elif isinstance(inj, Mapping):
            if 'enabled' in inj:
                injection_enabled = _bool(inj['enabled'], 'system_prompt_injection.enabled')
            if 'disable' in inj and 'enabled' not in inj:
                injection_enabled = not _bool(inj['disable'], 'system_prompt_injection.disable')
            if 'skip_signatures' in inj and inj['skip_signatures'] is not None:
                sigs = inj['skip_signatures']
                if not isinstance(sigs, (list, tuple)) or any(not isinstance(s, str) for s in sigs):
                    raise ConfigError('Invalid PIMC system_prompt_injection.skip_signatures')
                skip_signatures = [s for s in sigs if s.strip()]
        if 'temporal_awareness' in layer and layer['temporal_awareness'] is not None:
            ta = layer['temporal_awareness']
            if isinstance(ta, Mapping):
                if 'enabled' in ta:
                    temporal_awareness = _bool(ta['enabled'], 'temporal_awareness.enabled')
                elif 'disable' in ta:
                    temporal_awareness = not _bool(ta['disable'], 'temporal_awareness.disable')
            else:
                temporal_awareness = _bool(ta, 'temporal_awareness')
        if 'language' in layer:
            lang = layer['language']
            if lang is None or lang == '':
                language = None
            elif isinstance(lang, str) and len(lang.strip()) <= 32:
                language = lang.strip()
            else:
                raise ConfigError('Invalid PIMC language')
        if 'caveman_text_compression' in layer and layer['caveman_text_compression'] is not None:
            caveman_compression = _bool(layer['caveman_text_compression'], 'caveman_text_compression')

    return dict(
        guidance_override_path=guidance_path,
        tool_descriptions=tool_descriptions,
        injection_enabled=injection_enabled,
        skip_signatures=tuple(skip_signatures),
        temporal_awareness=temporal_awareness,
        language=language,
        caveman_text_compression=caveman_compression,
    )
