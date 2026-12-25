"""Credential-free configuration file loading."""
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from .config_types import (
    _ENV_NAME, _COMMENTS, _TRAILING_COMMA, ConfigError,
)


def _mapping(value):
    return value if isinstance(value, Mapping) else {}


def _read(path):
    try:
        text = path.read_text(encoding='utf-8-sig')
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError):
        text = None
    if text is None:
        raise ConfigError(f'Cannot read PIMC configuration ({path.name})')
    try:
        if path.suffix in ('.yaml', '.yml'):
            try:
                import yaml as _yaml
                _load_yaml = _yaml.safe_load
            except ImportError:
                try:
                    from hermes_yaml import safe_load as _load_yaml
                except ImportError:
                    from ruamel.yaml import YAML
                    _load_yaml = YAML(typ='safe').load
            try:
                value = _load_yaml(text)
            except Exception:
                value = False
        else:
            text = _COMMENTS.sub(lambda m: ' ' if m[0].startswith('/') else m[0], text)
            text = _TRAILING_COMMA.sub(lambda m: '' if m[0] == ',' else m[0], text)
            value = json.loads(text) if text.strip() else None
    except (ImportError, ValueError, RecursionError):
        value = False
    if value is not None and not isinstance(value, dict):
        raise ConfigError(f'Invalid or unsupported PIMC configuration ({path.name})')
    return value or {}


def _read_dotenv(path: Path | None) -> dict[str, str]:
    """Parse a profile-local .env file without mutating os.environ or logging values."""
    if path is None:
        return {}
    try:
        raw = path.read_text(encoding='utf-8-sig')
    except OSError:
        return {}
    values = {}
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        if stripped.startswith('export ') and '=' in stripped:
            stripped = stripped[7:].strip()
        key, sep, val = stripped.partition('=')
        key = key.strip()
        if not sep or not _ENV_NAME.fullmatch(key):
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        elif ' #' in val:
            val = val.split(' #', 1)[0].rstrip()
        values[key] = val
    return values


def _resolve_default_hermes_home(user: Path, *, explicit_home: bool) -> tuple[Path, bool]:
    """Return ``(hermes_home_path, profile_bound)`` aligned with Hermes host conventions."""
    # A task's routed home always wins over the process launcher's HERMES_HOME.
    if not explicit_home:
        hc = sys.modules.get('hermes_constants')
        get_override = getattr(hc, 'get_hermes_home_override', None)
        if callable(get_override) and (override := get_override()):
            return Path(override), True
        scopes = sys.modules.get('agent.secret_scope')
        get_bound = getattr(scopes, 'current_secret_scope_home', None)
        if callable(get_bound) and (bound := get_bound()):
            return Path(bound), True
    env_home = os.environ.get('HERMES_HOME', '').strip()
    if env_home:
        return Path(os.path.expanduser(os.path.expandvars(env_home))), True
    if explicit_home:
        return user / '.hermes', False
    # Check active Hermes host runtime scope (multiplex_profiles override & Windows %LOCALAPPDATA%\hermes).
    hc = sys.modules.get('hermes_constants')
    if hc is None:
        try:
            import hermes_constants as hc  # type: ignore[no-redef]
        except Exception:
            hc = None
    if hc is not None:
        override_fn = getattr(hc, 'get_hermes_home_override', None)
        override = override_fn() if callable(override_fn) else None
        if override:
            return Path(override), True
        getter = getattr(hc, 'get_hermes_home', None)
        if callable(getter):
            try:
                return Path(getter()), False
            except Exception:
                pass
    if sys.platform == 'win32':
        local_appdata = os.environ.get('LOCALAPPDATA', '').strip()
        if local_appdata:
            win_default = Path(local_appdata) / 'hermes'
            legacy = user / '.hermes'
            if win_default.exists() or not legacy.exists():
                return win_default, False
    return user / '.hermes', False


def _text(value):
    return value.strip() or None if isinstance(value, str) else None
